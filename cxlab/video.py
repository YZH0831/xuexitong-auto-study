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
# 超星视频播放器内的批注 / 互动题（选择器取自开源项目 uXueScript 的实测结构）
VIDEO_ANNOTATION_CONTINUE = ".ans-videoannotation .continueLearn"
VIDEO_QUIZ_ROOT = ".ans-videoquiz"
VIDEO_QUIZ_ITEM = ".tkItem"
VIDEO_QUIZ_TITLE = ".tkItem_title"
VIDEO_QUIZ_OPTION = ".ans-videoquiz-opt"
VIDEO_QUIZ_SUBMIT = "#videoquiz-submit"
VIDEO_QUIZ_CONTINUE = "#videoquiz-continue"
# 从高到低探测；播放器拒绝时自动降到下一档。
SPEED_CANDIDATES = (3.0, 2.5, 2.0, 1.75, 1.5, 1.25)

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


def solve_video_quiz(frame, log, solver, quiz_root=None):
    """尝试用外部答题器完成当前视频弹题，返回 (是否已提交, 说明)。

    结构参考超星播放器：.ans-videoquiz / .tkItem / .ans-videoquiz-opt /
    #videoquiz-submit / #videoquiz-continue。
    """
    try:
        root = quiz_root or frame.query_selector(VIDEO_QUIZ_ROOT)
        if root is None or not root.is_visible():
            return False, "未找到视频弹题容器"
        items = root.query_selector_all(VIDEO_QUIZ_ITEM) or []
        if not items:
            return False, "视频弹题没有题目项"
        for item in items:
            title = _text_of(item.query_selector(VIDEO_QUIZ_TITLE)) or _text_of(item)
            options = item.query_selector_all(VIDEO_QUIZ_OPTION) or []
            if not title or len(options) < 2:
                return False, "视频弹题题干/选项不完整"
            texts = [_text_of(o) for o in options]
            inputs = []
            for opt in options:
                try:
                    inp = opt.query_selector("input")
                    inputs.append((inp.get_attribute("type") or "").lower() if inp else "")
                except Exception:  # noqa: BLE001
                    inputs.append("")
            is_multi = any(t == "checkbox" for t in inputs)
            qtype = "multi" if is_multi else "single"
            if len(options) == 2 and any(t in ("对", "正确", "√") for t in texts):
                qtype = "judge"
            answer, _conf, _reason = solver(
                title, [{"letter": chr(65 + i), "text": t} for i, t in enumerate(texts)], qtype,
            )
            if not answer:
                return False, f"视频弹题未得到答案：{title[:30]}"
            letters = set(re.findall(r"[A-Z]", str(answer).upper()))
            if not letters:
                if str(answer).strip() in ("对", "正确", "√"):
                    letters = {"A"}
                elif str(answer).strip() in ("错", "不正确", "×"):
                    letters = {"B"}
            clicked = 0
            for i, opt in enumerate(options):
                if chr(65 + i) not in letters:
                    continue
                try:
                    label = opt.query_selector("label") or opt
                    label.click(timeout=2500)
                    clicked += 1
                except Exception:  # noqa: BLE001
                    continue
            if not clicked:
                return False, f"视频弹题答案无法落到选项：{answer}"
        submit = root.query_selector(VIDEO_QUIZ_SUBMIT) or frame.query_selector(VIDEO_QUIZ_SUBMIT)
        if submit is not None and submit.is_visible():
            submit.click(timeout=3000)
            frame.wait_for_timeout(800)
        cont = None
        for _ in range(4):
            cont = root.query_selector(VIDEO_QUIZ_CONTINUE) or frame.query_selector(VIDEO_QUIZ_CONTINUE)
            if cont is not None and cont.is_visible():
                cont.click(timeout=3000)
                break
            frame.wait_for_timeout(500)
        log.info("  视频弹题已自动作答并提交")
        return True, "视频弹题已自动作答"
    except Exception as exc:  # noqa: BLE001
        log.warning(f"  视频弹题自动作答失败: {str(exc)[:100]}")
        return False, "视频弹题自动作答异常"


def tick_video_overlays(page, log, quiz_solver=None):
    """处理视频播放期间的批注/互动题。

    返回：
      continue    — 已点击批注的“继续学习”
      quiz_solved — 弹题已自动作答
      quiz        — 检测到视频互动题但无法作答（交给本地助手/人工）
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
            quiz = frame.query_selector(VIDEO_QUIZ_ROOT)
            if quiz is not None and quiz.is_visible():
                if quiz_solver is not None:
                    ok, detail = solve_video_quiz(frame, log, quiz_solver, quiz)
                    if ok:
                        return "quiz_solved"
                    log.warning(f"  {detail} → 转本地助手/人工")
                else:
                    log.warning("  检测到视频弹题（未配置大模型）→ 转本地助手/人工")
                return "quiz"
        except Exception:  # noqa: BLE001
            continue
    return ""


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
    if force_1x:
        log.info("  检测到平台明确限制倍速 → 本次按 1 倍速播放")
    elif rate > 1.0:
        actual = probe_playback_rate(el, rate)
        if actual + 0.01 < rate:
            log.info(f"  播放器只接受 {actual:g}x（请求 {rate:g}x）→ 采用实际倍速")
            rate = actual
        else:
            log.info(f"  检测到播放器可调倍速 → 采用 {rate:g}x")
    else:
        log.info(f"  播放倍速: {rate:g}x")
    if rule_min:
        log.info(f"  平台要求累计观看 {rule_min} 分钟")
    log.info(f"  完成线: 观看 {completion:.0%} 即视为完成")

    # 视频弹题自动作答（只在配置了可用大模型时启用；否则转本地助手/人工）。
    quiz_solver = None
    if bool(vcfg.get("answer_popup_quiz", True)):
        try:
            from .llm_answer import LLMAnswer
            _llm = LLMAnswer(cfg, log)
            _ok, _why = _llm.available()
            if _ok:
                quiz_solver = _llm.solve
                log.info("  视频弹题自动作答：已启用（大模型）")
            else:
                log.debug(f"  视频弹题自动作答未启用：{_why}")
        except Exception as exc:  # noqa: BLE001
            log.debug(f"  视频弹题自动作答初始化失败: {str(exc)[:80]}")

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
    start = time.time()
    last_ct = -1.0
    stall = 0
    no_dur = 0
    paused_cnt = 0
    hidden_ticks = 0
    last_alive = 0.0
    last_overlay_check = 0.0
    # 直播回放的真实观看累计（仅“在播 + 页面可见 + 1x”时计时）
    real_watch = 0.0
    last_tick = time.time()
    seek_blocked = False
    # 每 45 秒动一次鼠标：鼠标长时间静止时平台可能判为挂机、不计观看时长
    # （实测纯视频章节全部复核失败，而带测验的章节因做题时鼠标在动反而成功）
    alive_every = 45.0
    # 网络线路自动切换：公网1 → 公网2 → 本校，每 10 秒查一次错误提示
    line_attempt = 0
    line_next_at = 15.0

    while True:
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
        elapsed = time.time() - start
        try:
            state = el.evaluate(JS_STATE)
        except Exception:  # noqa: BLE001
            frame2, el2 = find_video_element(page, timeout_s=8)
            if el2 is None:
                return "manual", "视频元素丢失（页面可能已跳转）"
            el = el2
            if frame2 is not None:
                frame = frame2
            continue

        if elapsed - last_overlay_check >= 4:
            last_overlay_check = elapsed
            overlay = tick_video_overlays(page, log, quiz_solver=quiz_solver)
            if overlay == "continue":
                _kick(el, rate, frame, log)
            elif overlay == "quiz_solved":
                _kick(el, rate, frame, log)
            elif overlay == "quiz":
                return "manual", "视频弹题出现，需本地助手/人工作答"

        # 平台规则：观看时「不可离开或将页面最小化」；后台运行可能导致不计时
        hidden_now = False
        try:
            vis = page.evaluate(JS_VISIBILITY)
            if vis and vis.get("hidden"):
                hidden_now = True
                hidden_ticks += 1
                if hidden_ticks in (2, 30):
                    log.warning("  浏览器窗口处于后台/最小化：平台可能暂停计时或不计入观看时长，"
                                "请保持该窗口可见（勿最小化）")
            else:
                hidden_ticks = 0
        except Exception:  # noqa: BLE001
            pass

        # 真实观看累计：只在“正在播 + 页面可见 + 1x”时计时，
        # 因为平台按真实时长核验，倍速与后台都不计入。
        now = time.time()
        if require_real_watch:
            if (not state.get("paused")) and (not hidden_now) and rate <= 1.01:
                real_watch += max(0.0, now - last_tick)
        last_tick = now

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

        dur = state.get("dur", 0)
        ct = state.get("ct", 0)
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
            if reached:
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
                        frame2, el2 = find_video_element(page, timeout_s=8)
                        if el2 is not None:
                            el, frame = el2, (frame2 or frame)
                            _kick(el, rate, frame, log)
                    except Exception as exc:  # noqa: BLE001
                        log.debug(f"  切线路后重新定位播放器失败（忽略）: {str(exc)[:60]}")
                    continue
                log.debug(f"  [网络] 线路「{label}」未找到可点元素，稍后重试")
                line_next_at = elapsed + 20.0
            elif err_frame is None and ct > 0.5:
                line_attempt = 0

        if elapsed > limit_s:
            return "failed", f"播放超时（{vcfg.timeout_per_video_min} 分钟），进度 {ct:.0f}s"

        if int(elapsed) % 60 < poll and dur > 0:
            extra = f" · 已真实观看 {real_watch/60:.1f} 分钟" if require_real_watch else ""
            log.info(f"  进度 {ct:.0f}/{dur:.0f}s ({ct/dur*100:.0f}%)"
                     f" · 完成线 {completion:.0%}{extra}")
        time.sleep(poll)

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
