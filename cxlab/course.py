# -*- coding: utf-8 -*-
"""课程定位、章节树与任务点解析、平台状态核验。"""
import html
import json
import re
import threading
import time
import urllib.parse
from datetime import date
from pathlib import Path

HOME_URL = "https://i.chaoxing.com/"
COURSES_URL = "https://mooc1.chaoxing.com/visit/courses"


STATUS_LABELS = {
    "active": "可处理",
    "ended": "已结束",
    "dropped": "已退课",
    "not_started": "未开课",
    "unknown": "状态未知",
}

# 开课时间：2026-09-01～2026-12-31（平台混用全角～与半角~）
DATE_RANGE_RE = re.compile(
    r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*[~～\-—–至到]{1,2}\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
)
DEADLINE_RES = [
    re.compile(r"(?:截止日期|截止时间|结束时间|结课时间|截止)[：:]\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"),
    re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*(?:截止|结束)"),
]
# 「已结束/已退课」列表入口（在课程列表 iframe 内）
ENDED_LIST_SELECTOR = "#endCourseListHref"
DROP_LIST_SELECTOR = "#dropCourseListHref"
JS_SUB_LIST_CARDS = r"""
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('li.course, [courseid]').forEach((el) => {
    const nameEl = el.querySelector('.course-name');
    const t = ((nameEl ? nameEl.innerText : el.innerText) || '').replace(/\s+/g, ' ').trim();
    // 已结束/已退课列表的卡片常没有 courseid 属性，ID 只在链接里
    let cid = el.getAttribute('courseid') || '';
    const link = el.querySelector('a[href*="courseid"]') || (el.tagName === 'A' ? el : null);
    const href = link ? (link.getAttribute('href') || '') : '';
    if (!cid) {
      const m = /courseid=(\d+)/i.exec(href);
      if (m) cid = m[1];
    }
    if (!cid || seen.has(cid)) return;
    seen.add(cid);
    out.push({ courseid: cid, text: t.slice(0, 140) });
  });
  return out;
}
"""


SINGLE_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")


def _mk_date(y, m, d):
    try:
        return date(int(y), int(m), int(d))
    except Exception:  # noqa: BLE001
        return None


def _parse_single_date(text):
    """解析纯日期串（用于 deadline_overrides），如 2026-10-01 / 2026/10/1。"""
    m = SINGLE_DATE_RE.search(text or "")
    return _mk_date(*m.groups()) if m else None


def parse_course_dates(text):
    """从课程卡片文本解析 (开课日期, 结束日期)；解析不到为 None。"""
    text = (text or "").replace(" ", "")
    start = end = None
    m = DATE_RANGE_RE.search(text)
    if m:
        start = _mk_date(*m.groups()[:3])
        end = _mk_date(*m.groups()[3:])
    else:
        for pat in DEADLINE_RES:
            m = pat.search(text)
            if m:
                end = _mk_date(*m.groups())
                break
    return start, end


def classify_course(card, cfg, excluded=None, today=None):
    """判定单门课程状态 → (status, reason)。

    优先级：① 平台「已结束/已退课」标记 ② 配置手工覆盖 ③ 卡片日期范围
    ④ 无法判定 → unknown（按 unknown_status_policy 处理）
    """
    today = today or date.today()
    cid = str(card.get("course_id") or "")

    # ★ 手工"强制处理"优先级最高：即便平台把课标成已结束，用户明确要求做就做
    overrides = cfg.course.get("deadline_overrides") or {}
    for key, spec in overrides.items():
        if not match_course(card, key):
            continue
        spec_s = str(spec).strip()
        if spec_s.lower() in ("none", "ignore", "always", "force", "忽略", "强制"):
            return "active", "手工指定：始终处理（已覆盖平台标记）"
        break

    if excluded and cid in excluded:
        tag = excluded[cid]
        return ("dropped" if "退课" in tag else "ended"), f"平台标记：{tag}"

    for key, spec in overrides.items():
        if not match_course(card, key):
            continue
        spec_s = str(spec).strip()
        d = _parse_single_date(spec_s) or parse_course_dates(spec_s)[1]
        if d:
            return ("ended" if d < today else "active"), f"手工截止日期 {d.isoformat()}"
        return "active", f"手工指定：{spec_s}"

    start, end = parse_course_dates(card.get("text") or "")
    if start and start > today:
        return "not_started", f"{start.isoformat()} 才开课"
    if end:
        if end < today:
            if bool(cfg.course.get("skip_past_deadline", True)):
                return "ended", f"结束时间 {end.isoformat()} 已过（逾期 {(today - end).days} 天）"
            return "active", f"结束时间已过，但按配置仍处理（{end.isoformat()}）"
        return "active", f"开课中（{start.isoformat() if start else '?'} ~ {end.isoformat()}）"
    return "unknown", "卡片无日期信息"


JS_IFRAME_INFO = r"""
() => {
  const fr = document.querySelector('#frame_content') || document.querySelector('iframe[src*="visit"]');
  return fr ? { src: fr.src || '', id: fr.id || '' } : null;
}
"""
JS_SET_IFRAME_SRC = r"""
(u) => {
  const fr = document.querySelector('#frame_content') || document.querySelector('iframe[src*="visit"]');
  if (!fr) return false;
  fr.src = u;
  return true;
}
"""


def _open_sub_list(session, cfg, log, selector, url_key, label, url_path=""):
    """打开课程列表里的「已结束/已退课」子列表并取回卡片。

    主路径：直接把课程 iframe 的 src 指到子列表地址（确定性高，不依赖页面 JS 初始化）；
    兜底：点击列表页上的入口链接。
    """
    page = session.page
    try:
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=int(cfg.login.nav_timeout_ms))
    except Exception as exc:  # noqa: BLE001
        log.debug(f"打开学习空间失败: {str(exc)[:60]}")

    # 等 iframe 就绪
    info = None
    for _ in range(10):
        try:
            info = page.evaluate(JS_IFRAME_INFO)
        except Exception:  # noqa: BLE001
            info = None
        if info and info.get("src"):
            break
        page.wait_for_timeout(1000)

    navigated = False
    if info and info.get("src") and url_path:
        try:
            parts = urllib.parse.urlsplit(info["src"])
            full = f"{parts.scheme}://{parts.netloc}{url_path}"
            page.evaluate(JS_SET_IFRAME_SRC, full)
            navigated = True
            log.debug(f"{label}: iframe → {full}")
        except Exception as exc:  # noqa: BLE001
            log.debug(f"{label}: 切换 iframe 失败 {str(exc)[:60]}")

    if not navigated:
        # 兜底：找入口链接点击
        frame = None
        for f in all_frames(page):
            if "visit/" in (f.url or ""):
                frame = f
                break
        if frame is None:
            return []
        try:
            el = None
            for _ in range(8):
                el = frame.query_selector(selector)
                if el is not None and el.is_visible():
                    break
                page.wait_for_timeout(1000)
            if el is None:
                log.debug(f"未找到 {label} 入口")
                return []
            el.click(timeout=8000)
        except Exception as exc:  # noqa: BLE001
            log.debug(f"打开{label}失败: {str(exc)[:70]}")
            return []

    # 等子列表帧出现（最多 7 秒；列表多半很快出来，空列表也不必久等）
    target = None
    deadline = time.time() + 7
    while time.time() < deadline and target is None:
        for f in all_frames(page):
            if url_key in (f.url or ""):
                target = f
                break
        if target is None:
            page.wait_for_timeout(500)
    if target is None:
        log.debug(f"{label}: 未等到子列表帧")
        return []

    # 等卡片渲染（最多 4 秒）
    for _ in range(4):
        try:
            if target.query_selector("li.course, [courseid]"):
                break
        except Exception:  # noqa: BLE001
            break
        page.wait_for_timeout(1000)
    try:
        return target.evaluate(JS_SUB_LIST_CARDS) or []
    except Exception:  # noqa: BLE001
        return []


def fetch_excluded_courses(session, cfg, log):
    """读取平台「已结束课程 / 已退课课程」列表 → {courseId: 标签}。"""
    result = {}
    if not bool(cfg.course.skip_ended_courses):
        return result
    for label, sel, key, path in (
        ("已结束课程", ENDED_LIST_SELECTOR, "stuendcourselist", "/mooc-ans/visit/stuendcourselist"),
        ("已退课课程", DROP_LIST_SELECTOR, "getdropclazzlist", "/mooc-ans/visit/getdropclazzlist"),
    ):
        cards = _open_sub_list(session, cfg, log, sel, key, label, url_path=path)
        added = 0
        for c in cards:
            cid = str(c.get("courseid") or "")
            if cid and cid not in result:
                result[cid] = label
                added += 1
        if cards:
            log.info(f"平台列表「{label}」：{added} 门")
    return result


def annotate_courses(session, cfg, log, cards):
    """给课程卡片补充状态判定结果（status / status_reason）。"""
    try:
        excluded = fetch_excluded_courses(session, cfg, log)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"读取平台结束/退课列表失败（不影响其它判定）: {str(exc)[:70]}")
        excluded = {}
    for c in cards:
        status, reason = classify_course(c, cfg, excluded=excluded)
        c["status"] = status
        c["status_reason"] = reason
    return cards


def filter_by_status(cards, cfg, log):
    """按策略过滤课程 → (保留, 排除)。"""
    policy = str(cfg.course.deadline_policy or "skip").strip().lower()
    if policy in ("all", "off", "none", "不判断"):
        return list(cards), []
    mark_only = policy == "mark"
    keep_unknown = str(cfg.course.unknown_status_policy or "keep").strip().lower() != "skip"

    kept, dropped = [], []
    for c in cards:
        st = c.get("status") or "unknown"
        label = STATUS_LABELS.get(st, st)
        if mark_only:
            kept.append(c)
            continue
        if st in ("ended", "dropped"):
            dropped.append(c)
            continue
        if st == "not_started" and bool(cfg.course.skip_not_started):
            dropped.append(c)
            continue
        if st == "unknown" and not keep_unknown:
            dropped.append(c)
            continue
        kept.append(c)
    for c in dropped:
        log.info(f"排除课程：{c['name']}（{STATUS_LABELS.get(c.get('status'), '')}："
                 f"{c.get('status_reason', '')}）")
    if dropped:
        log.info(f"共排除 {len(dropped)} 门；剩余 {len(kept)} 门待处理")
    return kept, dropped


def split_tokens(value):
    """把配置项/命令行参数解析成关键词列表（支持逗号分隔字符串或列表）。"""
    if not value:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，;；]", value)
    else:
        parts = list(value)
    return [str(p).strip() for p in parts if str(p).strip()]


def match_course(card, token):
    """命中判定：课程名包含关键词，或 courseId/clazzid 完全相等。"""
    t = (token or "").strip()
    if not t:
        return False
    if t in (card.get("course_id"), card.get("clazzid")):
        return True
    return t in (card.get("name") or "")


def label_for(index):
    """1 → A，2 → B，…，27 → AA（Excel 列名风格）。"""
    s = ""
    i = int(index)
    while i > 0:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


def label_index(token):
    """字母标签 → 1-based 序号（A→1，AA→27）；非法返回 None。"""
    t = (token or "").strip().upper()
    if not t or not t.isalpha() or len(t) > 3:
        return None
    n = 0
    for ch in t:
        n = n * 26 + (ord(ch) - 64)
    return n or None


def is_all_spec(spec):
    """是否表示「全部」（all / * / 全部 / 空）。"""
    s = str(spec or "").strip().lower()
    return s in ("", "all", "*", "全部", "所有", "全选")


def parse_index_spec_ordered(spec, total=None):
    """解析多选表达式 → 按书写顺序排列的 1-based 序号列表（去重、保序）。

    与 parse_index_spec 的区别：不按序号（字母）排序，写 `C A B` 就按 3,1,2 执行。
    区间按书写方向展开：`A-C` → [1,2,3]，`C-A` → [3,2,1]。
    `all`/`*`/`全部`/空 → 全部（需给 total）。无法解析的部分忽略。
    """
    if is_all_spec(spec):
        return list(range(1, int(total) + 1)) if total else []
    result, seen = [], set()

    def add(i):
        if total and not (1 <= i <= int(total)):
            return
        if i not in seen:
            seen.add(i)
            result.append(i)

    for part in re.split(r"[,，;；\s]+", str(spec).strip()):
        if not part:
            continue
        m = re.match(r"^([A-Za-z]+)\s*[-~]\s*([A-Za-z]+)$", part)
        if m:
            a, b = label_index(m.group(1)), label_index(m.group(2))
            if a and b:
                step = 1 if a <= b else -1
                for i in range(a, b + step, step):
                    add(i)
            continue
        m = re.match(r"^(\d+)\s*[-~]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            step = 1 if a <= b else -1
            for i in range(a, b + step, step):
                add(i)
            continue
        if part.isdigit():
            add(int(part))
            continue
        li = label_index(part)
        if li:
            add(li)
    return result


def parse_index_spec(spec, total=None):
    """解析多选表达式 → set(1-based 序号)。

    只表达「包含哪些」，不表达顺序；要按用户输入顺序执行请用 parse_index_spec_ordered。
    """
    return set(parse_index_spec_ordered(spec, total))


def match_courses_in_order(cards, tokens):
    """按 tokens 的先后顺序挑课程（同一 token 命中多门时仍按列表顺序），并去重。

    `--select` / `selected_courses` 走这里：用户写「C 课, A 课」就按这个顺序刷，
    而不是按平台返回的字母/列表顺序。
    """
    chosen, seen = [], set()
    for t in tokens:
        for c in cards:
            key = (c.get("name"), c.get("course_id"), c.get("url"))
            if key in seen:
                continue
            if match_course(c, t):
                seen.add(key)
                chosen.append(c)
    return chosen


def dedup_courses(cards, log=None):
    """同名课程去重。

    真机踩坑（12-10）：平台首页把同一门课画成两张卡片（一张带开课日期、一张没有），
    而 _collect_courses 只按 (course_id, clazzid) 去重，id 缺失或不同的那张会漏网，
    结果同一门课在一轮里被跑两遍、报告里出现两条同名记录。

    规则：课程名相同，且两张卡片的 (course_id, clazzid) 相同或其中一张为空 → 视为重复，
    保留 id 更完整的那张；两张都有 id 且不同 → 可能是不同班级，都保留并告警，不静默丢。
    """
    out, by_name = [], {}
    for c in cards:
        name = (c.get("name") or "").strip()
        if not name:
            out.append(c)
            continue
        ids = (str(c.get("course_id") or ""), str(c.get("clazzid") or ""))
        kept = by_name.get(name)
        if kept is None:
            by_name[name] = c
            out.append(c)
            continue
        kept_ids = (str(kept.get("course_id") or ""), str(kept.get("clazzid") or ""))
        if ids == kept_ids or not any(ids):
            if log:
                log.warning(f"  课程列表去重：「{name}」重复卡片"
                            f"（courseId={ids[0] or '无'} clazzid={ids[1] or '无'}）→ 忽略")
            continue
        if not any(kept_ids):
            # 已保留的那张没有 id，这张更完整 → 换成这张
            if log:
                log.warning(f"  课程列表去重：「{name}」换用 id 更完整的卡片"
                            f"（courseId={ids[0]} clazzid={ids[1]}）")
            for i, x in enumerate(out):
                if x is kept:
                    out[i] = c
                    break
            by_name[name] = c
            continue
        if log:
            log.warning(f"  课程列表提示：「{name}」有同名但 id 不同的卡片"
                        f"（{kept_ids[0]}/{kept_ids[1]} 与 {ids[0]}/{ids[1]}）"
                        f"→ 都保留，可能是不同班级")
        out.append(c)
    return out


def read_line(prompt, timeout_s, log, default=""):
    """带超时的控制台输入（超时返回 default）。"""
    event = threading.Event()
    holder = {}

    def _reader():
        try:
            holder["raw"] = input(prompt).strip()
        except Exception:  # noqa: BLE001
            holder["raw"] = ""
        event.set()

    threading.Thread(target=_reader, daemon=True).start()
    if not event.wait(timeout_s):
        log.warning(f"输入超时（{timeout_s} 秒），采用默认值：{default or '（空）'}")
        return default
    raw = holder.get("raw", "")
    return raw if raw != "" else default


def print_lesson_list(chapters):
    """打印课时清单（序号 + 标题 + 状态）。"""
    print("\n----- 课时清单 -----")
    for i, ch in enumerate(chapters, 1):
        if ch.hint == 0:
            flag = "✔已完成"
        elif ch.hint:
            flag = f"待完成({ch.hint})"
        else:
            flag = ""
        print(f"  [{i:>3}] {ch.title[:54]}{('  ' + flag) if flag else ''}")
    print("----- 共 %d 个课时 -----" % len(chapters))


def pick_courses_interactively(cards, log, timeout_s=180):
    """课程勾选：字母标注 + 多选（A C F / A-C / 1,3 / all / 课程名关键词）。"""
    print("\n===== 请选择要执行的课程（可多选）=====")
    for i, c in enumerate(cards, 1):
        status = c.get("status") or "unknown"
        tag = STATUS_LABELS.get(status, status)
        print(f"  [{label_for(i):>2}] {c['name']}    [{tag}] {c.get('status_reason', '')}")
    print("  输入示例：C A F（按输入顺序执行）｜A-C（区间）｜1,3（序号）｜all（全部）｜active（只选可处理的）")
    raw = read_line(">>> 请输入后回车: ", timeout_s, log, "")
    if str(raw).strip().lower() in ("active", "可处理", "有效"):
        picked = [c for c in cards if (c.get("status") or "unknown") in ("active", "unknown")]
        log.info("已选择可处理课程：" + "、".join(c["name"] for c in picked))
        return picked
    if is_all_spec(raw):
        if not raw:
            log.warning("未输入，默认处理全部课程")
        return cards

    idx = parse_index_spec_ordered(raw, len(cards))
    if idx:
        chosen = [cards[i - 1] for i in idx]
        log.info("已选择课程（按输入顺序）：" + "、".join(c["name"] for c in chosen))
        return chosen

    picked = match_courses_in_order(cards, split_tokens(raw))
    if picked:
        log.info("已选择课程：" + "、".join(c["name"] for c in picked))
        return picked
    log.warning("未能解析你的输入，默认处理全部课程")
    return cards


class CourseInfo:
    def __init__(self, course_id="", clazzid="", cpi="", enc="", name="", url="", userid=""):
        self.course_id = course_id
        self.clazzid = clazzid
        self.cpi = cpi
        self.enc = enc
        self.name = name
        self.url = url
        self.userid = userid

    def __repr__(self):
        return (f"CourseInfo(name={self.name!r}, courseId={self.course_id}, "
                f"clazzid={self.clazzid}, cpi={self.cpi})")


class Chapter:
    def __init__(self, cid, title, element, hint=None):
        self.id = str(cid)
        self.title = title
        self.element = element
        # None=未知；0=已完成；>0=未完成任务点数；-1=橙色0(无任务点)；-2=灰色未开放(直接跳过)
        self.hint = hint

    def __repr__(self):
        return f"Chapter({self.id}, {self.title!r}, hint={self.hint})"


LOCKED_HINT = -2  # 灰色未开放小圆：不点进去、不门控、直接往下跳
LOCKED_WORDS = ("未开放", "不能查看", "暂不能学")


class TaskPoint:
    def __init__(self, title, ptype, element):
        self.title = title
        self.type = ptype          # video / document / quiz / read / live / unknown
        self.element = element

    def __repr__(self):
        return f"TaskPoint({self.type}, {self.title!r})"


TYPE_HINTS = [
    ("video", ["视频", "播放", "video", "录播"]),
    ("document", ["文档", "课件", "PPT", "ppt", "pdf", "讲义"]),
    ("quiz", ["测验", "测试", "作业", "考试", "quiz", "work", "exam", "答题"]),
    ("read", ["阅读", "文章", "read"]),
    ("live", ["直播", "live", "见面课"]),
]

# 两类完成标识：绿色勾 / 绿色小圆
GREEN_MARKER_RE = re.compile(
    r"icon_yiwanc|icon_completed|icon_check|checkmark|green|yiwanc|wancheng|(?<!in)complete|finish|done",
    re.I,
)


def is_green_marker(classes="", text=""):
    """根据类名或文字判断是否是章节树的绿色完成标识。"""
    return bool(GREEN_MARKER_RE.search(str(classes or ""))) or "已完成" in str(text or "")

ID_PATTERNS = {
    "course_id": ["courseId", "courseid", "moocId"],
    "clazzid": ["clazzid", "classId"],
    "cpi": ["cpi"],
    "enc": ["enc"],
}


def parse_ids(text):
    ids = {}
    for key, pats in ID_PATTERNS.items():
        for p in pats:
            m = re.search(re.escape(p) + r"=([0-9a-zA-Z]{1,64})", text or "")
            if m:
                ids[key] = m.group(1)
                break
    return ids


def _cookie_userid(session):
    try:
        for c in session.context.cookies():
            if c.get("name") in ("_uid", "UID"):
                return str(c.get("value", ""))
    except Exception:  # noqa: BLE001
        pass
    return ""


# ---------------- 课程列表 ----------------
COURSE_CARD_SELECTORS = [
    '[class*="courseName"]',
    '[class*="course-name"]',
    '[class*="courseItem"]',
    '[class*="course_item"]',
    '[class*="courseCard"]',
    '[class*="course-card"]',
    'a[href*="mycourse"]',
    'a[href*="courseId"]',
    'a[href*="courseid"]',
    'a[href*="clazzid"]',
    '[class*="course"] a[href]',
]

MAX_COURSES = 100


def all_frames(page):
    """返回页面所有 frame（含主框架）；课程列表、章节树可能都在 iframe 里。"""
    try:
        return list(page.frames) or [page]
    except Exception:  # noqa: BLE001
        return [page]


JS_COURSE_CARDS = r"""
(html) => {
  const doc = typeof html === 'string' ? new DOMParser().parseFromString(html, 'text/html') : document;
  const out = [];
  doc.querySelectorAll('li.course, [courseid][clazzid], li.courseItem').forEach((el) => {
    const nameEl = el.querySelector('.course-name, .courseName');
    const a = el.querySelector('a[href*="stucoursemiddle"]') || el.querySelector('a[href]');
    const url = a ? (a.getAttribute('href') || '') : '';
    const params = new URLSearchParams(url.split('?')[1] || '');
    const cid = el.getAttribute('courseid') || params.get('courseid') || params.get('courseId') || '';
    const clz = el.getAttribute('clazzid') || params.get('clazzid') || params.get('clazzId') || '';
    if (!cid || !clz) return;
    out.push({
      name: ((nameEl ? (nameEl.getAttribute('title') || nameEl.innerText) : el.innerText) || '')
        .replace(/\s+/g, ' ').trim().slice(0, 60),
      course_id: cid,
      clazzid: clz,
      text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 200),
      url,
      personid: el.getAttribute('personid') || ''
    });
  });
  return out;
}
"""


def _all_docs(page):
    """课程列表常在 iframe 里，点「更多」还可能开新标签页 → 遍历所有页面/框架。"""
    docs = []
    try:
        pages = list(page.context.pages)
    except Exception:  # noqa: BLE001
        pages = [page]
    for pg in pages:
        try:
            if pg.is_closed():
                continue
        except Exception:  # noqa: BLE001
            pass
        try:
            docs.extend(all_frames(pg))
        except Exception:  # noqa: BLE001
            docs.append(pg)
    return docs


def _normalize_course_cards(cards, base_url):
    items = []
    seen = set()
    for card in cards:
        key = (card["course_id"], card["clazzid"])
        if key in seen:
            continue
        seen.add(key)
        href = card.get("url") or ""
        url = urllib.parse.urljoin(base_url, href) if href else ""
        cpi = re.search(r"cpi=(\d+)", url)
        items.append({
            "name": (card.get("name") or "").strip(), "url": url,
            "course_id": key[0], "clazzid": key[1],
            "cpi": cpi.group(1) if cpi else (card.get("personid") or ""),
            "text": card.get("text") or "",
        })
    return items


def _collect_courses(page):
    """跨页面 / 跨 frame 采集课程卡片（单次 JS/帧）。"""
    cards = []
    for frame in _all_docs(page):
        try:
            cards.extend(frame.evaluate(JS_COURSE_CARDS) or [])
        except Exception:  # noqa: BLE001
            continue
    return _normalize_course_cards(cards, HOME_URL)


def _courses_from_list_page(session, log):
    """学习空间卡住时，用同一登录会话读取平台的独立课程列表页。"""
    try:
        response = session.context.request.get(COURSES_URL, timeout=10000)
        if not response.ok or urllib.parse.urlsplit(response.url).hostname != "mooc1.chaoxing.com":
            return []
        cards = session.page.evaluate(JS_COURSE_CARDS, response.text()) or []
        return _normalize_course_cards(cards, response.url)
    except Exception as exc:  # noqa: BLE001
        log.debug(f"独立课程列表暂不可用: {type(exc).__name__}")
        return []


def _scroll_all(page):
    """把每个 frame 滚到底，触发懒加载 / 无限滚动。"""
    for frame in _all_docs(page):
        try:
            frame.evaluate(
                "() => { try { window.scrollTo(0, document.body.scrollHeight); } catch (e) {} }"
            )
        except Exception:  # noqa: BLE001
            continue


# 首页课程区被截断时的「更多 / 展开」入口（存在才点，点不到就跳过）
MORE_ENTRY_SELECTORS = (
    "text=更多课程",
    "text=查看更多",
    "text=查看全部",
    "text=全部课程",
    "#moreCourse",
    ".more-course",
    "a[href*='morecourse']",
)


def _try_expand_more(page):
    """尝试点开「更多课程」入口（首页按钮通常在 iframe 内）。成功返回 True。"""
    for doc in _all_docs(page):
        for sel in MORE_ENTRY_SELECTORS:
            try:
                el = doc.query_selector(sel)
                if el is None or not el.is_visible():
                    continue
                el.click()
                page.wait_for_timeout(1600)
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _wait_cards(page, wait_s):
    """等课程卡片渲染，并尽量取全。

    旧实现「拿到第一批就 return」在首页分批渲染 / 懒加载时会漏课
    （实测账号课程数超过首屏时只采到前 8 门）。现改为：
    滚动触发加载 → 数量连续两次不变才认定渲染完毕。
    """
    deadline = time.time() + wait_s
    best = []
    last_len = -1
    stable = 0
    expand_tries = 0
    while time.time() < deadline:
        cards = _collect_courses(page)
        if len(cards) > len(best):
            best = cards
        if best:
            _scroll_all(page)
            # 首屏常见上限恰好是 8 门；按钮可能延迟渲染 / 在 iframe 里，多试几次
            if expand_tries < 3 and len(best) <= 8:
                expand_tries += 1
                if _try_expand_more(page):
                    page.wait_for_timeout(1200)
                    stable = 0
                    continue
            if len(best) == last_len:
                stable += 1
                if stable >= 3:
                    return best
            else:
                stable = 0
        last_len = len(best)
        page.wait_for_timeout(1200)
    return best


def list_courses(session, cfg, log, wait_s=25):
    """打开学习空间，耐心等待前端渲染后读取「我的课程」。"""
    page = session.page
    log.info("打开学习空间，读取「我的课程」列表…")
    try:
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=int(cfg.login.nav_timeout_ms))
    except Exception as exc:  # noqa: BLE001
        log.warning(f"打开学习空间失败: {str(exc)[:80]}")
        direct = _courses_from_list_page(session, log)
        if direct:
            log.info(f"已从独立课程列表读取 {len(direct)} 门课")
            return dedup_courses(direct, log)
    cards = _wait_cards(page, wait_s)
    if not cards:
        # 点一下「课程」标签再等
        try:
            tab = page.query_selector('text=课程')
            if tab is not None and tab.is_visible():
                tab.click()
                page.wait_for_timeout(2500)
        except Exception:  # noqa: BLE001
            pass
        cards = _wait_cards(page, 15)
    cards = dedup_courses(cards or _courses_from_list_page(session, log), log)
    log.info(f"课程卡片采集完成：共 {len(cards)} 门（含新加课程）")
    return cards


def choose_courses(session, cfg, log, cli_select=""):
    """挑出要处理的课程。

    优先级：course.url > cli_select（--select）> course.selected_courses > course.name_contains
    关键词支持逗号分隔，可用课程名片段或 courseId；"*" / all / 全部 = 全部课程。
    """
    if cfg.course.url:
        return [CourseInfo(name=(cfg.course.name_contains or "指定课程"), url=cfg.course.url)]
    cards = list_courses(session, cfg, log)
    if not cards:
        dump = f"{cfg.output_dir}/structure_course_list.txt"
        dump_structure(session.page, dump, log)
        raise RuntimeError(
            f"没读到「我的课程」列表（页面结构已导出到 {dump}）。"
            "也可以在 config 的 course.url 里直接填某门课程的学习页地址"
        )
    log.info(f"共发现 {len(cards)} 门课程，开始判定状态（平台标记 → 日期范围 → 手工覆盖）：")
    cards = dedup_courses(cards, log)
    annotate_courses(session, cfg, log, cards)
    for c in cards:
        st = c.get("status") or "unknown"
        log.info(f"    [{STATUS_LABELS.get(st, st)}] {c['name']}  — {c.get('status_reason', '')}")
    # 记录状态供报告使用
    cfg["_course_status"] = [(c["name"], c.get("status", "unknown"), c.get("status_reason", "")) for c in cards]

    # 0) 按截止日期/平台状态过滤
    cards, dropped = filter_by_status(cards, cfg, log)
    cfg["_course_dropped"] = [(c["name"], c.get("status", ""), c.get("status_reason", "")) for c in dropped]
    if not cards:
        raise RuntimeError(
            "所有课程都被状态判定过滤掉了。可用 course.deadline_policy: mark 查看全部课程状态，"
            "或用 course.deadline_overrides 手工指定"
        )

    # 1) 排除（配置关键词）
    exclude = split_tokens(cfg.course.exclude_courses)
    if exclude:
        before = len(cards)
        cards = [c for c in cards if not any(match_course(c, t) for t in exclude)]
        log.info(f"按排除条件过滤：{before} → {len(cards)} 门")
        if not cards:
            raise RuntimeError(f"排除条件 {exclude} 过滤掉了所有课程")

    # 2) 决定选择来源
    tokens = split_tokens(cli_select) or split_tokens(cfg.course.selected_courses)
    # 显式 --select all / "*" 与默认 name_contains="*" 必须走同一全选逻辑；
    # 否则 "all" 会被误当成课程名关键词，最终提示没有课程匹配。
    all_mode = len(tokens) == 1 and is_all_spec(tokens[0])
    if all_mode:
        tokens = []
    elif not tokens:
        kw = str(cfg.course.name_contains or "").strip()
        all_mode = is_all_spec(kw)
        tokens = [] if all_mode else split_tokens(kw)

    # 3) 交互勾选 / 全选 / 关键词匹配
    if cfg.course.pick_interactively:
        log.info("已启用交互勾选课程")
        chosen = pick_courses_interactively(cards, log)
    elif all_mode:
        log.info("配置为「全部课程」，将逐门处理")
        chosen = cards
    else:
        chosen = match_courses_in_order(cards, tokens)
        if not chosen:
            names = "、".join(c["name"] for c in cards[:20])
            raise RuntimeError(
                f"没有课程匹配 {tokens}。当前账号的课程有：{names}"
                "（用 '*' 或 --select all 处理全部课程）"
            )
        log.info("已按条件选中（按指定顺序）：" + "、".join(c["name"] for c in chosen))
    result = []
    for c in chosen[:MAX_COURSES]:
        result.append(CourseInfo(
            course_id=c.get("course_id", ""),
            clazzid=c.get("clazzid", ""),
            cpi=c.get("cpi", ""),
            enc=c.get("enc", ""),
            name=c["name"],
            url=c["url"],
        ))
    return result


def enter_course(session, course, cfg, log):
    """进入指定课程：优先用直链跳转，然后等待章节树出现（可能在 iframe 里）。"""
    page = session.page
    log.info(f"进入课程: {course.name}")
    nav_timeout = int(cfg.login.nav_timeout_ms)
    if course.url:
        try:
            page.goto(course.url, wait_until="domcontentloaded", timeout=nav_timeout)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"打开课程页失败: {str(exc)[:80]}")
        page.wait_for_timeout(3500)

    # 等待章节树出现；若课程首页没有，尝试点「章节」标签
    if find_chapters_frame(page) is None:
        for sel in ['text=章节', 'a:has-text("章节")', '[class*="chapter"] a']:
            try:
                clicked = False
                for frame in all_frames(page):
                    el = frame.query_selector(sel)
                    if el is not None and el.is_visible():
                        target, _ = session.click_capture(page, el, wait_s=10)
                        page = target
                        page.wait_for_timeout(3000)
                        clicked = True
                        break
                if clicked:
                    break
            except Exception:  # noqa: BLE001
                continue

    # 补齐课程参数（直链里通常已带，缺则从各 frame 的 URL/内容里找）
    if not (course.course_id and course.clazzid):
        cand = [course.url] + [f.url for f in all_frames(page)]
        for text in cand:
            ids = parse_ids(text or "")
            if ids.get("course_id"):
                course.course_id = ids.get("course_id", "")
                course.clazzid = ids.get("clazzid", course.clazzid)
                course.cpi = ids.get("cpi", course.cpi)
                course.enc = ids.get("enc", course.enc)
                break
    if not course.cpi:
        try:
            m = re.search(r"cpi=(\d+)", " ".join(f.url for f in all_frames(page)))
            if m:
                course.cpi = m.group(1)
        except Exception:  # noqa: BLE001
            pass
    course.userid = _cookie_userid(session)
    log.info(f"课程参数: courseId={course.course_id} clazzid={course.clazzid} cpi={course.cpi}")
    log.info(f"章节树位置: {'已找到' if find_chapters_frame(page) is not None else '未找到'}")
    return course


def find_chapters_frame(page, use_cache=True):
    """返回含有章节树的 frame；带缓存（先验旧引用，失效再全量扫描）。"""
    frames = all_frames(page)
    if use_cache:
        cached = _FRAME_CACHE.get("frame")
        if cached is not None and cached in frames:
            try:
                if cached.query_selector('div.chapter_item[id^="cur"], a[href*="chapterId"], .posCatalog_select') is not None:
                    return cached
            except Exception:  # noqa: BLE001
                pass
            _FRAME_CACHE["frame"] = None
    for frame in frames:
        try:
            el = frame.query_selector(
                'div.chapter_item[id^="cur"], a[href*="chapterId"], a[href*="knowledgeId"], .posCatalog_select'
            )
        except Exception:  # noqa: BLE001
            continue
        if el is not None:
            _FRAME_CACHE["frame"] = frame
            return frame
    return None


def find_content_frame(page):
    """返回任务点容器 frame（knowledge/cards）。"""
    for frame in all_frames(page):
        try:
            if "knowledge/cards" in (frame.url or ""):
                return frame
        except Exception:  # noqa: BLE001
            continue
    return None


def chapter_id_from_url(url):
    try:
        params = urllib.parse.parse_qsl(urllib.parse.urlsplit(url or "").query)
    except ValueError:
        return ""
    for key, value in params:
        if key.lower() in ("chapterid", "knowledgeid") and value.isdigit() and value != "0":
            return value
    return ""


def chapter_content(page, chapter_id):
    """返回目标内容帧及是否仍观察到别的章节。"""
    expected = str(chapter_id)
    legacy = None
    different = False
    for frame in all_frames(page):
        url = getattr(frame, "url", "") or ""
        if "knowledge/cards" not in url:
            continue
        current = chapter_id_from_url(url)
        if current == expected:
            return frame, False
        if current:
            different = True
        elif legacy is None:
            legacy = frame
    current = chapter_id_from_url(getattr(page, "url", ""))
    if different or (current and current != expected):
        return None, True
    return legacy, False


def chapter_element(page, cid):
    """定位指定章节的可点击元素（旧版 id / 新版侧边栏都支持）。

    ★ 2026-11-25 修复「卡在章节页不动」：旧版对每个 frame 都执行
      frame.evaluate(JS_MARK_CHAPTER, ...)。知识点页的 iframe 很多（视频、
      测验、文档…），若其中某个 frame 的 JS 主线程正被视频解码/网络请求占满，
      Playwright 的 evaluate 没有内建超时 → 整个进程永久挂起，日志停在
      「开始处理：X.X」再也不动（实测 10.2 卡死 4 分钟以上）。
      现在：JS 标记只在「确实含章节树元素」的 frame 上运行；query_selector
      遍历所有 frame 保留不变（它受 default_timeout 约束，不会无限挂）。
    """
    frames = all_frames(page)
    cached = _FRAME_CACHE.get("frame")
    if cached is not None and cached in frames:
        frames = [cached] + [f for f in frames if f is not cached]
    for frame in frames:
        try:
            el = frame.query_selector(f"div.chapter_item#cur{cid}")
            if el is not None:
                return frame, el
            el = frame.query_selector(f'a[href*="chapterId={cid}"], a[href*="knowledgeId={cid}"]')
            if el is not None and chapter_id_from_url(el.get_attribute("href")) == str(cid):
                return frame, el
            # 新版 posCatalog 侧边栏不一定有稳定 id；先由 JS 标记目标节点再取回。
            # ★ 只在含章节树元素的 frame 上跑 JS，避免视频/测验 iframe 卡死 evaluate。
            if frame.query_selector(
                'div.chapter_item[id^="cur"], a[href*="chapterId"], '
                'a[href*="knowledgeId"], .posCatalog_select'
            ) is None:
                continue
            if frame.evaluate(JS_MARK_CHAPTER, str(cid)):
                el = frame.query_selector('[data-cx-target="1"]')
                if el is not None:
                    return frame, el
        except Exception:  # noqa: BLE001
            continue
    return None, None


def unfinished_task_cards(cards_frame):
    """列出章节内容帧里未完成的真实任务卡：[(card, kind, iframe), ...]。

    橙色小圆里的数字就是这类卡片的数量，不一定是“一个视频”。
    8.x 课程常见：同一知识点内 3 个 videoContainer，每个都是独立任务点。
    """
    out = []
    try:
        cards = cards_frame.query_selector_all(".ans-attach-ct")
    except Exception:  # noqa: BLE001
        return out
    for card in cards:
        try:
            cls = (card.get_attribute("class") or "").lower()
            if "ans-job-finished" in cls:
                continue
            if card.query_selector(".ans-job-icon") is None:
                continue
            iframe = card.query_selector("iframe")
            src = (iframe.get_attribute("src") or "").lower() if iframe else ""
            if "modules/video" in src or "ans-insertvideo" in src:
                kind = "video"
            elif "modules/audio" in src:
                kind = "audio"
            elif ("modules/pdf" in src or "modules/document" in src
                  or "pdfjs" in src or "office" in src):
                kind = "document"
            elif "modules/work" in src:
                kind = "quiz"
            else:
                kind = "unknown"
            if kind in ("video", "audio", "document"):
                out.append((card, kind, iframe))
        except Exception:  # noqa: BLE001
            continue
    return out


def call_with_timeout(fn, timeout_s=8.0, default=None):
    """在后台线程里跑任意无超时的 Playwright 调用，主线程最多等 timeout_s。"""
    box = {"done": False, "value": default}

    def _run():
        try:
            box["value"] = fn()
        except Exception:  # noqa: BLE001
            box["value"] = default
        finally:
            box["done"] = True

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout_s)
    return box["value"] if box["done"] else default


def eval_with_timeout(frame, script, arg=None, timeout_s=8.0, default=None):
    """在后台线程里跑 frame.evaluate，主线程最多等 timeout_s。

    ★ 2026-11-25 修复「重复打开同一章节后永久卡死」：Playwright 的
      evaluate() 没有内建超时，也不受 page.set_default_timeout 约束。
      实测第二次打开 10.2 时，cards_frame.evaluate(读 mArg) 永久挂起，
      日志停在「内容帧已就绪」再无输出。这里用线程 + join 限时：
      超时就返回 default 让调用方走 HTML 解析兜底，主流程不被拖死。
      卡住的后台线程会被标记为 daemon，不阻止进程退出。
    """
    box = {"done": False, "value": default}

    def _run():
        try:
            box["value"] = frame.evaluate(script, arg) if arg is not None \
                else frame.evaluate(script)
        except Exception:  # noqa: BLE001
            box["value"] = default
        finally:
            box["done"] = True

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout_s)
    if not box["done"]:
        return default
    return box["value"]


def parse_marg_attachments(text):
    """从 knowledge/cards 原始 HTML 解析 mArg.attachments（只读备用）。"""
    try:
        text = str(text or "")
        starts = [m.start(1) for m in re.finditer(r"mArg\s*=\s*(\{)", text)]
        if not starts:
            return []
        obj, _ = json.JSONDecoder().raw_decode(text[starts[-1]:])
        return obj.get("attachments") or []
    except Exception:  # noqa: BLE001
        return []


def card_jobs(cards_frame):
    """读取“大任务点里的小任务点”权威清单：mArg.attachments。

    返回 [{jobid, kind, passed, duration, name, card, iframe}, ...]。
    isPassed / job 来自平台；DOM 的 ans-job-finished 只作兜底展示。
    """
    attachments = []
    # ★ 带超时：这里曾永久挂起（第二次打开同一章节），超时后走 HTML 兜底。
    attachments = eval_with_timeout(
        cards_frame,
        "() => (window.mArg && window.mArg.attachments) || []",
        timeout_s=8.0, default=[],
    ) or []
    if not attachments:
        # content() 同样可能挂起，也加超时兜底。
        # ★ 取属性这一步本身也要防炸：曾经直接写 cards_frame.content，
        #   调用方传入的不是真 frame（降级/桩对象）时会抛 AttributeError，
        #   而这里在卡死路径上，一旦抛就把整轮学习打断（CI 曾因此挂 3 个
        #   Python 版本）。evaluate 分支之所以没暴露，是因为属性访问发生在
        #   eval_with_timeout 的线程里、被 except 吞掉了。
        html_src = ""
        try:
            content_fn = getattr(cards_frame, "content", None)
            if callable(content_fn):
                html_src = call_with_timeout(content_fn, timeout_s=8.0, default="") or ""
        except Exception:  # noqa: BLE001
            html_src = ""
        attachments = parse_marg_attachments(html_src)

    by_job = {}
    try:
        cards = cards_frame.query_selector_all(".ans-attach-ct")
    except Exception:  # noqa: BLE001
        cards = []
    for card in cards:
        try:
            iframe = card.query_selector("iframe")
            raw = html.unescape(iframe.get_attribute("data") or "") if iframe else ""
            obj = json.loads(raw) if raw else {}
            jobid = str(obj.get("jobid") or obj.get("_jobid") or "")
            if jobid:
                by_job[jobid] = (card, iframe)
        except Exception:  # noqa: BLE001
            continue

    out = []
    for att in attachments:
        try:
            prop = att.get("property") or {}
            kind = str(att.get("type") or prop.get("module") or "").lower()
            if kind in ("insertvideo", "video"):
                kind = "video"
            elif kind in ("insertaudio", "audio"):
                kind = "audio"
            elif kind in ("insertdoc", "document", "pdf"):
                kind = "document"
            else:
                continue
            jobid = str(att.get("jobid") or att.get("_jobid") or prop.get("jobid") or "")
            if not jobid:
                continue
            if kind == "document" and not att.get("job"):
                continue
            card, iframe = by_job.get(jobid, (None, None))
            # ★ 2026-11-25 修复「视频任务点已显示完成却还要重看」：
            #   旧版 passed 只看平台接口的 isPassed，而 isPassed 常常滞后——
            #   DOM 的 .ans-attach-ct 已经带上 ans-job-finished（页面显示已完成），
            #   接口却还是 false，于是被判未完成 → 重播整段视频 → 播完仍未通过
            #   → 进重试队列再次打开（日志里同一章节被处理两次就是这个原因）。
            #   这里把 DOM 完成标记也纳入判定；unfinished_task_cards 早就这么做了，
            #   只有 jobid 这条路径漏了。
            dom_done = False
            try:
                if card is not None:
                    cls = (card.get_attribute("class") or "").lower()
                    dom_done = "ans-job-finished" in cls
            except Exception:  # noqa: BLE001
                dom_done = False
            passed = (bool(att.get("isPassed")) or dom_done
                      or (kind in ("video", "audio") and not att.get("job")))
            try:
                duration = int(att.get("attDuration") or 0)
            except (TypeError, ValueError):
                duration = 0
            if not duration:
                try:
                    duration = max(0, int(prop.get("v_end") or 0) - int(prop.get("v_begin") or 0))
                except (TypeError, ValueError):
                    duration = 0
            out.append({
                "jobid": jobid,
                "kind": kind,
                "passed": passed,
                "duration": duration,
                "name": str(prop.get("name") or att.get("name") or ""),
                "card": card,
                "iframe": iframe,
            })
        except Exception:  # noqa: BLE001
            continue
    return out


def card_type(cards_frame):
    """判断当前任务点卡片类型：video / document / quiz / unknown。"""
    subs = []
    try:
        subs = cards_frame.evaluate(
            "() => Array.from(document.querySelectorAll('iframe')).map(x => x.getAttribute('src') || '')"
        ) or []
    except Exception:  # noqa: BLE001
        pass
    html = ""
    try:
        html = cards_frame.evaluate("() => (document.body ? document.body.innerHTML : '')") or ""
    except Exception:  # noqa: BLE001
        pass
    blob = " ".join(subs) + " " + html[:5000]
    low = blob.lower()
    if ("modules/video" in low or "ans-insertvideo" in low
            or "modules/live" in low or "insertlive" in low):
        # 直播回放（ananas/modules/live）与视频同源，播放器也是 video.js；
        # 不归入这里会被当成「文档」，滚动几下永远不会完成
        return "video"
    if "modules/document" in low or "insertdoc" in low or "pdfjs" in low or "office" in low:
        return "document"
    if "/work/" in low or "insertwork" in low or "测验" in blob or "答题" in blob:
        return "quiz"
    # 音频任务点：iframe 为 ananas/modules/audio（video.js 播 m4a）
    if "modules/audio" in blob or "insertaudio" in blob or "ans-attach-online ans-insertaudio" in blob:
        return "audio"
    # 新版界面(mooc2-ans)：mooc-ans/knowledge/cards 是知识点正文页（知识目标/能力目标这类内容）
    # → 按"文档/阅读"处理（滚动+停留够时长即可算完成）
    try:
        furl = (cards_frame.url or "").lower()
    except Exception:  # noqa: BLE001
        furl = ""
    if "knowledge/cards" in furl:
        return "document"
    return "unknown"


def chapter_state(page, cid):
    """单次 JS 读取某个知识点在章节树上的最新完成状态（0=已完成 / >0=未完成数 / None）。"""
    frame = find_chapters_frame(page)
    if frame is None:
        return None
    try:
        return frame.evaluate(JS_ONE_CHAPTER, str(cid))
    except Exception:  # noqa: BLE001
        return None


def tree_progress(frame):
    """读取章节树头部「已完成任务点: x/y」。"""
    try:
        text = frame.evaluate("() => (document.body ? document.body.innerText : '')") or ""
        m = re.search(r"已完成任务点[:：]\s*(\d+)\s*/\s*(\d+)", text)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:  # noqa: BLE001
        pass
    return None


def goto_toc(session, course, log):
    """尽量回到/打开章节目录页。"""
    page = session.page
    if not (course.course_id and course.clazzid and course.cpi):
        return page
    url = (f"https://mooc1.chaoxing.com/mycourse/studentcourse?courseid={course.course_id}"
           f"&clazzid={course.clazzid}&cpi={course.cpi}&ut=s")
    try:
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"打开章节目录页失败: {str(exc)[:80]}")
    return page


# ---------------- 章节树 ----------------
JS_CHAPTERS = r"""
() => {
  const stateOf = (task) => {
    if (!task) return null;
    const cls = (task.className || '').toString().toLowerCase();
    const txt = (task.innerText || '').trim();
    const badge = task.querySelector('.catalog_points_yi, .orangeNew, .jobUnfinishCount');
    let n = null;
    if (badge) {
      const raw = (badge.tagName === 'INPUT' ? badge.value : badge.innerText || '').trim();
      if (/^\d+$/.test(raw)) n = parseInt(raw, 10);
    }
    const isGreenColor = (el) => {
      if (!el) return false;
      const cs = getComputedStyle(el);
      const vals = [cs.color, cs.backgroundColor, cs.borderTopColor, cs.borderColor];
      for (const raw of vals) {
        const m = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(raw || '');
        if (!m) continue;
        const r = +m[1], g = +m[2], b = +m[3];
        if (g > 90 && g > r * 1.15 && g > b * 1.15) return true;
      }
      return false;
    };
    // 完成态一：绿色勾（icon_yiwanc / icon_Completed / 已完成）
    const greenCheck = task.matches('.icon_yiwanc, .icon_Completed')
      || /icon_yiwanc|icon_completed|icon_check|checkmark|gou/.test(cls)
      || txt.includes('已完成');
    // 完成态二：橙色小圆变绿（类名或计算样式呈绿色）
    const greenCircle = /green|yiwanc|wancheng|(?<!in)complete|finish|done/.test(cls)
      || isGreenColor(task) || isGreenColor(badge);
    if (greenCheck || greenCircle) {
      return {state: 'green', hint: 0, marker: greenCheck ? 'check' : 'circle'};
    }
    // 灰色未开放小圆：文案或锁定类名命中即标记 locked，调度层直接跳过往下走
    // 只扫最近的书节点，别扫到整组容器，否则兄弟章节的「未开放」会连坐误跳过
    const item = task.closest('.chapter_item, .posCatalog_select, li') || task.parentElement;
    const scanTxt = [txt,
      task.getAttribute('title') || '',
      task.getAttribute('data-tips') || '',
      (item ? (item.innerText || '') : ''),
      (item ? (item.getAttribute('title') || '') : '')].join(' ');
    const lockedWord = /未开放|不能查看|暂不能学/.test(scanTxt);
    const parentCls = (item ? (item.className || '') : '').toString().toLowerCase();
    const lockCls = /icon_lock|[-_\s]lock(ed)?\b|unopen|notopen|not_open|weikaifang|未开放/.test(cls + ' ' + parentCls);
    if (lockedWord || lockCls) return {state: 'locked', hint: -2, marker: 'gray'};
    if (/catalog_jindu/.test(cls) || badge || /orangeNew|catalog_points_yi/.test(task.outerHTML || '')) {
      if (n !== null) return {state: 'orange', hint: n, marker: 'number'};
    }
    return null;
  };
  const out = [];
  // 旧版章节树：div#curXXX + catalog_state/catalog_jindu
  document.querySelectorAll('div.chapter_item[id^="cur"]').forEach((el) => {
    const m = /cur(\d+)/.exec(el.id || '');
    let cid = m ? m[1] : '';
    if (!cid) {
      const oc = el.getAttribute('onclick') || '';
      const mm = /toOld\(\s*'?\d+'?\s*,\s*'?(\d+)'?/.exec(oc);
      if (mm) cid = mm[1];
    }
    if (!cid) return;
    const nameEl = el.querySelector('.catalog_name');
    const state = stateOf(el.querySelector('.catalog_state, .catalog_jindu'));
    if (state && state.state === 'orange' && state.hint === 0) state.hint = -1;
    const raw = (nameEl ? nameEl.innerText : el.innerText) || '';
    out.push({
      id: cid,
      title: raw.replace(/\s+/g, ' ').trim().slice(0, 60),
      hint: state ? state.hint : null,
      state: state ? state.state : null,
      marker: state ? (state.marker || null) : null
    });
  });
  if (out.length) return out;
  // 新版侧边栏：posCatalog_select + icon_Completed / orangeNew / catalog_points_yi
  document.querySelectorAll('.posCatalog_select:not(.firstLayer)').forEach((el) => {
    const attr = el.getAttribute('data-knowledgeid') || el.getAttribute('data-id')
      || el.getAttribute('onclick') || el.id || '';
    const m = /(\d{7,})/.exec(attr || '');
    const cid = m ? m[1] : '';
    if (!cid) return;
    const nameEl = el.querySelector('.posCatalog_name');
    const task = el.querySelector('.catalog_task, .catalog_state, .catalog_jindu') || el;
    const state = stateOf(task);
    if (state && state.state === 'orange' && state.hint === 0) state.hint = -1;
    const raw = (nameEl ? nameEl.innerText : el.innerText) || '';
    out.push({
      id: cid,
      title: raw.replace(/\s+/g, ' ').trim().slice(0, 60),
      hint: state ? state.hint : null,
      state: state ? state.state : null,
      marker: state ? (state.marker || null) : null
    });
  });
  return out;
}
"""

# 章节树缓存：同一页面/帧内复用解析结果，避免每个章节重复解析整棵树
_TREE_CACHE = {"key": None, "frame": None, "chapters": []}
_FRAME_CACHE = {"frame": None}


JS_ONE_CHAPTER = r"""
(cid) => {
  const stateOf = (task) => {
    if (!task) return null;
    const cls = (task.className || '').toString().toLowerCase();
    const txt = (task.innerText || '').trim();
    const badge = task.querySelector('.catalog_points_yi, .orangeNew, .jobUnfinishCount');
    let n = null;
    if (badge) {
      const raw = (badge.tagName === 'INPUT' ? badge.value : badge.innerText || '').trim();
      if (/^\d+$/.test(raw)) n = parseInt(raw, 10);
    }
    const isGreenColor = (el) => {
      if (!el) return false;
      const cs = getComputedStyle(el);
      const vals = [cs.color, cs.backgroundColor, cs.borderTopColor, cs.borderColor];
      for (const raw of vals) {
        const m = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(raw || '');
        if (!m) continue;
        const r = +m[1], g = +m[2], b = +m[3];
        if (g > 90 && g > r * 1.15 && g > b * 1.15) return true;
      }
      return false;
    };
    // 完成态一：绿色勾（icon_yiwanc / icon_Completed / 已完成）
    const greenCheck = task.matches('.icon_yiwanc, .icon_Completed')
      || /icon_yiwanc|icon_completed|icon_check|checkmark|gou/.test(cls)
      || txt.includes('已完成');
    // 完成态二：橙色小圆变绿（类名或计算样式呈绿色）
    const greenCircle = /green|yiwanc|wancheng|(?<!in)complete|finish|done/.test(cls)
      || isGreenColor(task) || isGreenColor(badge);
    if (greenCheck || greenCircle) {
      return {state: 'green', hint: 0, marker: greenCheck ? 'check' : 'circle'};
    }
    // 灰色未开放小圆：文案或锁定类名命中即标记 locked，调度层直接跳过往下走
    // 只扫最近的书节点，别扫到整组容器，否则兄弟章节的「未开放」会连坐误跳过
    const item = task.closest('.chapter_item, .posCatalog_select, li') || task.parentElement;
    const scanTxt = [txt,
      task.getAttribute('title') || '',
      task.getAttribute('data-tips') || '',
      (item ? (item.innerText || '') : ''),
      (item ? (item.getAttribute('title') || '') : '')].join(' ');
    const lockedWord = /未开放|不能查看|暂不能学/.test(scanTxt);
    const parentCls = (item ? (item.className || '') : '').toString().toLowerCase();
    const lockCls = /icon_lock|[-_\s]lock(ed)?\b|unopen|notopen|not_open|weikaifang|未开放/.test(cls + ' ' + parentCls);
    if (lockedWord || lockCls) return {state: 'locked', hint: -2, marker: 'gray'};
    if (/catalog_jindu/.test(cls) || badge || /orangeNew|catalog_points_yi/.test(task.outerHTML || '')) {
      if (n !== null) return {state: 'orange', hint: n, marker: 'number'};
    }
    return null;
  };
  let el = document.querySelector('#cur' + cid);
  if (!el) {
    el = document.querySelector(
      '.posCatalog_select[data-knowledgeid="' + cid + '"],'
      + '.posCatalog_select[data-id="' + cid + '"],'
      + '.posCatalog_select#' + cid
    );
  }
  if (!el) {
    el = Array.from(document.querySelectorAll('.posCatalog_select')).find((x) => {
      const blob = (x.getAttribute('onclick') || '') + (x.id || '')
        + (x.getAttribute('data-knowledgeid') || '') + (x.getAttribute('data-id') || '');
      return blob.includes(String(cid));
    });
  }
  if (!el) return null;
  const state = stateOf(el.querySelector('.catalog_state, .catalog_jindu, .catalog_task') || el);
  if (!state) return null;
  if (state.state === 'orange' && state.hint === 0) return -1;
  return state.hint;
}
"""


JS_MARK_CHAPTER = r"""
(cid) => {
  let el = document.querySelector('#cur' + cid);
  if (!el) {
    el = document.querySelector(
      '.posCatalog_select[data-knowledgeid="' + cid + '"],'
      + '.posCatalog_select[data-id="' + cid + '"],'
      + '.posCatalog_select#' + cid
    );
  }
  if (!el) {
    el = Array.from(document.querySelectorAll('.posCatalog_select')).find((x) => {
      const blob = (x.getAttribute('onclick') || '') + (x.id || '')
        + (x.getAttribute('data-knowledgeid') || '') + (x.getAttribute('data-id') || '');
      return blob.includes(String(cid));
    });
  }
  if (!el) return false;
  el.setAttribute('data-cx-target', '1');
  return true;
}
"""


def reset_caches():
    """清空章节树/帧缓存（重新登录或页面大变后调用）。"""
    _TREE_CACHE.update(key=None, frame=None, chapters=[])
    _FRAME_CACHE.update(frame=None)


def update_chapter_hint(cid, hint):
    """把复核到的最新状态写回缓存，避免下次再整树重解析。"""
    for ch in _TREE_CACHE.get("chapters", []):
        if ch.id == str(cid):
            ch.hint = hint
            return True
    return False


def _js_chapters(frame):
    """单次 JS 调用解析整棵章节树（替代逐元素 CDP 往返，约 10~20 倍提速）。"""
    try:
        raw = frame.evaluate(JS_CHAPTERS) or []
    except Exception:  # noqa: BLE001
        return []
    chapters = []
    for item in raw:
        try:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            ch = Chapter(cid, item.get("title") or f"知识点{cid}", None, item.get("hint"))
            ch.marker = item.get("marker")
            chapters.append(ch)
        except Exception:  # noqa: BLE001
            continue
    return chapters


def _hint_from_item(el):
    """从章节点读取小圆状态：0=绿色；>0=橙色待完成；-1=橙色 0；-2=灰色未开放；None=未知。"""
    try:
        task = el.query_selector(".catalog_state, .catalog_jindu, .catalog_task")
        if task is None:
            return None
        cls = (task.get_attribute("class") or "").lower()
        inner = (task.inner_text() or "").strip()
        if is_green_marker(cls, inner):
            return 0
        # 灰色未开放小圆：优先看小圆自身/父节点的提示文案与锁定类名
        scan = " ".join([inner, str(task.get_attribute("title") or ""),
                         str(task.get_attribute("data-tips") or "")])
        try:
            parent = task.evaluate(
                "e => { const it = e.closest('.chapter_item, .posCatalog_select, li')"
                " || e.parentElement; return it ? ((it.innerText || '') + ' '"
                " + (it.className || '')) : ''; }"
            )
            scan += " " + str(parent or "")
        except Exception:  # noqa: BLE001
            pass
        blob = (cls + " " + scan).lower()
        if any(w in scan for w in LOCKED_WORDS) or re.search(
                r"icon_lock|[-_\s]lock(ed)?\b|unopen|notopen|not_open|weikaifang", blob, re.I):
            return LOCKED_HINT
        # 绿色小圆未必带类名，补一次计算样式判断。
        try:
            if task.evaluate("""e => {
              const els = [e, e.querySelector('.catalog_points_yi, .orangeNew, .jobUnfinishCount')].filter(Boolean);
              for (const el of els) {
                const cs = getComputedStyle(el);
                for (const raw of [cs.color, cs.backgroundColor, cs.borderTopColor, cs.borderColor]) {
                  const m = /rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/.exec(raw || '');
                  if (!m) continue;
                  const r = +m[1], g = +m[2], b = +m[3];
                  if (g > 90 && g > r * 1.15 && g > b * 1.15) return true;
                }
              }
              return false;
            }"""):
                return 0
        except Exception:  # noqa: BLE001
            pass
        badge = task.query_selector(".catalog_points_yi, .orangeNew, .jobUnfinishCount")
        raw = ""
        if badge is not None:
            tag = (badge.evaluate("e => e.tagName") or "").lower()
            raw = str(badge.get_attribute("value") or "") if tag == "input" else (badge.inner_text() or "")
        elif task.evaluate("e => e.matches('.catalog_jindu')"):
            raw = inner
        raw = (raw or "").strip()
        if raw.isdigit():
            return -1 if int(raw) == 0 else int(raw)
    except Exception:  # noqa: BLE001
        pass
    return None


def _chapters_in(frame):
    """解析章节树：优先单次 JS 解析（快），失败再退回逐元素方式。"""
    chapters = _js_chapters(frame)
    if chapters:
        return chapters
    return _chapters_in_slow(frame)


def _chapters_in_slow(frame):
    """逐元素解析（旧页面结构兜底，慢但兼容）。"""
    chapters = []
    seen = set()
    # 1) 新版：div.chapter_item#curXXX
    try:
        elements = frame.query_selector_all('div.chapter_item[id^="cur"]')
    except Exception:  # noqa: BLE001
        elements = []
    for el in elements:
        try:
            el_id = el.get_attribute("id") or ""
            m = re.match(r"cur(\d+)", el_id)
            cid = m.group(1) if m else ""
            if not cid:
                onclick = el.get_attribute("onclick") or ""
                mm = re.search(r"toOld\(\s*'?\d+'?\s*,\s*'?(\d+)'?", onclick)
                if mm:
                    cid = mm.group(1)
            if not cid or cid in seen:
                continue
            seen.add(cid)
            name_el = el.query_selector(".catalog_name")
            if name_el is not None:
                title = (name_el.inner_text() or "").strip().replace("\n", " ")
            else:
                title = (el.inner_text() or "").strip().replace("\n", " ")[:60]
            if not title:
                title = f"知识点{cid}"
            chapters.append(Chapter(cid, title[:60], el, _hint_from_item(el)))
        except Exception:  # noqa: BLE001
            continue
    if chapters:
        return chapters
    # 2) 兜底：老版 href 形式
    for sel in ['a[href*="chapterId"]', 'a[href*="knowledgeId"]']:
        try:
            elements = frame.query_selector_all(sel)
        except Exception:  # noqa: BLE001
            continue
        for el in elements:
            try:
                href = el.get_attribute("href") or ""
                m = re.search(r"(?:chapterId|knowledgeId)=(\d+)", href)
                if not m:
                    continue
                cid = m.group(1)
                if cid in seen:
                    continue
                seen.add(cid)
                title = (el.inner_text() or "").strip().replace("\n", " ")[:60] or f"章节{cid}"
                chapters.append(Chapter(cid, title, el, _hint_from_item(el)))
            except Exception:  # noqa: BLE001
                continue
    return chapters


def discover_chapters(page, log, force=False):
    """解析章节树（单次 JS + 按页面缓存）。

    force=True 用于需要最新状态的场景（如完成后的复核）。
    """
    frame = find_chapters_frame(page, use_cache=not force)
    if frame is None:
        return []
    key = ((page.url or ""), (frame.url or ""))
    if not force and _TREE_CACHE.get("key") == key and _TREE_CACHE.get("chapters"):
        log.debug("章节树命中缓存，跳过重复解析")
        return _TREE_CACHE["chapters"]

    best = _chapters_in(frame)
    if not best:
        for other in all_frames(page):
            found = _chapters_in(other)
            if len(found) > len(best):
                best = found
    log.info(f"解析到 {len(best)} 个章节")
    for c in best[:8]:
        log.debug(f"  章节 {c.id}: {c.title}")
    _TREE_CACHE.update(key=key, frame=frame, chapters=best)
    return best


# ---------------- 任务点 ----------------
def guess_type(text, classes=""):
    blob = f"{text} {classes}"
    for ptype, keywords in TYPE_HINTS:
        if any(k in blob for k in keywords):
            return ptype
    return "unknown"


def _task_points_in(frame):
    points = []
    seen = set()
    for sel in ['a[href*="jobid"]', '[class*="job"]', '[class*="task"]', '[class*="card"]', '[class*="item"]']:
        try:
            elements = frame.query_selector_all(sel)
        except Exception:  # noqa: BLE001
            continue
        for el in elements:
            try:
                if not el.is_visible():
                    continue
                text = (el.inner_text() or "").strip().replace("\n", " ")
                if not text or len(text) > 120:
                    continue
                cls = el.get_attribute("class") or ""
                ptype = guess_type(text, cls)
                if ptype == "unknown":
                    continue
                if text in seen:
                    continue
                # 过滤父容器：若已有条目文本完全包含当前文本，跳过当前
                if any(text in t for t in seen):
                    continue
                seen.add(text)
                points.append(TaskPoint(text, ptype, el))
            except Exception:  # noqa: BLE001
                continue
    return points


def discover_task_points(page, log):
    """在所有 frame 中找任务点卡片，取条目最多的那个。"""
    best = []
    for frame in all_frames(page):
        found = _task_points_in(frame)
        if len(found) > len(best):
            best = found
    log.info(f"当前章节解析到 {len(best)} 个任务点")
    for p in best:
        log.debug(f"  任务点 [{p.type}] {p.title}")
    return best


# ---------------- 平台状态核验 ----------------
def _job_counts(value):
    if not isinstance(value, dict):
        return None
    counts = []
    for key in ("totalcount", "finishcount", "unfinishcount"):
        count = value.get(key)
        if isinstance(count, str) and re.fullmatch(r"[0-9]{1,10}", count.strip()):
            count = int(count)
        elif count is not None and (type(count) is not int or count < 0):
            return None
        counts.append(count)
    total, finish, unfinish = counts
    if unfinish and (total is None or total == 0) and finish in (None, 0):
        return {"total": unfinish, "finish": 0, "unfinish": unfinish}
    if counts.count(None) > 1:
        return None
    if total is None:
        total = finish + unfinish
    elif finish is None:
        finish = total - unfinish
    elif unfinish is None:
        unfinish = total - finish
    if finish < 0 or unfinish < 0 or total != finish + unfinish:
        return None
    return {"total": total, "finish": finish, "unfinish": unfinish}


def chapter_status(session, course, chapter_ids, log):
    """调用平台接口查询章节任务点完成情况（权威状态）。"""
    if not (course.course_id and course.clazzid and course.cpi) or not chapter_ids:
        return {}
    nodes = [str(chapter_id) for chapter_id in chapter_ids]
    requested = set(nodes)
    payload = {
        "view": "json",
        "nodes": ",".join(nodes),
        "clazzid": course.clazzid,
        "time": str(int(time.time() * 1000)),
        "userid": course.userid or "",
        "cpi": course.cpi,
        "courseid": course.course_id,
    }
    for userid in [payload["userid"], "", None]:
        payload["userid"] = userid or ""
        try:
            resp = session.context.request.post(
                "https://mooc1-api.chaoxing.com/job/myjobsnodesmap",
                form=payload,
                timeout=20000,
            )
            if not resp.ok:
                continue
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.debug(f"状态接口请求失败: {type(exc).__name__}")
            continue
        if not isinstance(data, dict) or not data:
            continue
        result = {}
        for key, value in data.items():
            if str(key) in requested and (counts := _job_counts(value)) is not None:
                result[str(key)] = counts
        if result:
            return result
    log.warning("未能通过接口获取章节状态（将改用页面上的完成标记判断）")
    return {}


# ---------------- 结构导出（排查用） ----------------
def dump_structure(page, path, log):
    js = """() => {
      const out = [];
      const nodes = document.querySelectorAll('a,button,div[class],li,span[class]');
      for (const el of nodes) {
        if (out.length >= 1000) break;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        let cls = '';
        try { cls = (el.className || '').toString().slice(0, 60); } catch (e) { cls = ''; }
        const txt = (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 60);
        if (!cls && !txt) continue;
        out.push(el.tagName.toLowerCase() + ' | ' + cls + ' | ' + txt);
      }
      return out;
    }"""
    try:
        lines = page.evaluate(js)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines), encoding="utf-8")
        log.info(f"页面结构已导出: {path} （用于排查选择器）")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"页面结构导出失败: {exc}")
