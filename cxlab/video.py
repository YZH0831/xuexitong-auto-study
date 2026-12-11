# -*- coding: utf-8 -*-
"""视频任务点：定位真正的播放器、必要时点击播放、监控进度、按平台规则决定倍速。

要点（实测 2026-10-13 示例大学实验室安全课程）：
- 任务点 iframe 为 /ananas/modules/video/index.html；
- cards 帧里存在空的 <audio> 占位元素，必须跳过（否则会误判为播放器）；
- 平台规则文案：「观看时长需 ≥ 总时长的 90%，未完成任务点前不可拖拽、
  不可离开或将页面最小化」→ 必须 1 倍速真实播放。
"""
import re
import time
from pathlib import Path

from .quiz import _native_option_label, _unanswered_hint, answer_fits_options, find_answer_options

JS_PLAY = """
(el, rate) => {
  try { el.muted = true; } catch (e) {}
  try { el.playbackRate = rate; } catch (e) {}
  try { const p = el.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
  return true;
}
"""

JS_SET_RATE = """
(el, rate) => {
  try { el.playbackRate = rate; } catch (e) {}
  return el.playbackRate || 1;
}
"""

JS_SEEK = """
(el, t) => {
  try { el.currentTime = Math.max(0, Number(t) || 0); } catch (e) {}
  return el.currentTime || 0;
}
"""

JS_STATE = """
(el) => ({
  ct: el.currentTime || 0,
  dur: isFinite(el.duration) ? el.duration : 0,
  paused: !!el.paused,
  ended: !!el.ended,
  rate: el.playbackRate || 1
})
"""

JS_INFO = """
(el) => ({
  src: (el.currentSrc || el.getAttribute('src') || '').trim(),
  dur: (isFinite(el.duration) ? el.duration : 0),
  ready: el.readyState || 0,
  tag: el.tagName.toLowerCase(),
  paused: !!el.paused
})
"""

# 平台上常见的"真实学习时间"规则文案
DURATION_RULE = re.compile(r"(累计观看|观看时长|需观看|观看满|观看时间)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(分钟|min)")
# 只把真正“禁止倍速/快进”的措辞当倍速限制；
# “总时长的90%”“不可拖拽”“请勿最小化”是完成比例/操作限制，不等于不能调倍速。
NOSPEED_HINT = [
    "禁止倍速", "不可快进", "不允许倍速", "不得快进", "禁止快进",
    "不可加速", "不能加速", "必须1倍速", "必须 1 倍速",
]
# “观看时长达到总时长的90%” / “观看进度需达到 90%” / “完成进度 90%”
COMPLETION_RULE = re.compile(
    r"(?:观看时长|观看进度|学习进度|完成进度)[^。；\n]{0,40}?(\d{1,3})\s*%"
    r"|(?:达到|需|满|≥|大于等于)[^。；\n]{0,12}?(\d{1,3})\s*%[^。；\n]{0,20}?(?:完成|任务点)"
)
PLAYER_URL_HINTS = ("modules/video", "modules/audio", "modules/live")
# 超星视频播放器内的批注 / 互动题（选择器取自开源项目 uXueScript 的实测结构）。
# 不同课程/播放器版本的 class 写法并不统一，所以每个部位都给一组候选，
# 命中即用；全部落空时会把真实 DOM 导出成文件，下次可据此精准修，不必再猜。
VIDEO_ANNOTATION_CONTINUE = ".ans-videoannotation .continueLearn"
VIDEO_QUIZ_ROOT = ".ans-videoquiz"
VIDEO_QUIZ_ITEM = ".tkItem"
VIDEO_QUIZ_TITLE = ".tkItem_title"
VIDEO_QUIZ_OPTION = ".ans-videoquiz-opt"
VIDEO_QUIZ_SUBMIT = "#videoquiz-submit"
VIDEO_QUIZ_CONTINUE = "#videoquiz-continue"

VIDEO_QUIZ_ROOT_CANDIDATES = (
    ".ans-videoquiz", "[class*='ans-videoquiz']", "[class*='videoquiz']",
    "[class*='video-quiz']", "[id*='videoquiz']",
)
VIDEO_QUIZ_ITEM_CANDIDATES = (
    ".tkItem", ".tk_item", "[class*='tkItem']", "[class*='tk_item']",
    ".ans-videoquiz .topic", ".topic", ".question", ".subject",
)
VIDEO_QUIZ_TITLE_CANDIDATES = (
    ".tkItem_title", "[class*='tkItem_title']", ".topic-title", ".title",
    ".subject-describe", "h3", "h4",
)
VIDEO_QUIZ_OPTION_CANDIDATES = (
    ".ans-videoquiz-opt", "[class*='videoquiz-opt']", "[class*='option']",
    ".opt", "label", "li",
)
VIDEO_QUIZ_SUBMIT_CANDIDATES = (
    "#videoquiz-submit", "[id*='videoquiz-submit']", "[class*='submit']",
    "text=提交", "text=确定",
)
VIDEO_QUIZ_CONTINUE_CANDIDATES = (
    "#videoquiz-continue", "[id*='videoquiz-continue']", "[id*='continue']",
    "text=继续学习", "text=继续",
)
# 从高到低探测；播放器拒绝时自动降到下一档。
SPEED_CANDIDATES = (3.0, 2.5, 2.0, 1.75, 1.5, 1.25)
# 播放器把倍速改回 1x 达到这么多次，就判定「这个视频不接受该倍速」：
# 不再跟它拉锯，改按播放器的实际倍速播。
# （12-10 真机：有个视频全程拒绝 3x，旧逻辑重设了 80 多次、每 20 次才打一条日志。）
RATE_RESET_LIMIT = 5

# 播放器自带倍速菜单：优先点它的按钮选档位。
# 直接改 video.playbackRate 会被播放器内部逻辑改回 1x（12-10 实测重设 5 次仍被改回，
# 两边来回拉锯）；走播放器自己的 UI，倍速由播放器维护，不会再被它自己拆台。
# 找不到按钮时返回 absent，由旧的 playbackRate 探测兜底。
SPEED_UI_SELECTORS = (
    ".vjs-playback-rate",
    "[class*='playback-rate']",
    "[class*='playbackRate']",
    "button[title*='倍速']",
    "[role='button'][title*='倍速']",
    "[aria-label*='倍速']",
    "[class*='speedBtn']",
    "[class*='speed-btn']",
    "[class*='speed'] button",
)
SPEED_MENU_ITEM_SELECTORS = (
    ".vjs-menu-content .vjs-menu-item",
    ".vjs-playback-rate .vjs-menu-item",
    ".vjs-menu-item",
    "[class*='speed'] li",
    "[class*='speed'] a",
    "[class*='rate-list'] li",
    "[class*='rateList'] li",
)
RATE_LABEL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:x|X|倍)\s*$")

PLAY_SELECTORS = [
    ".vjs-big-play-button",
    '[class*="big-play"]',
    '[class*="play-btn"]',
    '[class*="playBtn"]',
    '[class*="play_btn"]',
    '[aria-label*="播放"]',
    'text=播放视频',
    'text=点击播放',
    '[class*="play"]',
]

TIP_SELECTORS = [
    "text=知道了",
    '[class*="know"]',
    '[class*="tips"] [class*="close"]',
]

# 网络波动时播放器会弹出「网络链接错误」层，要求选择线路（公网1 / 公网2 / 本校）。
# 不处理的话进度会一直停在 0，直到播放超时才退出（实测白等 2 小时）。
NET_ERROR_HINTS = (
    "网络链接错误", "网络连接错误", "网络异常", "网络错误",
    "网络不给力", "加载失败", "视频加载失败", "播放失败",
    "切换线路", "选择线路", "线路切换", "请更换线路", "视频源异常",
)
# 三条线路依次尝试；同一条的常见写法都列上，避免全角/空格差异漏点。
LINE_ALIASES = (
    ("公网1", "公网 1", "公网１", "线路1", "线路一"),
    ("公网2", "公网 2", "公网２", "线路2", "线路二"),
    ("本校", "校园网", "内网"),
)


def find_player_frame(page, timeout_s=20):
    """优先返回 URL 含 modules/video 的播放器 frame。"""
    deadline = time.time() + timeout_s
    cards_like = None
    while time.time() < deadline:
        for frame in page.frames:
            try:
                url = frame.url or ""
            except Exception:  # noqa: BLE001
                continue
            if any(h in url for h in PLAYER_URL_HINTS):
                return frame
            if "knowledge/cards" in url:
                cards_like = frame
        time.sleep(0.5)
    return cards_like


def prepare_player(frame, log):
    """关闭播放器提示、点击播放按钮，触发视频加载（真实点击=真实用户手势）。"""
    if frame is None:
        return False
    for sel in TIP_SELECTORS:
        try:
            el = frame.query_selector(sel)
            if el is not None and el.is_visible():
                el.click(timeout=2000)
                log.debug(f"  已关闭播放器提示: {sel}")
                time.sleep(0.5)
                break
        except Exception:  # noqa: BLE001
            continue
    for sel in PLAY_SELECTORS:
        try:
            el = frame.query_selector(sel)
            if el is not None and el.is_visible():
                el.click(timeout=3000)
                log.info(f"  已点击播放按钮 ({sel})")
                time.sleep(1.5)
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def find_video_element(page, timeout_s=30):
    """定位真正可用的媒体元素：跳过空 src / cards 页占位元素，优先能读到时长的。"""
    start = time.time()
    fallback = None
    while time.time() - start < timeout_s:
        for frame in page.frames:
            try:
                url = frame.url or ""
            except Exception:  # noqa: BLE001
                continue
            for tag in ("video", "audio"):
                try:
                    el = frame.query_selector(tag)
                except Exception:  # noqa: BLE001
                    continue
                if el is None:
                    continue
                try:
                    info = el.evaluate(JS_INFO)
                except Exception:  # noqa: BLE001
                    continue
                src = info.get("src") or ""
                if not src:
                    continue          # 空源 = 占位元素（如 cards 帧里的 auditionAudio）
                if "knowledge/cards" in src and info.get("dur", 0) <= 0:
                    # cards 路径下的空占位；但真实音频若也走这个路径且能读到时长得放行
                    continue
                if info.get("dur", 0) > 0:
                    return frame, el
                if fallback is None and (any(h in url for h in PLAYER_URL_HINTS) or "ananas" in url):
                    fallback = (frame, el)
        if fallback is not None and time.time() - start > 10:
            return fallback
        time.sleep(0.5)
    return fallback if fallback else (None, None)


JS_GET_TEXT = "() => (document.body ? document.body.innerText : '')"
JS_VISIBILITY = "() => ({ hidden: !!document.hidden, vis: document.visibilityState })"


def detect_rules(page):
    """一次遍历所有帧，同时判定「累计观看 N 分钟」与「禁倍速」限制。

    返回 (watch_min, no_speed)：watch_min 为分钟数或 None；no_speed 为布尔值。
    （原实现分两次各遍历一遍所有帧，现合并为一遍）
    """
    watch_min = None
    no_speed = False
    for frame in page.frames:
        try:
            text = frame.evaluate(JS_GET_TEXT) or ""
        except Exception:  # noqa: BLE001
            continue
        if not text:
            continue
        if watch_min is None:
            m = DURATION_RULE.search(text)
            if m:
                watch_min = float(m.group(2))
        if not no_speed and any(h in text for h in NOSPEED_HINT):
            no_speed = True
        if watch_min is not None and no_speed:
            break
    return watch_min, no_speed


def detect_watch_duration(page):
    """检测「累计观看 N 分钟」类要求，返回分钟数；没有返回 None。"""
    return detect_rules(page)[0]


def detect_no_speed(page):
    """检测"禁止倍速/必须真实观看"类限制。"""
    return detect_rules(page)[1]


def parse_completion_ratio(text, default=1.0):
    """从页面文案解析完成线：如“观看时长达到总时长的90%” → 0.9。

    取规则句中的最大百分比；排除“当前观看进度为 0%/100%”这类实时进度。
    """
    text = str(text or "")
    ratios = []
    for m in COMPLETION_RULE.finditer(text):
        prefix = text[max(0, m.start() - 10):m.start()]
        if "当前" in prefix or "已观看" in prefix or "观看了" in prefix:
            continue
        for raw in m.groups():
            if raw:
                try:
                    n = int(raw)
                except ValueError:
                    continue
                if 1 <= n <= 100:
                    ratios.append(n)
    return max(ratios) / 100.0 if ratios else default


def duration_matches(actual, expected):
    """校验播放器加载的是不是目标小任务点视频。"""
    try:
        actual = float(actual or 0)
        expected = float(expected or 0)
    except (TypeError, ValueError):
        return True
    if actual <= 0 or expected <= 0:
        return True
    return abs(actual - expected) <= max(20.0, expected * 0.15)


def detect_completion_ratio(page, default=1.0):
    """遍历帧读取本视频/直播的完成百分比；没有明确文案返回 default。

    ★ 2026-11-25 修复「卡在章节页不动」：旧版对 page.frames 里每个 frame
      都做 frame.evaluate(JS_GET_TEXT)。evalute 没有内建超时，若某个视频
      iframe 的 JS 主线程被解码占满，就会永久挂起（实测日志停在
      「开始处理：10.2」4 分钟不动）。改为：
        1) 跳过 data:/about:blank/非 http 帧（它们不可能有完成度文案）；
        2) 用 locator("body").inner_text(timeout=...) 代替 evaluate——
           前者受 Playwright 默认超时约束，卡住最多等 3 秒自动跳过。
    """
    best = default
    for frame in page.frames:
        try:
            url = (frame.url or "").lower()
            if not url.startswith("http"):
                continue
            try:
                text = frame.locator("body").inner_text(timeout=3000) or ""
            except Exception:  # noqa: BLE001
                text = ""
        except Exception:  # noqa: BLE001
            continue
        if not text:
            continue
        ratio = parse_completion_ratio(text, default=best)
        if ratio is not None and (best is None or ratio > best):
            best = ratio
    return best


def probe_playback_rate(el, max_rate=3.0):
    """从高到低探测播放器实际支持的倍速，返回最高可用档位。"""
    try:
        ceiling = max(1.0, float(max_rate))
    except (TypeError, ValueError):
        ceiling = 3.0
    candidates = [r for r in SPEED_CANDIDATES if r <= ceiling + 1e-6]
    if not candidates:
        candidates = [1.0]
    for rate in candidates:
        try:
            actual = float(el.evaluate(JS_SET_RATE, rate) or 1.0)
        except Exception:  # noqa: BLE001
            continue
        if actual + 0.01 >= rate:
            return rate
    return 1.0


def _visible_rate_items(frame):
    """菜单展开后返回可见档位 [(倍速, 元素)]，只认「数字 + x/倍」的短文本。"""
    for sel in SPEED_MENU_ITEM_SELECTORS:
        try:
            handles = frame.query_selector_all(sel)
        except Exception:  # noqa: BLE001
            continue
        items = []
        for h in handles:
            try:
                if not h.is_visible():
                    continue
                text = _text_of(h)
            except Exception:  # noqa: BLE001
                continue
            m = RATE_LABEL_RE.match(text)
            if m:
                try:
                    items.append((float(m.group(1)), h))
                except ValueError:
                    pass
        if items:
            return items
    return []


def set_rate_via_ui(frame, el, desired, log):
    """点播放器自带的倍速按钮选档位，返回 (状态, 档位)。

    状态：ui=已选中；disabled=按钮被禁用；no_menu=菜单打不开；
    no_rate=菜单里没有可用档位；absent=没有倍速按钮（交给 JS 探测兜底）。
    """
    if frame is None:
        return "absent", None
    control = None
    for sel in SPEED_UI_SELECTORS:
        try:
            for cand in frame.query_selector_all(sel):
                if cand.is_visible():
                    control = cand
                    break
        except Exception:  # noqa: BLE001
            continue
        if control is not None:
            break
    if control is None:
        return "absent", None
    try:
        if not control.is_enabled():
            return "disabled", None
    except Exception:  # noqa: BLE001
        pass

    # 展开菜单：Video.js 桌面版悬停即展开，新版/触屏要点击，两种都试。
    items = []
    for opener in ("hover", "click", "hover"):
        try:
            getattr(control, opener)(timeout=2000)
        except Exception:  # noqa: BLE001
            continue
        deadline = time.time() + 1.5
        while time.time() < deadline:
            items = _visible_rate_items(frame)
            if items:
                break
            time.sleep(0.2)
        if items:
            break
    if not items:
        try:
            control.click(timeout=1000)   # 菜单可能还开着，收起
        except Exception:  # noqa: BLE001
            pass
        return "no_menu", None

    eligible = [(r, h) for r, h in items if r <= desired + 1e-6]
    if not eligible:
        return "no_rate", None
    target, handle = max(eligible, key=lambda it: it[0])
    try:
        handle.click(timeout=2000)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"  点击倍速档位失败: {str(exc)[:60]}")
        return "no_rate", None
    time.sleep(0.5)
    try:
        actual = float((el.evaluate(JS_STATE) or {}).get("rate") or 1.0)
    except Exception:  # noqa: BLE001
        actual = None
    if actual is not None and abs(actual - target) > 0.06:
        log.debug(f"  倍速菜单已点 {target:g}x，但播放器当前仍为 {actual:g}x")
        return "no_rate", None
    return "ui", target


def _kick(el, rate, frame, log):
    """尝试开始播放：先调 play()，若仍暂停则点播放器按钮。"""
    try:
        el.evaluate(JS_PLAY, rate)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"  play() 调用失败: {exc}")
    if frame is None:
        return
    try:
        st = el.evaluate(JS_STATE)
        if st.get("paused") and not st.get("ended"):
            for sel in PLAY_SELECTORS:
                b = frame.query_selector(sel)
                if b is not None and b.is_visible():
                    b.click(timeout=2000)
                    time.sleep(1)
                    return
    except Exception:  # noqa: BLE001
        pass


def _text_of(el):
    try:
        return (el.inner_text() or "").strip().replace("\n", " ")
    except Exception:  # noqa: BLE001
        return ""


def _click_line_label(frame, aliases):
    """在当前 frame 内点击一组线路别名，返回 (是否点到, 命中的文本)。"""
    for alias in aliases:
        for sel in (f'text="{alias}"', f'button:has-text("{alias}")',
                    f'a:has-text("{alias}")', f'li:has-text("{alias}")',
                    f'span:has-text("{alias}")'):
            try:
                loc = frame.locator(sel)
                n = min(loc.count(), 6)
            except Exception:  # noqa: BLE001
                continue
            for i in range(n):
                el = loc.nth(i)
                try:
                    if not el.is_visible(timeout=400):
                        continue
                    txt = (el.inner_text(timeout=600) or "").strip()
                    # 只点按钮/标签本身，不点裹着大段说明的祖先容器
                    if alias not in txt or len(txt) > len(alias) + 6:
                        continue
                    el.click(timeout=2000)
                    return True, alias
                except Exception:  # noqa: BLE001
                    continue
    return False, ""


def switch_network_line(frame, log, index):
    """按序点一条线路；菜单没展开时先点右下角当前线路/清晰度按钮。"""
    if frame is None:
        return False, ""
    aliases = LINE_ALIASES[index]
    ok, hit = _click_line_label(frame, aliases)
    if ok:
        return True, hit
    for opener in ("本校", "标清", "公网1", "公网2", "线路"):
        try:
            if not _click_line_label(frame, (opener,))[0]:
                continue
            frame.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            continue
        ok, hit = _click_line_label(frame, aliases)
        if ok:
            return True, hit
    return False, ""


def find_network_error(page):
    """遍历所有 frame 找可见的网络错误提示，返回命中的 frame；没有则 None。"""
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return None
    for frame in frames:
        for hint in NET_ERROR_HINTS:
            try:
                loc = frame.locator(f"text={hint}")
                n = min(loc.count(), 4)
                for i in range(n):
                    if loc.nth(i).is_visible(timeout=300):
                        return frame
            except Exception:  # noqa: BLE001
                continue
    return None


def _query_all(root, selectors):
    """按候选顺序取第一批命中的元素，返回 (元素列表, 命中的选择器)。"""
    for sel in selectors:
        try:
            got = root.query_selector_all(sel) or []
        except Exception:  # noqa: BLE001
            continue
        if got:
            return got, sel
    return [], ""


def _query_one(root, selectors):
    """按候选顺序取第一个命中的元素，返回 (元素, 命中的选择器)。"""
    for sel in selectors:
        try:
            got = root.query_selector(sel)
        except Exception:  # noqa: BLE001
            continue
        if got is not None:
            return got, sel
    return None, ""


def _dump_quiz_dom(root, frame, log, dump_dir, tag):
    """选择器全落空时，把弹题真实 DOM 导出成文件，方便按实际结构修。"""
    if not dump_dir:
        return ""
    html = ""
    for getter in (
        lambda: root.evaluate("el => el.outerHTML") if root is not None else "",
        lambda: frame.evaluate("() => document.body ? document.body.innerHTML : ''"),
    ):
        try:
            html = getter() or ""
        except Exception:  # noqa: BLE001
            html = ""
        if html:
            break
    if not html:
        return ""
    try:
        d = Path(dump_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"videoquiz_dom_{tag}.html"
        path.write_text(html, encoding="utf-8")
        log.warning(f"  已导出弹题真实 DOM：{path.name}（据此可精准修选择器）")
        return str(path)
    except Exception:  # noqa: BLE001
        return ""


def _read_verdict(root, frame):
    """读平台在弹题里给出的判词：'wrong' / 'right' / ''（没读到）。

    优先读弹题容器本身；容器拿不到文本时才退回整页文本。
    """
    text = ""
    for getter in (
        lambda: root.inner_text() if root is not None else "",
        lambda: frame.evaluate("() => document.body ? document.body.innerText : ''"),
    ):
        try:
            text = getter() or ""
        except Exception:  # noqa: BLE001
            text = ""
        if text:
            break
    if any(m in text for m in _VERDICT_WRONG):
        return "wrong"
    if any(m in text for m in _VERDICT_RIGHT):
        return "right"
    return ""


# 同一道弹题最多尝试几次：失败后弹题往往还挂在页面上，播放循环每 4 秒就会
# 再撞见一次。不设上限的话，同一道题会把联网额度（默认 40 次）和大模型额度烧光。
QUIZ_MAX_ATTEMPTS = 2
_QUIZ_ATTEMPTS = {}
# 本轮已被平台判错的弹题：按完整题干记录，避免反复交同一个错答案。
_WRONG_STEMS = set()
POPUP_WRONG_NOTE = "视频弹题已被平台判错"
# 平台在弹题里给出的判词（12-10 真机确认：答错会直接显示「回答错误」）
_VERDICT_WRONG = ("回答错误", "答错", "答案错误", "回答有误")
_VERDICT_RIGHT = ("回答正确", "答对", "答案正确")
# 选项「已选中」的 class 标记（整词比对，需全小写）。
_SELECTED_CLASS_TOKENS = {"selected", "checked", "active", "is-checked", "on",
                          "is-selected", "ischecked", "is-active"}


def _option_selected(opt):
    """判断选项是否被选中，返回 (已选中, 状态是否可观测)。

    - 选项里有 <input>：以 input.checked 为准（可观测、最可靠）。
    - 没有 input：看选项自身 class / aria-checked 上的选中标记；有标记算选中。
    - 两者都没有时保留为未确认，避免提交未经核对的答案。
    """
    try:
        return bool(opt.is_checked()), True
    except Exception:  # noqa: BLE001  容器元素没有原生 checked 状态
        pass
    try:
        inp = opt.query_selector("input")
    except Exception:  # noqa: BLE001
        inp = None
    if inp is not None:
        try:
            return bool(inp.is_checked()), True
        except Exception:  # noqa: BLE001
            return False, False
    # class 按整词比对：不能用子串——"option" 本身就含 "on"，子串匹配会让校验形同虚设
    try:
        cls_tokens = set(re.split(r"[\s]+", (opt.get_attribute("class") or "").lower()))
    except Exception:  # noqa: BLE001
        cls_tokens = set()
    if cls_tokens & _SELECTED_CLASS_TOKENS:
        return True, True
    try:
        aria = (opt.get_attribute("aria-checked") or "").strip().lower()
    except Exception:  # noqa: BLE001
        aria = ""
    if aria in ("true", "1"):
        return True, True
    if aria in ("false", "0"):
        return False, True
    return False, False


def _select_option(opt):
    """选中一个选项，返回 (是否视为成功, 说明)。

    依次尝试 input → label → 选项容器，每点一次就核对一次：
    - 可观测且已选中 → 成功；
    - 可观测但没选中（典型：label 没和 input 关联，点了 input 没反应）→ 换下一种点法；
    - 无法观测 → 尝试下一种写入方式，仍未确认就停止提交。
    """
    if _option_selected(opt)[0]:
        return True, ""
    clicked_any = False
    for getter in (
        lambda: opt.query_selector("input"),
        lambda: opt.query_selector("label"),
        lambda: opt,
    ):
        try:
            el = getter()
        except Exception:  # noqa: BLE001
            el = None
        if el is None:
            continue
        try:
            el.click(timeout=2500)
        except Exception:  # noqa: BLE001
            continue
        clicked_any = True
        selected, _ = _option_selected(opt)
        if selected:
            return True, ""
    if clicked_any:
        return False, "已点击但无法确认已选中"
    return False, "选项里找不到可点击的元素"


def solve_video_quiz(frame, log, solver, quiz_root=None, dump_dir=None, tag=""):
    """尝试用外部答题器完成当前视频弹题，返回 (是否已提交, 说明)。

    结构参考超星播放器：.ans-videoquiz / .tkItem / .ans-videoquiz-opt /
    #videoquiz-submit / #videoquiz-continue。不同版本 class 写法不一，
    因此每个部位按候选列表依次尝试；全部落空时导出真实 DOM 供排查。
    """
    try:
        root = quiz_root
        if root is None:
            root, _ = _query_one(frame, VIDEO_QUIZ_ROOT_CANDIDATES)
        if root is None or not root.is_visible():
            return False, "未找到视频弹题容器"
        items, item_sel = _query_all(root, VIDEO_QUIZ_ITEM_CANDIDATES)
        if not items:
            _dump_quiz_dom(root, frame, log, dump_dir, tag or "noitem")
            return False, "视频弹题没有题目项"
        solved_keys = []
        solved_pairs = []
        for item in items:
            title_el, _ = _query_one(item, VIDEO_QUIZ_TITLE_CANDIDATES)
            title = _text_of(title_el) if title_el is not None else ""
            if not title:
                title = _text_of(item)
            options, opt_sel = _query_all(item, VIDEO_QUIZ_OPTION_CANDIDATES)
            controls = item.query_selector_all("input[type=radio], input[type=checkbox]") or []
            recovered = False
            texts = [_text_of(o) for o in options]
            if len(controls) > len(options):
                labels = [_native_option_label(control) for control in controls]
                if len(controls) >= 2 and all(labels):
                    options, texts, opt_sel = controls, labels, "native input labels"
                    recovered = True
            if not title or len(options) < 2:
                _dump_quiz_dom(root, frame, log, dump_dir, tag or "noopt")
                return False, f"视频弹题题干/选项不完整（选项选择器 {opt_sel or '未命中'}）"
            inputs = []
            for opt in options:
                try:
                    inp = opt if recovered else opt.query_selector("input")
                    inputs.append((inp.get_attribute("type") or "").lower() if inp else "")
                except Exception:  # noqa: BLE001
                    inputs.append("")
            is_multi = any(t == "checkbox" for t in inputs)
            qtype = "multi" if is_multi else "single"
            if len(options) == 2 and any(t in ("对", "正确", "√") for t in texts):
                qtype = "judge"
            opts = [{"letter": chr(65 + i), "text": t} for i, t in enumerate(texts)]
            # 诊断：真实弹题的选项数可能比选择器命中的多（12-10 真机：页面 5 个选项，
            # 选择器只拿到 4 个 → 大模型只能在 4 个里选，答案必然错）。这里把两边数量
            # 都打出来，对不上就导出 DOM。
            raw_inputs = len(controls)
            log.info(f"  弹题解析：{len(options)} 个选项（选择器 {opt_sel or '未命中'}，"
                     f"容器内 input {raw_inputs} 个）")
            if raw_inputs and raw_inputs != len(options):
                log.warning(f"  ⚠ 选项解析可能不全：选择器命中 {len(options)} 个，"
                            f"容器内却有 {raw_inputs} 个 input → 已导出 DOM")
                _dump_quiz_dom(root, frame, log, dump_dir, tag or "optcount")
                return False, "视频弹题选项解析不完整，本轮未提交"
            key = title
            if key in _WRONG_STEMS:
                return False, f"{POPUP_WRONG_NOTE}，本轮不再自动提交：{key[:24]}"
            # 同一道题失败过就不再反复搜：否则弹题挂在页面上，播放循环会一直重试，
            # 把联网额度（默认 40 次）和大模型额度白白烧光。
            tried = _QUIZ_ATTEMPTS.get(key, 0)
            if tried >= QUIZ_MAX_ATTEMPTS:
                return False, f"该弹题已尝试 {tried} 次仍失败，不再重复搜：{key[:24]}"
            _QUIZ_ATTEMPTS[key] = tried + 1
            solved_keys.append(key)
            repair = getattr(solver, "repair", solver)
            answer, _conf, _reason = (repair if recovered else solver)(title, opts, qtype)
            if not answer:
                return False, f"视频弹题未得到答案：{title[:30]}"
            solved_pairs.append((key, title, str(answer)))
            letters = {opt["letter"] for opt in find_answer_options(opts, answer, qtype)}
            if not letters or (is_multi and qtype == "multi" and len(options) >= 3 and len(letters) < 2):
                return False, f"视频弹题答案无法完整匹配当前选项：{str(answer)[:40]}"
            clicked = 0
            missed = []
            for i, opt in enumerate(options):
                letter = chr(65 + i)
                if letter not in letters:
                    continue
                ok_sel, why = _select_option(opt)
                if ok_sel:
                    clicked += 1
                else:
                    # 只有「能观测到状态、且确实没选中」才走到这里（典型：label 没和
                    # input 关联）。这时提交就是交白卷还报成功，必须拒绝。
                    missed.append(f"{letter}({why})")
            if missed:
                return False, (f"视频弹题选项未能真正选中：{'；'.join(missed)}"
                               f"（答案 {answer}）→ 不提交，避免交白卷")
            if not clicked:
                return False, f"视频弹题答案无法落到选项：{answer}"
        if _unanswered_hint(frame):
            return False, "视频弹题有未完成提示，本轮未提交"
        submit, _ = _query_one(root, VIDEO_QUIZ_SUBMIT_CANDIDATES)
        if submit is None:
            submit, _ = _query_one(frame, VIDEO_QUIZ_SUBMIT_CANDIDATES)
        if submit is not None and submit.is_visible():
            submit.click(timeout=3000)
            frame.wait_for_timeout(800)
        else:
            return False, "找不到视频弹题提交按钮，本轮未提交"
        if _unanswered_hint(frame):
            return False, "视频弹题仍有未完成提示，停止确认"
        cont = None
        for _ in range(4):
            if _unanswered_hint(frame):
                return False, "视频弹题仍有未完成提示，停止确认"
            cont, _ = _query_one(root, VIDEO_QUIZ_CONTINUE_CANDIDATES)
            if cont is None:
                cont, _ = _query_one(frame, VIDEO_QUIZ_CONTINUE_CANDIDATES)
            if cont is not None and cont.is_visible():
                cont.click(timeout=3000)
                break
            frame.wait_for_timeout(500)
        log.info("  视频弹题已自动作答并提交")
        # 提交后必须确认弹题真的消失了：否则「点了提交但平台没认」会被报成成功，
        # 播放循环继续跑，而任务点其实没完成。宁可报失败让上层重试/转人工。
        # 实测踩坑：平台受理提交要等一次网络往返，「继续学习」按钮和弹层消失都可能晚于
        # 原来的 6×400ms=2.4 秒窗口——明明提交成功却被记成人工。所以把窗口拉长到 10 秒，
        # 期间「继续学习」一旦出现就再点一次（最多 2 次，避免误点页面上的同名按钮）。
        gone = False
        waited = 0.0
        extra_clicks = 0
        for _ in range(25):
            if _unanswered_hint(frame):
                return False, "视频弹题仍有未完成提示，停止确认"
            still, _ = _query_one(frame, VIDEO_QUIZ_ROOT_CANDIDATES)
            if still is None:
                gone = True
                break
            try:
                if not still.is_visible():
                    gone = True
                    break
            except Exception:  # noqa: BLE001
                gone = True
                break
            if extra_clicks < 2:
                cont2, _ = _query_one(still, VIDEO_QUIZ_CONTINUE_CANDIDATES)
                if cont2 is None:
                    cont2, _ = _query_one(frame, VIDEO_QUIZ_CONTINUE_CANDIDATES)
                try:
                    if cont2 is not None and cont2.is_visible():
                        cont2.click(timeout=2000)
                        extra_clicks += 1
                except Exception:  # noqa: BLE001
                    pass
            frame.wait_for_timeout(400)
            waited += 0.4
        if not gone:
            # 弹层没消失 = 平台没受理。12-10 真机确认：答错时平台会直接显示「回答错误」。
            # 这里把判词读出来、导出真实 DOM（里面可能有正确答案），把该题记为
            # 「本轮已被判错」避免下一轮再交同一个错答案，并让题库删掉这条错答。
            verdict = _read_verdict(root, frame)
            _dump_quiz_dom(root, frame, log, dump_dir,
                           f"{tag or 'stuck'}_{time.strftime('%H%M%S')}")
            on_wrong = getattr(solver, "on_wrong", None)
            if verdict == "wrong":
                for k, full_stem, ans in solved_pairs:
                    _WRONG_STEMS.add(k)
                    if callable(on_wrong):
                        try:
                            on_wrong(full_stem, ans)
                        except Exception as exc:  # noqa: BLE001
                            log.debug(f"  on_wrong 回调异常（忽略）: {str(exc)[:60]}")
            if verdict == "wrong":
                log.warning("  平台判定「回答错误」→ 该题本轮不再自动提交（已导出 DOM）")
                return False, f"{POPUP_WRONG_NOTE}，已导出 DOM 供核对"
            if verdict == "right":
                log.warning("  平台判定「回答正确」但弹层仍在 → 可能还差一次「继续学习」点击")
                return False, "视频弹题平台已判对但弹层未消失（可能需要再点继续学习）"
            return False, (f"视频弹题已提交但弹层未消失（等待 {waited:.1f} 秒，"
                           f"平台可能未受理）")
        # 答成功了就把失败计数清掉：这道题以后再出现（复习/重播）仍可正常作答，
        # 否则「失败额度」会被一次成功白白占掉。
        for k in solved_keys:
            _QUIZ_ATTEMPTS.pop(k, None)
        return True, "视频弹题已自动作答"
    except Exception as exc:  # noqa: BLE001
        log.warning(f"  视频弹题自动作答失败: {str(exc)[:100]}")
        return False, "视频弹题自动作答异常"


def tick_video_overlays(page, log, quiz_solver=None, dump_dir=None):
    """处理视频播放期间的批注/互动题。

    返回：
      continue    — 已点击批注的“继续学习”
      quiz_solved — 弹题已自动作答
      quiz_wrong  — 平台已明确判错，本轮结束该任务点
      quiz        — 弹题尚未完成，本轮跳过此任务点
      ""          — 无覆盖层
    """
    frames = []
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        frames = [page]
    for frame in frames:
        try:
            btn = frame.query_selector(VIDEO_ANNOTATION_CONTINUE)
            if btn is not None and btn.is_visible():
                btn.click(timeout=2500)
                log.info("  视频批注已点击「继续学习」")
                return "continue"
        except Exception:  # noqa: BLE001
            continue
    for frame in frames:
        try:
            quiz, _ = _query_one(frame, VIDEO_QUIZ_ROOT_CANDIDATES)
            if quiz is not None and quiz.is_visible():
                if quiz_solver is not None:
                    ok, detail = solve_video_quiz(
                        frame, log, quiz_solver, quiz, dump_dir=dump_dir,
                        tag=time.strftime("%H%M%S"),
                    )
                    if ok:
                        return "quiz_solved"
                    log.warning(f"  {detail} → 跳过此任务点")
                    if detail.startswith(POPUP_WRONG_NOTE):
                        return "quiz_wrong"
                else:
                    log.warning("  检测到视频弹题，答题来源不可用，本轮跳过此任务点")
                return "quiz"
        except Exception:  # noqa: BLE001
            continue
    return ""


def _opt(section, key, default):
    """安全读配置：缺段 / 缺键 / 传入普通 dict 都回退默认值，不让答题器构造失败。"""
    try:
        return section.get(key, default)
    except Exception:  # noqa: BLE001
        return default


def build_popup_solver(session, cfg, log, llm=None):
    """构造视频弹题答题器：**本地题库 → 联网搜题 → 大模型** 三级。

    返回 (solver, 描述文本)；没有任何一级可用时返回 (None, "")。

    提出来而不是写成 play_video 里的闭包，是为了能单独测试这条链路——
    它是整轮里最容易静默出错的部分（答错、循环核对、交白卷都发生在这里）。

    复用 runner 挂在 session 上的 online / bank 实例，共享搜索额度、节流与冷却，
    避免每个视频新建实例把「单次运行上限」重置、触发风控。

    联网方式由 video.popup_online_mode 决定（single / cross / off）：
    弹题出现时视频是暂停的，且搜索额度整轮共享，所以默认只做单源搜一次。

    llm 参数供测试注入假模型（避免测试真发 API 请求烧额度）；默认按配置创建。
    """
    online = getattr(session, "online", None)
    online_ok = online is not None and bool(getattr(online, "enabled", False))
    mode = str(_opt(getattr(cfg, "video", None), "popup_online_mode", "single") or "single").lower()
    if mode not in ("single", "cross", "off"):
        mode = "single"
    if mode == "off":
        online_ok = False
    use_cross = (mode == "cross"
                 and bool(_opt(_opt(getattr(cfg, "quiz", None), "online_search", None),
                               "cross_check", True))
                 and hasattr(online, "search_cross"))
    bank = getattr(session, "bank", None)
    if llm is None:
        try:
            from .llm_answer import LLMAnswer
            _llm = LLMAnswer(cfg, log)
            if _llm.available()[0]:
                llm = _llm
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  视频弹题大模型初始化失败: {str(exc)[:80]}")

    if not (online_ok or llm is not None):
        return None, ""

    def _remember(stem, ans, qtype, source):
        """把答出来的弹题沉淀进题库：下次同一题直接命中，不再烧搜索/大模型额度。"""
        if bank is None or not ans:
            return
        try:
            bank.record(stem, ans, qtype, source=source)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  弹题答案入库失败（忽略）: {str(exc)[:60]}")

    def _model_answer(stem, options, qtype):
        if llm is not None:
            try:
                ans, conf, reason = llm.solve(stem, options, qtype)
                llm_config = cfg.quiz.get("llm") or {}
                if (conf >= float(llm_config.get("min_confidence", 0.55) or 0)
                        and answer_fits_options(ans, options, qtype)):
                    log.info(f"  视频弹题大模型作答：{stem[:24]}… → {ans}")
                    _remember(stem, ans, qtype, "llm")
                    return ans, conf, reason
            except Exception as exc:  # noqa: BLE001
                log.warning(f"  视频弹题大模型异常: {type(exc).__name__}")
        return None, 0.0, "大模型未给出可核对答案"

    def solver(stem, options, qtype="single"):
        # ⓪ 本地题库：最快、零额度，同一道弹题第二次遇到直接命中
        if bank is not None:
            try:
                hit = bank.lookup(stem)
                if hit and answer_fits_options(hit.get("answer"), options, qtype):
                    src = hit.get("source", "online")
                    log.info(f"  视频弹题命中本地题库（{src}）：{stem[:24]}… → {hit['answer']}")
                    return hit["answer"], (0.95 if hit.get("verified") else 0.7), \
                        f"本地题库({src})"
            except Exception as exc:  # noqa: BLE001
                log.debug(f"  弹题查题库失败（忽略）: {str(exc)[:60]}")
        # ① 联网搜题
        if online_ok:
            try:
                ans = None
                agree = False
                if use_cross:
                    cres = online.search_cross(session.context, stem, options, qtype) or {}
                    ans = cres.get("answer")
                    agree = bool(cres.get("agree"))
                elif hasattr(online, "search"):
                    # 额度保护：弹题和章节测验共用整轮搜索额度，而真机上弹题联网几乎搜不到
                    # 答案（13:10 那轮 17 次搜索里 16 次未找到），大模型却能答出来。
                    # 剩余低于保留值时弹题不再联网，把额度留给章节测验。
                    rem = online.remaining() if hasattr(online, "remaining") else None
                    reserve = int(getattr(online, "reserve", 0) or 0)
                    if rem is not None and reserve and rem < reserve:
                        log.warning(f"  搜索额度紧张（剩 {rem} 次 < 保留 {reserve}）"
                                    f"→ 弹题不再联网，把额度留给章节测验")
                    else:
                        ans = online.search(session.context, stem, options, qtype)
                if answer_fits_options(ans, options, qtype):
                    log.info(f"  视频弹题联网作答：{stem[:24]}… → {ans}")
                    if agree:
                        log.info("  该答案双源一致")
                        source, conf, why = "cross_checked", 0.9, "联网搜题（双源一致）"
                    elif use_cross:
                        # 双源都搜了却只有一方命中：把握不大，明说，别让它悄悄混过去
                        log.warning("  ⚠ 该答案仅单源命中（未达双源一致），把握有限")
                        source, conf, why = "online", 0.6, "联网搜题（仅单源）"
                    else:
                        log.info("  单源结果（popup_online_mode=single，未做双源核对）")
                        source, conf, why = "online", 0.6, "联网搜题（单源）"
                    _remember(stem, ans, qtype, source)
                    return ans, conf, why
            except Exception as exc:  # noqa: BLE001
                log.warning(f"  视频弹题联网搜题异常（转大模型）: {str(exc)[:80]}")
        # ② 大模型兜底
        return _model_answer(stem, options, qtype)

    def _on_wrong(stem, answer):
        """平台判错：把这条（未验证）答案从题库删掉，别让它下次又被直接命中。"""
        if bank is None:
            return
        try:
            if bank.forget(stem):
                log.warning(f"  平台判错 → 已从题库删除该题答案"
                            f"（{str(answer)[:16]}）：{stem[:24]}…")
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  删除题库错答失败（忽略）: {str(exc)[:60]}")

    solver.on_wrong = _on_wrong
    solver.repair = _model_answer

    parts = []
    if bank is not None:
        parts.append("本地题库")
    if online_ok:
        parts.append("联网搜题(双源)" if use_cross else "联网搜题(单源)")
    if llm is not None:
        parts.append("大模型")
    return solver, " → ".join(parts)


def play_video(session, cfg, log, page, popup, tp, force_rate=None, keepalive=None,
               completion_ratio=None, expected_duration=None, require_real_watch=False):
    """播放当前页视频，返回 (status, note)。

    force_rate: 强制倍速（用于"倍速未被登记 → 用 1x 重播"的兜底）。
    keepalive : 回调（每次轮询调用），返回 False 表示会话中断需停止播放。
    completion_ratio: 外层页面（如直播卡片）要求的完成比例；直播跳到新标签后
                      目标页往往看不到这段规则，需要从原页面带过来。
    require_real_watch: 直播回放专用。平台按“累计观看时长”核验，播放器进度被
                      拖到 90% 不等于已看够；开启后先回到片头，用真实观看秒数
                      判定完成，避免 1 秒“秒过”后平台仍显示未完成。
    """
    vcfg = cfg.video
    # 弹题尝试计数按「每个视频」计：跨视频/跨轮累计会让重试轮次一上来就放弃。
    _QUIZ_ATTEMPTS.clear()

    player = find_player_frame(page, timeout_s=20)
    if player is not None:
        log.debug(f"  播放器 frame: {player.url[:90]}")
    prepare_player(player, log)

    frame, el = find_video_element(page, timeout_s=30)
    if el is None:
        return "manual", "未找到可用的视频播放器元素（可能需要人工点击播放）"

    rule_min, no_speed = detect_rules(page)       # 单次遍历取回两种规则
    detected = detect_completion_ratio(page, default=None)
    if completion_ratio is not None:
        completion = max(detected or 0.0, float(completion_ratio))
    else:
        completion = detected if detected is not None else 1.0
    force_1x = bool(vcfg.duration_required_1x) and (rule_min is not None or no_speed)
    rate = 1.0 if force_1x else float(vcfg.speed)
    if force_rate is not None:
        rate = float(force_rate)
    rate_via_ui = False
    if force_1x:
        log.info("  检测到平台明确限制倍速 → 本次按 1 倍速播放")
    elif rate > 1.0:
        ui_status, ui_rate = set_rate_via_ui(frame, el, rate, log)
        if ui_status == "ui":
            rate = float(ui_rate)
            rate_via_ui = True
            log.info(f"  已用播放器自带倍速键选中 {rate:g}x"
                     f"（由播放器自己保持，不再直接改 playbackRate）")
        elif ui_status == "absent":
            actual = probe_playback_rate(el, rate)
            if actual + 0.01 < rate:
                log.info(f"  播放器只接受 {actual:g}x（请求 {rate:g}x）→ 采用实际倍速")
                rate = actual
            else:
                # 探测只是「赋值后立刻读回」：有些播放器接受赋值，播放中才改回 1x。
                # 所以这条日志不代表它真的能一直保持，播放中还要靠下面的保持/降级逻辑。
                log.info(f"  播放器接受了 {rate:g}x → 采用 {rate:g}x"
                         f"（播放中若被改回会重设；连续被改回 {RATE_RESET_LIMIT} 次则降为实际倍速）")
        else:
            reason = {"disabled": "倍速按钮被禁用",
                      "no_menu": "倍速菜单打不开",
                      "no_rate": "倍速菜单里没有可用档位"}.get(ui_status, ui_status)
            rate = 1.0
            log.info(f"  {reason} → 本次按 1x 播放，不强行改倍速")
    else:
        log.info(f"  播放倍速: {rate:g}x")
    target_rate = rate      # 最初想要的倍速；被反复改回时用它说明「想要多少」
    if rule_min:
        log.info(f"  平台要求累计观看 {rule_min} 分钟")
    log.info(f"  完成线: 观看 {completion:.0%} 即视为完成")

    # 视频弹题自动作答：本地题库 → 联网搜题 → 大模型 → 都没有才转人工。
    quiz_solver = None
    if bool(vcfg.get("answer_popup_quiz", True)):
        quiz_solver, desc = build_popup_solver(session, cfg, log)
        if quiz_solver is not None:
            log.info("  视频弹题自动作答：已启用（" + desc + "）")
        else:
            log.debug("  视频弹题自动作答未启用：联网搜题与大模型均不可用")

    if require_real_watch:
        # 直播回放的完成条件是“累计观看时长 ≥ 总时长×完成线”，
        # 而播放器进度可能已被上一次 3x 播放推到 90% 以上。
        # 不回到片头的话，第一次轮询就会判定到线，实际一秒都没看。
        try:
            el.evaluate(JS_SEEK, 0.0)
            log.info("  直播回放按累计观看时长核验 → 已回到片头，按真实时长重看")
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  回到片头失败（忽略）: {str(exc)[:60]}")

    _kick(el, rate, frame, log)

    limit_s = float(vcfg.timeout_per_video_min) * 60
    poll = max(1.0, float(vcfg.poll_interval_s))
    start = time.monotonic()
    last_ct = -1.0
    stall = 0
    no_dur = 0
    paused_cnt = 0
    hidden_ticks = 0
    last_alive = 0.0
    last_overlay_check = 0.0
    # 直播回放的真实观看累计（仅“在播 + 页面可见 + 1x”时计时）
    real_watch = 0.0
    last_tick = start
    last_visible = False
    seek_blocked = False
    # 每 45 秒动一次鼠标：鼠标长时间静止时平台可能判为挂机、不计观看时长
    # （实测纯视频章节全部复核失败，而带测验的章节因做题时鼠标在动反而成功）
    alive_every = 45.0
    # 网络线路自动切换：公网1 → 公网2 → 本校，每 10 秒查一次错误提示
    line_attempt = 0
    line_next_at = 15.0
    rate_resets = 0            # 播放器把倍速改回去的次数

    while True:
        elapsed = time.monotonic() - start
        if elapsed >= limit_s:
            return "failed", (f"播放超时（{vcfg.timeout_per_video_min} 分钟），"
                              f"最后已知进度 {max(last_ct, 0.0):.0f}s")
        # 平台弹出「多终端登录」提示：这条只是"有设备登入"的通知，本程序自身重新登录
        # 也会触发。交给 keepalive（_ensure_session）做权威探测并给出结论：
        #   - 未被顶号（会话探测正常）→ 继续播放当前视频，不中断、不空等、不重登；
        #   - 确实被顶号 → 自动重登成功后结束本视频，知识点进入本轮重试队列。
        if getattr(session, "multi_terminal_alert", False):
            log.warning("[会话] 播放中出现多终端登录提示 → 立即核验会话是否被顶号")
            recovered = False
            if keepalive is not None:
                try:
                    recovered = bool(keepalive("视频播放"))
                except Exception as exc:  # noqa: BLE001
                    log.debug(f"keepalive 回调异常（忽略）: {str(exc)[:60]}")
            if getattr(session, "multi_terminal_kicked", False):
                # 探测确认真的被顶号；重登成功则本视频稍后重试，失败则如实上报
                if recovered:
                    return "manual", "确认被顶号，已自动重连，本知识点稍后重试"
                return "manual", "确认被顶号，自动重连未成功"
            # 未被顶号（含探测正常/keepalive 缺席）：会话仍可用，继续播放
            log.info("[会话] 核验结论=未被顶号，会话正常 → 继续播放当前视频")
            session.multi_terminal_alert = False
        # 会话健康检查：掉线/断网时由 runner 负责自动重登录或等待恢复
        if keepalive is not None:
            try:
                if not keepalive("视频播放"):
                    return "manual", "播放期间会话中断且未恢复（已看时长保留在平台，重跑会接着算）"
            except Exception as exc:  # noqa: BLE001
                log.debug(f"keepalive 回调异常（忽略）: {str(exc)[:60]}")
        popup.tick(page)
        session.keep_alive()
        elapsed = time.monotonic() - start
        if elapsed >= limit_s:
            continue  # 会话恢复也可能耗时，下轮直接走统一的超时出口。
        try:
            state = el.evaluate(JS_STATE)
            if not isinstance(state, dict):
                raise ValueError("播放器未返回有效状态")
        except Exception:  # noqa: BLE001
            frame2, el2 = find_video_element(page, timeout_s=min(8.0, limit_s - elapsed))
            if el2 is None:
                if time.monotonic() - start >= limit_s:
                    continue
                return "manual", "视频元素丢失（页面可能已跳转）"
            el = el2
            if frame2 is not None:
                frame = frame2
            last_ct = -1.0
            stall = 0
            remaining = limit_s - (time.monotonic() - start)
            if remaining > 0:
                time.sleep(min(0.25, remaining))
            continue

        # ★ 倍速保持：播放器常把 playbackRate 偷偷改回 1x（防刷课）。
        #   旧实现只在开头和弹窗时设一次，之后只读不写——日志写着「采用 3x」，
        #   实际却按 1x 播放（实测三个区间精确 1.00x）。这里发现被改回就立刻改回来。
        #   但不能无限重设：12-10 真机上有个视频根本不让倍速，旧逻辑跟它拉锯了 80 多次
        #   （每 20 次才打一条日志，看着像没事）。所以重设达到上限就承认「这个视频
        #   不接受该倍速」，改按播放器的实际倍速播，不再重设。
        actual_rate = float(state.get("rate") or 1.0)
        if rate > 1.01 and actual_rate + 0.01 < rate and not state.get("paused"):
            if rate_resets >= RATE_RESET_LIMIT:
                rate = max(1.0, actual_rate)
                log.warning(f"  该视频不接受 {target_rate:g}x（已重设 {rate_resets} 次仍被改回）"
                            f"→ 改按 {rate:g}x 播放，不再重设")
            else:
                got = None
                if rate_via_ui:
                    # 优先再走播放器自己的倍速菜单，避免和它的内部状态拉锯
                    st, ui_rate = set_rate_via_ui(frame, el, rate, log)
                    if st == "ui":
                        got = float(ui_rate)
                if got is None:
                    try:
                        got = float(el.evaluate(JS_SET_RATE, rate) or 1.0)
                    except Exception as exc:  # noqa: BLE001
                        log.debug(f"  重设倍速失败（忽略）: {str(exc)[:60]}")
                        got = None
                if got is None:
                    rate = max(1.0, actual_rate)
                    rate_resets = RATE_RESET_LIMIT
                    log.warning(f"  播放器把倍速改回 {actual_rate:g}x，倍速按钮也设不回去"
                                f"→ 按 {rate:g}x 播放，不再重设")
                elif got + 0.01 < rate:
                    rate_resets += 1
                    if got > 1.01:
                        rate = got
                        log.warning(f"  播放器把倍速改回 {actual_rate:g}x → 仅接受 {got:g}x，降为 {rate:g}x"
                                    f"（本视频第 {rate_resets}/{RATE_RESET_LIMIT} 次）")
                    else:
                        log.warning(f"  播放器把倍速改回 {actual_rate:g}x，重设未生效（仍为 {got:g}x，"
                                    f"本视频第 {rate_resets}/{RATE_RESET_LIMIT} 次）")
                else:
                    rate_resets += 1
                    log.warning(f"  播放器把倍速改回 {actual_rate:g}x → 已重设为 {got:g}x"
                                f"（本视频第 {rate_resets}/{RATE_RESET_LIMIT} 次）")

        if elapsed - last_overlay_check >= 4:
            last_overlay_check = elapsed
            overlay = tick_video_overlays(page, log, quiz_solver=quiz_solver,
                                          dump_dir=getattr(cfg, "output_dir", None))
            if overlay == "continue":
                _kick(el, rate, frame, log)
            elif overlay == "quiz_solved":
                _kick(el, rate, frame, log)
            elif overlay == "quiz_wrong":
                return "failed", f"{POPUP_WRONG_NOTE}，本轮跳过此任务点"
            elif overlay == "quiz":
                return "failed", "视频弹题未完成，本轮跳过此任务点"

        # 平台规则：观看时「不可离开或将页面最小化」；后台运行可能导致不计时
        hidden_now = False
        visibility_known = False
        try:
            vis = page.evaluate(JS_VISIBILITY)
            visibility_known = isinstance(vis, dict) and isinstance(vis.get("hidden"), bool)
            if visibility_known and vis["hidden"]:
                hidden_now = True
                hidden_ticks += 1
                if hidden_ticks in (2, 30):
                    log.warning("  浏览器窗口处于后台/最小化：平台可能暂停计时或不计入观看时长，"
                                "请保持该窗口可见（勿最小化）")
            else:
                hidden_ticks = 0
        except Exception:  # noqa: BLE001
            pass

        dur = state.get("dur", 0)
        ct = state.get("ct", 0)
        now = time.monotonic()
        visible = visibility_known and not hidden_now
        if require_real_watch and last_ct >= 0 and last_visible and visible:
            # 等待缓冲时 paused 也可能为 False。只累计确实前进的、符合正常倍速的部分。
            delta = ct - last_ct
            observed = now - last_tick
            if 0.99 <= actual_rate <= 1.01 and 0 < delta <= observed + 0.5:
                real_watch += min(delta, observed)
        last_tick = now
        last_visible = visible

        # 拟人保活：播放期间定期小幅移动鼠标（不点击，避免把视频点暂停），
        # 让平台看到"人还在看"，避免防挂机机制把这段时间判为无效观看。
        if elapsed - last_alive >= alive_every:
            last_alive = elapsed
            try:
                box = page.viewport_size or {"width": 1280, "height": 720}
                w = max(1, box["width"] - 320)
                h = max(1, box["height"] - 320)
                page.mouse.move(
                    160 + (int(elapsed) * 37) % w,
                    160 + (int(elapsed) * 61) % h,
                    steps=10,
                )
            except Exception:  # noqa: BLE001
                pass

        if expected_duration and dur > 0 and not duration_matches(dur, expected_duration):
            return "manual", (f"播放器加载的不是目标小任务点视频"
                             f"（{dur:.0f}s vs 目标 {expected_duration:.0f}s）")

        reached = state.get("ended") or (dur > 0 and ct >= dur * completion - 0.4)
        if require_real_watch:
            need = dur * completion if dur > 0 else 0.0
            if need > 0 and real_watch >= need:
                log.info(f"  已真实观看 {real_watch/60:.1f} 分钟"
                         f"（需 {need/60:.1f} 分钟）→ 完成")
                break
            if state.get("ended") or (dur > 0 and ct >= dur - 0.05):
                if need > 0:
                    if seek_blocked:
                        return "manual", (f"回放不允许拖动进度，真实观看仅 "
                                          f"{real_watch/60:.1f}/{need/60:.1f} 分钟，需人工处理")
                    # 位置到片尾但累计观看时长不够（倍速/拖动导致），回到片头继续累计
                    log.info(f"  播放位置已到片尾，但真实观看仅 {real_watch/60:.1f}/"
                             f"{need/60:.1f} 分钟 → 回到片头继续")
                    before = ct
                    try:
                        el.evaluate(JS_SEEK, 0.0)
                    except Exception:  # noqa: BLE001
                        pass
                    page.wait_for_timeout(1200)
                    try:
                        after = float((el.evaluate(JS_STATE) or {}).get("ct") or 0)
                    except Exception:  # noqa: BLE001
                        after = before
                    if after >= before - 1.0 and after >= dur * completion - 1.0:
                        # 位置仍在完成线附近说明拖动没生效（平台锁了进度条）
                        seek_blocked = True
                        log.warning("  拖动回放进度未生效 → 若再看不够将转人工")
                    last_ct = -1.0
                    stall = 0
                    _kick(el, rate, frame, log)
                    continue
                log.info(f"  播放完成（用时 {elapsed/60:.1f} 分钟）")
                break
        elif reached:
            if dur > 0 and ct < dur - 0.5:
                log.info(f"  已达到完成线 {completion:.0%}（{ct:.0f}/{dur:.0f}s，"
                         f"用时 {elapsed/60:.1f} 分钟）")
            else:
                log.info(f"  播放完成（用时 {elapsed/60:.1f} 分钟）")
            break

        if dur <= 0:
            no_dur += 1
            if no_dur in (5, 15):
                _kick(el, rate, frame, log)
            if no_dur >= 40:
                return "failed", "视频长时间未加载出时长（可能网络或播放器异常）"
        else:
            no_dur = 0

        if state.get("paused"):
            paused_cnt += 1
            if paused_cnt in (3, 10):
                _kick(el, rate, frame, log)
        else:
            paused_cnt = 0

        # 进度停滞：倍速被重置或播放器暂停
        if abs(ct - last_ct) < 0.01:
            stall += 1
            if stall == 3:
                log.debug("  进度停滞，重新应用倍速并尝试继续播放")
                try:
                    el.evaluate(JS_PLAY, rate)
                except Exception:  # noqa: BLE001
                    pass
            if stall >= 8:
                try:
                    el.click(timeout=2000)
                except Exception:  # noqa: BLE001
                    pass
                _kick(el, rate, frame, log)
                stall = 0
        else:
            stall = 0
        last_ct = ct

        # 网络波动：播放器弹出「网络链接错误 → 选线路」会让进度永远停在 0，
        # 不处理就只能干等到播放超时。依次点公网1 / 公网2 / 本校，
        # 每条之间留 10 秒观察是否恢复；三轮都无效则冷却 1 分钟再试。
        if elapsed >= line_next_at:
            line_next_at = elapsed + 10.0
            err_frame = find_network_error(page)
            stalled_zero = elapsed > 40 and dur > 0 and ct < 0.5 and stall >= 4
            if err_frame is not None or stalled_zero:
                target = err_frame if err_frame is not None else frame
                idx = line_attempt % len(LINE_ALIASES)
                label = LINE_ALIASES[idx][0]
                clicked, hit = switch_network_line(target, log, idx)
                if not clicked and target is not frame:
                    # 错误文案可能在主页面，线路按钮却在播放器 frame 里
                    clicked, hit = switch_network_line(frame, log, idx)
                if clicked:
                    log.warning(f"  [网络] 播放异常 → 已点击线路「{label}」"
                                f"（命中 {hit}；依次尝试 公网1→公网2→本校）")
                    line_attempt += 1
                    line_next_at = elapsed + 10.0
                    if line_attempt >= len(LINE_ALIASES):
                        line_attempt = 0
                        line_next_at = elapsed + 60.0
                    # 切线路会重建播放器元素，重新定位并 kick
                    try:
                        page.wait_for_timeout(1200)
                        remaining = limit_s - (time.monotonic() - start)
                        frame2, el2 = find_video_element(page, timeout_s=min(8.0, max(0.0, remaining)))
                        if el2 is not None:
                            el, frame = el2, (frame2 or frame)
                            last_ct = -1.0
                            _kick(el, rate, frame, log)
                    except Exception as exc:  # noqa: BLE001
                        log.debug(f"  切线路后重新定位播放器失败（忽略）: {str(exc)[:60]}")
                    continue
                log.debug(f"  [网络] 线路「{label}」未找到可点元素，稍后重试")
                line_next_at = elapsed + 20.0
            elif err_frame is None and ct > 0.5:
                line_attempt = 0

        if int(elapsed) % 60 < poll and dur > 0:
            extra = f" · 已真实观看 {real_watch/60:.1f} 分钟" if require_real_watch else ""
            log.info(f"  进度 {ct:.0f}/{dur:.0f}s ({ct/dur*100:.0f}%)"
                     f" · 完成线 {completion:.0%} · 实际倍速 {actual_rate:g}x{extra}")
        remaining = limit_s - (time.monotonic() - start)
        if remaining > 0:
            time.sleep(min(poll, remaining))

    # 给平台一点时间登记完成状态。
    # 实测：纯视频章节播完立刻切走，平台常判「仍显示 1 个未完成」；
    # 而带测验的章节因为多停留了几分钟做题，视频反而被登记上了。
    # 因此这里主动多停留 ~20 秒并保持页面活跃（鼠标微动 + 轻微滚动），
    # 让播放器的最后一次心跳/上报有机会送达。
    page.wait_for_timeout(6000)
    try:
        for i in range(3):
            box = page.viewport_size or {"width": 1280, "height": 720}
            page.mouse.move(
                120 + (i * 97) % max(1, box["width"] - 240),
                120 + (i * 61) % max(1, box["height"] - 240),
                steps=10,
            )
            page.evaluate("(d) => window.scrollBy(0, d)", 6 if i % 2 == 0 else -6)
            page.wait_for_timeout(4500)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"播放后保活异常（忽略）: {str(exc)[:60]}")
    popup.tick(page)
    return "done", f"播放完成 rate={rate}x"
