# -*- coding: utf-8 -*-
"""章节测验：题目解析 -> 题库/大模型/联网作答 -> 提交 -> 结果回读沉淀。"""
import difflib
import re

from . import reasoning
import time

from .llm_answer import LLMAnswer
from .popups import DIALOG_SELECTORS, RiskControlStop, unanswered_prompt
from .tiku import Tiku

# 题目容器选择器（按优先级）：注意不要放 .Zy_TItle（那是题目标题 div，
# 单独匹配会产出"没有选项的伪题目"并污染去重结果）
QUESTION_SELECTORS = [
    "div.TiMu",
    "div.newTiMu",
    "[class*='TiMu']",
    ".singleQuesId",
    ".duoTi",
    ".judgeTi",
    ".singleQuesDot",
    ".TiM",
    "fieldset",
    "[data-question-id]",
    ".quiz-question",
    '[class*="question"]',
]

SUBMIT_SELECTORS = [
    'button:has-text("提交")',
    'a:has-text("提交")',
    "#submitBtn",
    ".submitBtn",
    'input[value*="提交"]',
    'button:has-text("交卷")',
]

RETRY_SELECTORS = [
    'button:has-text("重新作答")',
    'a:has-text("重新作答")',
    'text=再做一次',
    'button:has-text("再做一次")',
]

SCORE_PATTERNS = [
    re.compile(r"得分\s*[:：]?\s*(\d+(?:\.\d+)?)"),
    re.compile(r"成绩\s*[:：]?\s*(\d+(?:\.\d+)?)"),
    re.compile(r"(\d+(?:\.\d+)?)\s*分"),
]

JUDGE_WORDS = {"对", "错", "正确", "错误", "是", "否", "√", "×", "t", "f", "true", "false"}


def _wait(obj, ms):
    """兼容 Page 与 Frame 的等待（Frame 可能没有 wait_for_timeout）。"""
    try:
        obj.wait_for_timeout(ms)
    except Exception:  # noqa: BLE001
        time.sleep(ms / 1000.0)


def _containers(obj):
    """把 Page 或 Frame 归一化成可遍历的容器列表。"""
    try:
        frames = obj.frames
        return list(frames) or [obj]
    except Exception:  # noqa: BLE001
        return [obj]


class Question:
    def __init__(self, stem, qtype, options, element):
        self.stem = stem
        self.type = qtype          # single / multi / judge / text
        self.options = options     # [{"text":..., "el":...}]
        self.element = element
        self.recovered = False

    def __repr__(self):
        return f"Question({self.type}, {self.stem[:24]}..., {len(self.options)} 选项)"


_PUNCT = "，。？！、；：“”‘’（）()[]【】.,?!/-—_·\\"


def _norm(text):
    """归一化：去空白/标点/不可见字符，便于题库匹配。"""
    if not text:
        return ""
    s = str(text).lower()
    s = re.sub(r"[\s\u2002\u200b\u3000\u00a0]+", "", s)
    s = re.sub(f"[{re.escape(_PUNCT)}]", "", s)
    return s


def _is_judge(options):
    if not options or len(options) > 2:
        return False
    words = {_norm(o["text"])[:2] for o in options}
    return all(w in JUDGE_WORDS for w in words if w) and len(words) >= 2


def _judge_shape(options):
    """选项本身确实是判断题形态：对/错语义，或平台 TR/FA 字母。"""
    return bool(_is_judge(options)) or any(
        str((o or {}).get("letter") or "").upper() in ("TR", "FA")
        for o in (options or []))


def _visible_text(el):
    try:
        return (el.inner_text() or "").strip().replace("\n", " ")
    except Exception:  # noqa: BLE001
        return ""


JS_PARSE_Q = r"""
(el) => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const titleEl = el.querySelector('.Zy_TItle, .newZy_TItle, [class*="TItle"], legend, .question-title, [data-question-title]');
  const stem = norm(titleEl ? titleEl.innerText : el.innerText);
  const lis = Array.from(el.querySelectorAll("li[qtype], ul.Zy_ulTop li, ul li"));
  const opts = [];
  lis.forEach((li, rowIndex) => {
    const numEl = li.querySelector('.num_option');
    const letter = norm(numEl ? (numEl.getAttribute('data') || numEl.innerText) : '').toUpperCase();
    const aEl = li.querySelector('a.after, .after, a');
    let text = norm(aEl ? aEl.innerText : '');
    if (!text) {
      text = norm(li.innerText);
      if (letter) text = text.replace(letter, '').trim();
    }
    if (text) opts.push({ letter: letter.slice(0, 2), text: text.slice(0, 200), rowIndex: rowIndex });
  });
  return { stem: stem, opts: opts };
}
"""


def _native_option_label(control):
    try:
        label = control.evaluate(r"""e => [...(e.labels || [])].map(l=>l.innerText || '')
            .join(' ').trim() || e.getAttribute('aria-label') || ''""")
        return label.strip()[:200] if isinstance(label, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _parse_question(el, log=None):
    """解析单题：题干 + 选项（含字母与正文）。

    学习通的选项是 li 行：`.num_option` 存字母、`a.after` 存正文。
    必须按行配对，否则只会拿到字母 A/B/C/D，选项正文会漏进题干、拖垮搜题准确率。
    结构化解析失败时退回 legacy 实现。
    """
    try:
        data = el.evaluate(JS_PARSE_Q) or {}
    except Exception:  # noqa: BLE001
        data = {}
    stem = data.get("stem") or ""
    opt_data = data.get("opts") or []
    rows = []
    try:
        rows = el.query_selector_all("li[qtype], ul.Zy_ulTop li, ul li")
    except Exception:  # noqa: BLE001
        rows = []

    options = []
    for i, o in enumerate(opt_data):
        if not o.get("text"):
            continue
        # 用 JS 给的 rowIndex 精确配对 DOM 行：opt_data 过滤过空文本行，
        # 而 rows 没有过滤，直接 rows[i] 会在有分隔行/空行时整体错位 → 点错选项。
        ridx = o.get("rowIndex")
        if isinstance(ridx, int) and 0 <= ridx < len(rows):
            opt_el = rows[ridx]
        else:
            opt_el = rows[i] if i < len(rows) else el
        options.append({"text": o["text"], "letter": (o.get("letter") or "").strip(),
                        "el": opt_el})

    if not stem and not options:
        return _parse_question_legacy(el, log)

    # 多选题的选项行（li.before-after-checkbox）常常没有字母元素，
    # 这里按 DOM 顺序补 A/B/C…，否则字母型答案无法匹配（会漏选/不选）
    if options and not any(o.get("letter") for o in options):
        for i, o in enumerate(options):
            o["letter"] = chr(65 + i)

    text = stem or _visible_text(el)
    try:
        radios = el.query_selector_all("input[type=radio]")
        checks = el.query_selector_all("input[type=checkbox]")
        texts = el.query_selector_all("textarea, input[type=text]")
    except Exception:  # noqa: BLE001
        radios = checks = texts = []
    recovered = False
    controls = checks or radios
    if controls and len(options) < len(controls):
        native_options = []
        for i, control in enumerate(controls):
            label = _native_option_label(control)
            if not label:
                break
            native_options.append({"text": label, "letter": chr(65 + i), "el": control})
        if len(native_options) == len(controls) and len(native_options) >= 2:
            options = native_options
            recovered = True

    if "判断" in text and len(options) <= 2 and _judge_shape(options):
        # ★ 题干含「判断」但选项不是对/错（如"判断浓度更高：5%/10%"）
        #   是二选项单选题，不能定性为 judge。
        qtype = "judge"
    elif "多选" in text or "多项" in text:
        qtype = "multi"
    elif "单选" in text or "单项" in text:
        qtype = "single"
    elif checks:
        qtype = "multi"
    elif radios:
        qtype = "single"
    elif texts and not options:
        qtype = "text"
    elif options:
        qtype = "single"
    else:
        qtype = "text"
    if _is_judge(options):
        qtype = "judge"

    stem_clean = re.sub(r"\s+", " ", text).strip()
    # 去掉题号与题型前缀（"1 "、"【单选题】"）：它们会污染搜题查询词，导致搜不到答案
    stem_clean = re.sub(r"^\s*\d+\s*[.、．]?\s*", "", stem_clean).strip()
    m_type = re.match(r"^\s*【([^】]{1,8})】\s*", stem_clean)
    if m_type:
        type_word = m_type.group(1)
        stem_clean = stem_clean[m_type.end():].strip()
        if "判断" in type_word:
            qtype = "judge"
        elif "多选" in type_word or "多项" in type_word:
            qtype = "multi"
        elif "单选" in type_word or "单项" in type_word:
            qtype = "single"
    if len(options) > 12 or len(stem_clean) > 900:
        return None
    if len(stem_clean) < 2 and not options:
        return None
    question = Question(stem_clean, qtype, options, el)
    question.recovered = recovered
    return question


def _parse_question_legacy(el, log=None):
    text = _visible_text(el)
    if not text:
        return None
    # 学习通的选项是「li 行」：内含字母（.num_option）与文本（a.after）。
    # 必须按行解析，否则只会拿到字母 A/B/C/D，真正文本会漏进题干、拖垮搜题质量。
    options = []
    seen = set()
    rows = []
    for rsel in ["li[qtype]", ".Zy_ulTop li", "li[class*='before-after']",
                 "[class*='num_option']"]:
        try:
            rows.extend(el.query_selector_all(rsel))
        except Exception:  # noqa: BLE001
            continue
    if not rows:
        try:
            rows = el.query_selector_all("li")
        except Exception:  # noqa: BLE001
            rows = []

    for row in rows:
        try:
            if not row.is_visible():
                continue
            # 若命中的是字母 span 本身，向上找它所在的 li 行
            if "num_option" in (row.get_attribute("class") or ""):
                parent = row.evaluate_handle("e => e.closest('li') || e").as_element()
                if parent is not None:
                    row = parent
            letter = ""
            letter_el = row.query_selector(".num_option")
            if letter_el is not None:
                letter = ((letter_el.get_attribute("data")
                           or _visible_text(letter_el)) or "").strip()[:2].upper()
            text_el = row.query_selector("a.after, .after, a")
            text = _visible_text(text_el) if text_el is not None else ""
            full = _visible_text(row)                       # 整行文本（含字母），用于剔除题干
            if not text:
                text = re.sub(rf"^{re.escape(letter)}\s*", "", full).strip() if letter else full
            if not text or len(text) > 200:
                continue
            key = (letter, text)
            if key in seen:
                continue
            seen.add(key)
            options.append({"text": text, "letter": letter, "full": full, "el": row})
        except Exception:  # noqa: BLE001
            continue
    try:
        radios = el.query_selector_all('input[type=radio]')
        checks = el.query_selector_all('input[type=checkbox]')
        texts = el.query_selector_all('textarea, input[type=text]')
    except Exception:  # noqa: BLE001
        radios = checks = texts = []

    if radios:
        qtype = "single"
    elif checks:
        qtype = "multi"
    elif texts and not options:
        qtype = "text"
    elif options:
        qtype = "single"
    else:
        qtype = "text"
    # 题干/选项类名优先判定题型（学习通的选项是自定义 div，没有 input 元素）
    opt_cls = " ".join((o["el"].get_attribute("class") or "") for o in options[:3]) if options else ""
    if "num_option_dx" in opt_cls or "多选" in text or "多项" in text:
        qtype = "multi"
    elif "判断" in text and len(options) <= 2 and _judge_shape(options):
        # ★ 同 _parse_question：必须选项本身也是对/错形态才判 judge
        qtype = "judge"
    elif "单选" in text or "单项" in text:
        qtype = "single"
    elif _is_judge(options):
        qtype = "judge"

    stem = text
    for o in options:
        # 用整行文本（含字母）剔除选项，避免残留选项正文
        if o.get("full"):
            stem = stem.replace(o["full"], " ")
        stem = stem.replace(o["text"], " ")
    stem = re.sub(r"\s+", " ", stem).strip()
    if len(stem) < 2:
        stem = text[:120]

    # 排除"整页容器"误判
    if len(options) > 12 or len(stem) > 800:
        return None
    return Question(stem, qtype, options, el)


def _dedupe(questions):
    out = []
    seen = set()
    for q in questions:
        key = _norm(q.stem)[:80]
        if not key or key in seen:
            continue
        # 若已有题目的题干完全包含这道题，视为容器重复，丢弃
        if any(key in s for s in seen) or any(s in key and len(s) > 30 for s in seen):
            continue
        seen.add(key)
        out.append(q)
    return out


def extract_questions(page, log):
    questions = []
    for sel in QUESTION_SELECTORS:
        try:
            elements = page.query_selector_all(sel)
        except Exception:  # noqa: BLE001
            continue
        for el in elements:
            q = _parse_question(el, log)
            if q is not None:
                questions.append(q)
    questions = _dedupe(questions)

    if not questions:
        # 兜底：按 radio 的 name 分组重建题目
        groups = {}
        try:
            radios = page.query_selector_all('input[type=radio]')
        except Exception:  # noqa: BLE001
            radios = []
        for r in radios:
            try:
                name = r.get_attribute("name") or "group"
            except Exception:  # noqa: BLE001
                name = "group"
            groups.setdefault(name, []).append(r)
        for name, rs in groups.items():
            container = _nearest_container(rs[0], len(rs))
            if container is None:
                continue
            q = _parse_question(container, log)
            if q is not None:
                questions.append(q)
        questions = _dedupe(questions)

    log.info(f"  解析到 {len(questions)} 道题")
    for q in questions:
        log.debug(f"    [{q.type}] {q.stem[:40]} ({len(q.options)} 选项)")
    return questions


def _nearest_container(el, n_inputs, max_depth=6):
    cur = el
    for _ in range(max_depth):
        try:
            parent = cur.query_selector("xpath=..")
        except Exception:  # noqa: BLE001
            return None
        if parent is None:
            return None
        try:
            cnt = len(parent.query_selector_all("input"))
            if cnt >= n_inputs and len(_visible_text(parent)) > 8:
                return parent
        except Exception:  # noqa: BLE001
            return None
        cur = parent
    return None


# ---------------- 作答 ----------------
# 字母型答案：A / AB / A、B / A,B / A和B / A与B（整体必须是字母列表）
_LETTERS_ONLY_RE = re.compile(r"^[A-Za-z][A-Za-z、,，;；/|和与\s]*$")
_ANSWER_DELIMITERS = re.compile(r"[、,，;；/|#＃]+|\s+[和与]\s*")


def _parse_letters(answer):
    """仅当答案整体就是"字母列表"时才按字母解析。

    旧实现是"抽出所有 A-Z"，会把"pH值""Cooling"这类文本答案里的字母当成选项字母，
    导致选错或漏选。
    """
    raw = (answer or "").strip()
    if not raw or len(raw) > 24:
        return []
    if not _LETTERS_ONLY_RE.match(raw):
        return []
    letters = re.findall(r"[A-Za-z]", raw.upper())
    return letters if letters and len(letters) <= 8 else []


def split_answer_parts(answer):
    """把答案拆成多个片段（多选常见写法："甲、乙、丁" / "A,B" / "火灾性事故 爆炸性事故"）。

    护栏：纯英文长句不拆（避免把 "cut off power supply" 拆成单词去和选项做包含匹配）。
    """
    raw = str(answer or "")
    if _ANSWER_DELIMITERS.search(raw):
        parts = _ANSWER_DELIMITERS.split(raw)
    elif len(raw) > 16 and re.search(r"[A-Za-z]{4,}", raw):
        return [raw.strip()] if raw.strip() else []
    else:
        parts = raw.split()
    return [part.strip() for part in parts if part.strip()]


JS_READ_RECORDED = r"""
(el) => {
  const li = el.querySelector('li[qid]');
  if (!li) return null;
  const qid = li.getAttribute('qid');
  const inp = document.querySelector('input[name="answer' + qid + '"]')
           || document.querySelector('#answer' + qid);
  return inp ? String(inp.value || '') : null;
}
"""


def _read_recorded_answer(el):
    """读取平台隐藏域中已记录的答案（如 answer123=ABD）。"""
    try:
        return el.evaluate(JS_READ_RECORDED)
    except Exception:  # noqa: BLE001
        return None


def _option_is_checked(option):
    """读选项真实选中态；无法确定返回 None（此时不做任何二次点击）。"""
    el = (option or {}).get("el")
    if el is None:
        return None
    try:
        return bool(el.is_checked())
    except Exception:  # noqa: BLE001
        pass
    try:
        inp = el.query_selector('input[type=radio], input[type=checkbox]')
        if inp is not None:
            return bool(inp.is_checked())
    except Exception:  # noqa: BLE001
        pass
    try:
        cls = (el.get_attribute("class") or "").lower()
        tokens = set(cls.split())
        if tokens & {"checked", "active", "selected", "is-checked"}:
            return True
        if "checkbox" in cls or "radio" in cls:
            return False
    except Exception:  # noqa: BLE001
        pass
    return None


def _click_option(option, log):
    el = option["el"]
    try:
        if el.is_visible():
            el.click(timeout=3000)
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        inp = el.query_selector('input[type=radio], input[type=checkbox]')
        if inp is not None:
            inp.check(force=True, timeout=3000)
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        el.click(force=True, timeout=3000)
        return True
    except Exception:  # noqa: BLE001
        return False


# 词组类：用"包含"匹配（"不正确"必须优先于"正确"判断）
JUDGE_FALSE_PHRASES = ("不正确", "不对", "不符", "错误", "错", "×", "否", "非", "false", "no")
JUDGE_TRUE_PHRASES = ("正确", "对", "√", "是", "true", "yes")
# 单字符类：必须"完全相等"才认（否则任意含 b/f/1 的文本都会被误判）
JUDGE_FALSE_EXACT = {"f", "fa", "n", "0", "b", "x"}
JUDGE_TRUE_EXACT = {"t", "tr", "y", "1", "a"}


def judge_index(text):
    """判断题答案归一化 → 0=对 / 1=错 / None。

    规则：① 先判否定词组（"不正确/不对"不能当成"对"）
          ② 再判肯定词组
          ③ 单字母/数字必须整体相等（避免 a-b-c 之类的误命中）
    """
    t = _norm(text)
    if not t:
        return None
    if any(k in t for k in JUDGE_FALSE_PHRASES):
        return 1
    if any(k in t for k in JUDGE_TRUE_PHRASES):
        return 0
    if t in JUDGE_FALSE_EXACT:
        return 1
    if t in JUDGE_TRUE_EXACT:
        return 0
    return None


def find_answer_options(options, answer, qtype):
    """只返回能唯一、完整映射到当前选项的答案。"""
    raw = str(answer or "").strip()
    if not raw:
        return []
    labels = {str(o.get("letter") or "").upper(): o for o in options}
    if qtype == "judge":
        if raw.upper() in labels:
            return [labels[raw.upper()]]
        truth = judge_index(raw)
        if truth is not None:
            matches = [o for o in options if judge_index(o.get("text")) == truth]
            if len(matches) == 1:
                return matches
    letters = list(dict.fromkeys(_parse_letters(raw)))
    if letters and all(letter in labels for letter in letters):
        return [labels[letter] for letter in letters] if qtype == "multi" or len(letters) == 1 else []

    choices = [(_norm(o.get("text")), o) for o in options]
    normalized = _norm(raw)
    exact = [o for text, o in choices if normalized and text == normalized]
    if exact:
        return exact if len(exact) == 1 else []
    parts = split_answer_parts(raw) if qtype == "multi" else [raw]
    targets = []
    for part in dict.fromkeys(_norm(part) for part in parts):
        if not part:
            return []
        matches = [o for text, o in choices if part == text]
        if not matches:
            matches = [o for text, o in choices if
                       (len(part) >= 3 and part in text) or (len(text) >= 4 and text in part)]
        if len(matches) != 1 or any(matches[0] is target for target in targets):
            return []
        targets.extend(matches)
    return targets


def answer_fits_options(answer, options, qtype):
    if qtype == "text":
        return bool(str(answer or "").strip())
    targets = find_answer_options(options, answer, qtype)
    return bool(targets) and (qtype != "multi" or len(options) < 3 or len(targets) >= 2)


def _text_inputs(q):
    try:
        return [el for el in q.element.query_selector_all(
            "textarea:not([disabled]):not([readonly]), input[type=text]:not([disabled]):not([readonly])"
        ) if el.is_visible()]
    except Exception:  # noqa: BLE001
        return []


def _text_answers(answer, fields):
    raw = str(answer or "").strip()
    parts = [s.strip() for s in raw.split("|")] if len(fields) > 1 else [raw]
    return parts if len(parts) == len(fields) and all(parts) else []


def _answer_confirmed(q, answer):
    if q.type == "text":
        fields = _text_inputs(q)
        parts = _text_answers(answer, fields)
        if not parts:
            return False
        try:
            return all(field.input_value().strip() == part for field, part in zip(fields, parts))
        except Exception:  # noqa: BLE001
            return False
    targets = find_answer_options(q.options, answer, q.type)
    want = {o["letter"] for o in targets}
    if not want:
        return False
    checked = {o["letter"] for o in q.options if _option_is_checked(o) is True}
    recorded = _read_recorded_answer(q.element)
    if recorded is not None:
        if not str(recorded).strip():
            return False
        recognized = {o["letter"] for o in find_answer_options(q.options, recorded, q.type)}
        if recognized:
            return recognized == want and (not checked or checked == want)
    return checked == want


def fill_answer(q, answer, log):
    if not answer:
        return False
    # 判断题专处理：答案是"对/错/正确/√/T/F"等，需要映射到具体选项
    if q.type == "judge":
        # ① 答案本身可能就是我们选项的字母（如 TR/FA、A/B）→ 精确字母匹配最可靠
        #    （学习通判断题的选项字母常是 TR/FA = True/False，judge_index 不认识）
        la = (str(answer) or "").strip().upper()
        if la:
            hit = next((o for o in q.options if (o.get("letter") or "").upper() == la), None)
            if hit is not None and (_option_is_checked(hit) is True or _click_option(hit, log)):
                log.info(f"  判断题作答：{la} → 选中「{hit['text'][:12]}」")
                return True
            # ② 题库惯例 A=对 / B=错：先按选项正文语义对齐，
            #    页面把"错"放第 1 项时才不会被位置硬映射带偏。
            if la in ("A", "B") and len(q.options) >= 2:
                ji = 0 if la == "A" else 1
                tgt = next((o for o in q.options
                            if judge_index(o.get("text") or "") == ji), None)
                if tgt is None:
                    tgt = q.options[0] if la == "A" else q.options[1]
                if _option_is_checked(tgt) is True or _click_option(tgt, log):
                    log.info(f"  判断题作答：{la} → 选中「{tgt['text'][:12]}」")
                    return True
        # ③ 归一化"对/错"再匹配
        idx = judge_index(answer)
        if idx is not None:
            target = next((o for o in q.options if judge_index(o["text"]) == idx), None)
            if target is None and 0 <= idx < len(q.options):
                target = q.options[idx]          # 选项文本是 A/B 等字母时按顺序对应
            if target is not None and (_option_is_checked(target) is True or _click_option(target, log)):
                log.info(f"  判断题作答：{str(answer)[:8]} → 选中「{target['text'][:12]}」")
                return True
        # 归一化失败则退回通用文本匹配
    if q.type == "text":
        fields = _text_inputs(q)
        parts = _text_answers(answer, fields)
        if not parts:
            return False
        try:
            for field, part in zip(fields, parts):
                field.fill(part)
            return True
        except Exception:  # noqa: BLE001
            return False

    targets = find_answer_options(q.options, answer, q.type)
    if not targets:
        log.warning("  答案无法完整、唯一地匹配到当前选项，本题按未作答处理")
        return False
    # 多选题只有一项命中时保留额外的漏选防护。
    if q.type == "multi":
        if len(targets) <= 1 and len(q.options) >= 3:
            # 真机踩坑（12-10 13:57）：多选题只落到 1 项照样提交，还记成「已作答」。
            # 漏选 = 部分分甚至 0 分，比留空更糟（留空至少不会被当成答对）。
            # 这里一个选项都不点，留给后续的模型补答。
            log.warning(f"  ✘ 多选题只匹配到 {len(targets)} 项（答案：{str(answer)[:40]}）"
                        f"→ 不作答，避免漏选提交；本题转 unknown")
            return False
        if len(targets) <= 1 and len(q.options) > 1:
            log.warning(f"  ⚠ 多选题只选中 1 项（答案：{str(answer)[:40]}）；"
                        f"若本题确为多选，请人工核对")
        for option in q.options:
            if option not in targets and _option_is_checked(option) is True and not _click_option(option, log):
                return False
    results = [_option_is_checked(t) is True or _click_option(t, log) for t in targets]
    ok = bool(results) and all(results)
    if not ok:
        log.warning(f"  ⚠ 选项未全部点击成功（成功 {sum(bool(x) for x in results)}/{len(results)}），"
                    f"本题按未作答处理")
    if ok and q.type == "multi":
        log.info(f"  多选题已选 {len(targets)} 项：{''.join(o.get('letter') or '?' for o in targets)}")

    # 选后自检：先等前端回调落库，再读隐藏域。补选/取消前必须确认真实
    # checked 状态——对已选 checkbox 再 click 等于取消，绝不能盲点。
    want = {o.get("letter") for o in targets if o.get("letter")}
    check_set = q.type == "multi" or bool(
        want and all(len(x) == 1 and x.isalpha() for x in want))
    if ok and check_set:
        _wait(q.element, 150)
        recorded = _read_recorded_answer(q.element)
        if recorded is not None and want:
            _rec = str(recorded).strip()
            _dom = {o.get("letter") for o in q.options
                    if _option_is_checked(o) is True}
            if not _rec and _dom == want:
                # 隐藏域尚未写入/模板变了，但页面选中态完全正确 → 不折腾
                log.info("  隐藏域为空但页面选中态与目标一致，按页面状态判定通过")
            elif not re.fullmatch(r"[A-Ha-h,;\s]*", _rec):
                # "true"/数字/选项 ID 等格式，字母切分必然误判 → 不信它
                log.warning(f"  平台隐藏域非字母格式（{_rec[:20]!r}），跳过字母比对")
            else:
                got = set(re.findall(r"[A-Za-z]", _rec.upper()))
                missing = {c for c in want - got if c.isalpha()}
                extra = {c for c in got - want if c.isalpha()}
                if missing:
                    log.warning(f"  ⚠ 平台仅记录 {''.join(sorted(got)) or '空'}，缺少 "
                                f"{''.join(sorted(missing))} → 自动补选")
                    for letter in sorted(missing):
                        t = next((o for o in q.options if o.get("letter") == letter), None)
                        # 只在"确认未选中"时补点；None（未知）绝不盲点
                        if t is None or _option_is_checked(t) is not False:
                            continue
                        if _click_option(t, log):
                            log.info(f"     已补选 {letter}")
                if extra:
                    log.warning(f"  ⚠ 平台多记录了 {''.join(sorted(extra))} → 自动取消")
                    for letter in sorted(extra):
                        t = next((o for o in q.options if o.get("letter") == letter), None)
                        # 只在"确认已选中"时取消
                        if t is None or _option_is_checked(t) is not True:
                            continue
                        if _click_option(t, log):
                            log.info(f"     已取消 {letter}")
                _wait(q.element, 150)
                final = _read_recorded_answer(q.element)
                final_got = set(re.findall(r"[A-Za-z]", str(final or "").upper()))
                if final_got != want and _dom == want:
                    # 隐藏域写入滞后，页面选中态才是真实状态
                    log.info("  选后核对：页面选中态正确，隐藏域滞后不判失败")
                elif final_got != want:
                    log.warning(f"  ⚠ 平台记录 {''.join(sorted(final_got)) or '空'} 与目标 "
                                f"{''.join(sorted(want))} 不一致，本题按未作答处理")
                    ok = False
                else:
                    log.info(f"  选后核对通过：{''.join(sorted(final_got))}")
    return ok


# ---------------- 提交 / 结果 ----------------
# 提交后的"二次确认"弹窗按钮（可能出现在答题帧，也可能在父页面）
CONFIRM_SELECTORS = [
    ".layui-layer-btn0", "#popok", "#popokBtn", ".popbtn a", ".popbtn .ok",
    'button:has-text("确定")', 'a:has-text("确定")',
    'button:has-text("确认")', 'a:has-text("确认")',
    'button:has-text("是")', 'a:has-text("是")',
    '[class*="confirm"] button', '[class*="dialog"] button',
]


def _search_roots(page):
    """确认弹窗可能出现在当前 frame、父 page，或 page 下的其它 frame 里。"""
    parent = getattr(page, "page", None) or page
    roots = []
    for root in (page, parent, *_containers(parent)):
        if not any(root is existing for existing in roots):
            roots.append(root)
    return roots


def _submit_button(page):
    """找提交按钮。

    坑：学习通答题页的题目与按钮常在 iframe（ans-attach-ct 等）里，
    只 query 主 page 会永远找不到 → 表现为「题目做完了但没有提交按钮，一直干等」。
    因此必须遍历所有 frame。
    """
    for root in _containers(page):
        for sel in SUBMIT_SELECTORS:
            try:
                el = root.query_selector(sel)
                if el is not None and el.is_visible():
                    return el
            except Exception:  # noqa: BLE001
                continue
    return None


def _confirm_dialog(page, log, ready=None):
    """点掉"确定提交吗？"类二次确认框（答完题后提交的必经步骤）。"""
    if _unanswered_hint(page):
        return False
    for root in _search_roots(page):
        for sel in CONFIRM_SELECTORS:
            try:
                el = root.query_selector(sel)
            except Exception:  # noqa: BLE001
                continue
            if el is None:
                continue
            try:
                if not el.is_visible():
                    continue
                if _unanswered_hint(page) or (ready is not None and not ready()):
                    return False
                el.click(timeout=3000)
                log.info(f"  已点击提交确认按钮（{sel}）")
                return True
            except Exception:  # noqa: BLE001
                continue
    return False


def _unanswered_hint(page):
    """读取页面上"还有X道题未作答"之类的拦提交提示。"""
    selectors = ", ".join((*DIALOG_SELECTORS, "[role=alertdialog]", "dialog[open]",
                           ":is(div,section):has(> .popbtn)", ":is(div,section):has(> #popok)"))
    for frame in _search_roots(page):
        try:
            texts = frame.evaluate(r"""(sel) => {
              const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
              return [...document.querySelectorAll(sel)].filter(visible).map(e=>e.innerText || '')
                .filter(Boolean).concat(document.body?.innerText || '');
            }""", selectors)
        except Exception:  # noqa: BLE001
            continue
        for text in texts[:-1] if isinstance(texts, list) else [texts]:
            hint = unanswered_prompt(text)
            if hint:
                return hint[:80]
        body = texts[-1] if isinstance(texts, list) and texts else ""
        for line in body.splitlines():
            if re.search(r"还有|仍有|尚有|存在|剩余|请|提示|确认|交卷", line):
                hint = unanswered_prompt(line)
                if hint:
                    return hint[:80]
    return ""


def submit_quiz(page, log, humanizer=None, *, ready=None):
    """提交测验：点提交 → 处理二次确认 → 必须有请求或页面变化才判成功。"""
    def blocked():
        hint = _unanswered_hint(page)
        if hint:
            log.warning(f"  检测到未完成提示：{hint}，取消提交")
            return True
        if ready is not None and not ready():
            log.warning("  提交前核对仍有未作答或无法确认的题目")
            return True
        return False

    if blocked():
        return False
    btn = _submit_button(page)
    if btn is None:
        _p = getattr(page, "page", page)
        for _ in range(3):
            _wait(page, 1500)
            try:
                _p.mouse.wheel(0, 1500)
            except Exception:  # noqa: BLE001
                pass
            btn = _submit_button(page)
            if btn is not None:
                log.info("  滚动后找到提交按钮")
                break
    if btn is None:
        log.warning("  重试 3 次仍未找到提交按钮 → 跳过本节，直接进入下一节")
        return None
    if blocked():
        return False

    evidence = []
    native_unanswered = []
    before_url = getattr(page, "url", "")
    event_page = getattr(page, "page", None) or page

    def _on_response(r):
        url = (r.url or "").lower()
        if r.request.method in ("POST", "PUT", "PATCH") and any(
            keyword in url for keyword in ("submit", "answer", "quiz", "test", "score", "result")
        ):
            evidence.append(r.status)

    def _on_dialog(dialog):
        hint = unanswered_prompt(dialog.message)
        if hint:
            native_unanswered.append(hint)
        try:
            if native_unanswered:
                dialog.dismiss()
            else:
                dialog.accept()
        except Exception:  # noqa: BLE001  可能已由 BrowserSession 处理。
            pass

    listeners = []
    try:
        for event, callback in (("response", _on_response), ("dialog", _on_dialog)):
            event_page.on(event, callback)
            listeners.append((event, callback))
    except Exception:  # noqa: BLE001  FakePage 无事件接口时降级
        pass

    try:
        try:
            if humanizer is not None:
                humanizer.click(getattr(page, "page", page), btn, timeout=5000)
            else:
                btn.click(timeout=3000)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"  点击提交按钮失败: {str(exc)[:60]}")
            return False
        _wait(page, 2000)
        confirmed = False
        for _ in range(4):
            hint = next(iter(native_unanswered), "") or _unanswered_hint(page)
            if hint:
                log.warning(f"  平台提示未完成：{hint}，取消确认并停止提交")
                return False
            if not confirmed and _confirm_dialog(page, log, ready):
                confirmed = True
                _wait(page, 3000)
                hint = next(iter(native_unanswered), "") or _unanswered_hint(page)
                if hint:
                    log.warning(f"  平台提示未完成：{hint}，停止提交")
                    return False
            if evidence and evidence[-1] >= 400:
                log.warning(f"  提交请求返回 HTTP {evidence[-1]}，本次提交未确认")
                return False
            if _submit_button(page) is None:
                after_url = getattr(page, "url", "")
                ok = bool(evidence and 200 <= evidence[-1] < 400) or bool(
                    before_url and after_url and before_url != after_url)
                if ok:
                    log.info("  提交成功（有请求/页面变化证据）")
                else:
                    log.warning("  提交按钮虽消失，但无请求或页面变化证据 → 不判成功")
                return ok
            # 点击已经发出。网络慢时只等待页面更新，避免把同一份答卷再交一遍。
            _wait(page, 2500)
        log.warning("  提交状态未确认，停止自动重提，请核对平台结果")
        return False
    finally:
        for event, callback in listeners:
            try:
                event_page.remove_listener(event, callback)
            except Exception:  # noqa: BLE001
                pass


def _verify_feedback_value(v, q):
    """校验结果页回读的一条"答案"确实属于本题（防把"我的答案"等脏文本入库）。

    通过则返回规范化后的答案文本，否则 None。三个通道：
    ① 纯选项字母（A-H 在选项范围内 / 判断题 TR、FA）；
    ② 能对上本题某个选项的正文（与 fill_answer 同标准的归一化匹配，返回选项正文）；
    ③ 判断词（对/错/√/× 等）能对上选项的判断语义。
    """
    t = (v or "").strip()
    if not t or len(t) >= 100:
        return None
    if q.options:
        # 结果页常写 "正确答案：AB"，先剥前缀再判断
        t = re.sub(r"^(正确答案|参考答案|答案)\s*[:：是为]?\s*", "", t).strip()
        la = t.upper()
        if len(t) == 1 and "A" <= la <= "H":
            idx = ord(la) - 65
            if 0 <= idx < len(q.options):
                return la
        # 多选反馈："AB" / "A、B" / "A, C"；须全部落在本选项数内
        if re.fullmatch(r"[A-Ha-h][A-Ha-h,，、;；\s]*", t):
            _ls = list(dict.fromkeys(c.upper() for c in t if c.upper() in "ABCDEFGH"))
            if (1 <= len(_ls) <= len(q.options)
                    and all(ord(c) - 65 < len(q.options) for c in _ls)):
                return "".join(sorted(_ls))
        if la in ("TR", "FA"):
            for o in q.options:
                if (o.get("letter") or "").upper() == la:
                    return la
        norm_v = _norm(t)
        for o in q.options:
            norm_o = _norm(o.get("text") or "")
            if not norm_o:
                continue
            if (norm_v == norm_o or norm_v in norm_o
                    or (len(norm_o) >= 4 and norm_o in norm_v)):
                return (o.get("text") or t).strip()
        ji = {"TR": 0, "FA": 1}.get(la)
        if ji is None:
            ji = judge_index(t)
        if ji is not None:
            for o in q.options:
                if judge_index(o.get("text") or "") == ji:
                    return t
    return None


def read_result(page, questions, bank, log):
    text = ""
    for frame in _containers(page):
        try:
            text += frame.evaluate("() => (document.body ? document.body.innerText : '')") or ""
        except Exception:  # noqa: BLE001
            continue
    score = None
    for pat in SCORE_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                score = float(m.group(1))
                break
            except ValueError:
                continue
    # 回读正确答案沉淀题库：只认明确的正确标记 class token，
    # 排除 incorrect / wrong / copyright / bright 等子串误命中；
    # 且只有真正读到分数才沉淀，避免在答题页污染题库。
    def _collect(qs):
        n = 0
        for q in qs:
            if not q.options:
                continue
            try:
                rights = q.element.query_selector_all(
                    '[class~="correct"], [class~="right"], [class~="true"],'
                    ' [class~="rightAnswer"], [class~="correctAnswer"],'
                    ' [class~="answer-correct"], [class~="answer-right"]')
            except Exception:  # noqa: BLE001
                continue
            values = []
            for r in rights:
                try:
                    cls = (r.get_attribute("class") or "").lower()
                except Exception:  # noqa: BLE001
                    cls = ""
                if any(bad in cls for bad in
                       ("incorrect", "wrong", "copyright", "bright", "unright")):
                    continue
                got = _verify_feedback_value(_visible_text(r), q)
                if got and got not in values:
                    values.append(got)
            if values:
                bank.record(q.stem, "|".join(values[:6]), q.type)
                n += 1
        return n

    recorded = 0
    if score is not None:
        recorded = _collect(questions)
        if recorded == 0:
            # 交卷后 iframe 重载/跳转 → 旧 q.element 是 Detached ElementHandle，
            # 上面的查询会全部抛异常被吞。重抓结果页题目再读一次。
            try:
                fresh = extract_questions(page, log)
            except Exception:  # noqa: BLE001
                fresh = []
            if fresh:
                log.info(f"  结果页重抓到 {len(fresh)} 题，重新回读正确答案")
                recorded = _collect(fresh)
    if recorded:
        log.info(f"  已从结果页沉淀 {recorded} 道题到题库（已逐条校验归属）")
    return score


def _quiz_controls_ready(page, parsed_count):
    """核对原生表单和总题量，拦住解析器漏掉的题。"""
    try:
        return page.evaluate(r"""(parsed) => {
          const visible = e => e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
          const hosts = 'fieldset, .TiMu, .newTiMu, .singleQuesId, .duoTi, .judgeTi, .quiz-question, [data-question-id]';
          const groups = new Map();
          for (const e of document.querySelectorAll('input[type=radio],input[type=checkbox]')) {
            if (e.disabled || !visible(e) && ![...(e.labels || [])].some(visible)
                && !visible(e.closest('li, [role=option]'))) continue;
            const question = e.closest(hosts), host = question || e.form || document.body;
            if (!groups.has(host)) groups.set(host, new Map());
            const entries = groups.get(host), key = question && e.type === 'checkbox' ? e.type : e.name || e.type;
            entries.set(key, (entries.get(key) || false) || e.checked);
          }
          let choiceQuestions = 0;
          for (const entries of groups.values()) {
            if ([...entries.values()].some(checked => !checked)) return false;
            choiceQuestions += entries.size;
          }
          if (choiceQuestions > parsed) return false;
          for (const e of document.querySelectorAll('textarea, input[type=text]')) {
            if (!e.disabled && !e.readOnly && e.closest(hosts) && visible(e) && !e.value.trim()) return false;
          }
          const words = document.body?.innerText || '';
          const counts = [...words.matchAll(/(?:题量\s*[:：]|共)\s*(\d+)\s*(?:道)?题/g)]
            .map(m => Number(m[1]));
          return !counts.some(count => count > parsed);
        }""", parsed_count) is True
    except Exception:  # noqa: BLE001
        return False


def decode_font_texts(page, questions, cfg, log):
    """若答题页使用了学习通加密字体（cxSecretStyle），还原题面与选项文本。

    解码后题干才是「人能读懂、题库/联网搜索能匹配」的真实文本。
    """
    try:
        if not bool(cfg.quiz.decode_font):
            return False
        try:
            html = page.evaluate("() => (document.documentElement ? document.documentElement.outerHTML : '')") or ""
        except Exception:  # noqa: BLE001
            return False
        from .font_decoder import FontDecoder
        if not FontDecoder.detect(html):
            return False
        decoder = FontDecoder.from_html(html, cfg.quiz.font_table, log)
        if decoder is None:
            return False
        changed = 0
        for q in questions:
            new_stem = decoder.decode(q.stem, log)
            if new_stem and new_stem != q.stem:
                changed += 1
                q.stem = new_stem
            for o in q.options or []:
                o["text"] = decoder.decode(o.get("text") or "", log)
        log.info(f"  已通过加密字体映射还原题面（{changed}/{len(questions)} 道题文本已还原）")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"字体解码失败（将按原文本处理）: {str(exc)[:90]}")
        return False


def _tiku_text_to_letters(text, options, qtype="single"):
    """把题库返回的"文本答案"对齐成本页选项字母（选项顺序不同也不会错）。

    多选可能返回 "爱岗敬业#诚实守信" / "爱岗敬业、诚实守信"，逐个片段对齐后合并。
    """
    targets = find_answer_options(options, text, qtype)
    return "".join(sorted(o["letter"] for o in targets)) or None


def run_quiz(session, cfg, log, page, popup, bank, online=None, humanizer=None):
    """page 可以是 Page，也可以是已经打开答题页的 Frame。

    未能可靠写入的题先用配置的大模型补答，整份试卷都核对通过才提交。
    """
    _wait(page, 2500)
    try:
        popup.tick(page)
    except RiskControlStop:
        raise
    except Exception:  # noqa: BLE001
        pass
    questions = extract_questions(page, log)
    if not questions:
        for frame in _containers(page):
            if frame is page:
                continue
            questions = extract_questions(frame, log)
            if questions:
                page = frame
                break
    if questions:
        # 先尝试用加密字体映射还原题面（还原后题库/联网搜索才有意义）
        decode_font_texts(page, questions, cfg, log)
        try:
            from .online_answer import looks_obfuscated
            if looks_obfuscated(" ".join(q.stem for q in questions[:3])):
                log.warning("题面仍疑似加密字体混淆，将校验答案能否对齐当前题目")
        except Exception:  # noqa: BLE001
            pass
    if not questions:
        return "failed", "未识别到可定位的题目控件，作答未完成，未提交"

    unknown = []
    recorded_answers = []
    conflicts = []
    local_hits = 0
    online_hits = 0
    guess_hits = 0
    tiku_hits = 0
    llm_hits = 0
    llm_solver = LLMAnswer(cfg, log)
    llm_cfg = cfg.quiz.get("llm", {}) or {}
    min_conf = float(llm_cfg.get("min_confidence", 0.55) or 0)
    if llm_solver.enabled:
        ok, why = llm_solver.available()
        log.info(f"  大模型答题：{'已启用（' + llm_solver.model + '）' if ok else '跳过 — ' + why}")
    tiku = Tiku(cfg, log)
    if tiku.enabled:
        ok, why = tiku.available()
        log.info(f"  第三方题库：{'已启用（' + tiku.describe() + '）' if ok else '跳过 — ' + why}")
    for q in questions:
        # 1) 本地题库优先（未验证的联网答案会标注出来）
        hit = None if q.recovered else bank.lookup(q.stem)
        answer = hit["answer"] if isinstance(hit, dict) else hit
        if answer is not None and not answer_fits_options(answer, q.options, q.type):
            log.warning("  本地候选答案与本页选项不符，继续查其他来源")
            answer = None
        source = "本地题库" if (isinstance(hit, dict) and hit.get("verified")) else "本地题库(未验证)"
        # 2) 题库未命中 → 大模型（若启用）→ 联网搜题
        rec_source = "online"
        # 1b) 本地"未验证"答案只当候选：若联网能给出**双源一致**的不同答案，以联网为准。
        #     旧实现只要题库命中就跳过搜索，历史上的联网错答案被"本地题库"永久锁死
        #     （实测：金属梯子 A 是错的，重启后被当成已验证答案直接使用）。
        if (answer is not None and isinstance(hit, dict) and not hit.get("verified")
                and online is not None
                and bool(cfg.quiz.online_search.get("reverify_unverified", True))):
            try:
                fresh = None
                if (bool(cfg.quiz.online_search.get("cross_check", True))
                        and hasattr(online, "search_cross")):
                    cres = online.search_cross(session.context, q.stem, q.options, q.type)
                    if cres.get("agree"):
                        fresh = cres.get("answer")
                if (answer_fits_options(fresh, q.options, q.type)
                        and _norm(str(fresh)) != _norm(str(answer))):
                    log.warning(f"  本地未验证答案 {str(answer)[:18]} 与联网双源 {str(fresh)[:18]} "
                                f"不一致 → 采信联网")
                    answer = fresh
                    rec_source = "cross_checked"
                    source = "双源核对(覆盖未验证题库)"
            except Exception as exc:  # noqa: BLE001
                log.debug(f"  未验证答案复核失败（继续用本地候选）: {str(exc)[:60]}")
        # 1.5) 第三方题库：结构化答案，比网页搜索准且快（命中即止）
        if answer is None and tiku.enabled and not q.recovered:
            ta, tkind, tprov, tnote = tiku.query(q.stem, q.options, q.type)
            if ta:
                mapped = ta if tkind == "letter" else _tiku_text_to_letters(ta, q.options, q.type)
                if answer_fits_options(mapped, q.options, q.type):
                    answer, rec_source, source = mapped, "tiku", f"题库({tprov})"
                    log.info(f"  题库作答（{tprov}）：{q.stem[:24]}… → {mapped}"
                             + ("" if tkind == "letter" else f"（原文 {ta[:16]}）"))
                else:
                    log.warning(f"  题库({tprov}) 返回「{ta[:16]}」但无法对齐本页选项 → 丢弃")

        stem_for_model = q.stem
        if q.type == "text" and (blanks := len(_text_inputs(q))) > 1:
            stem_for_model += f"\n本题有 {blanks} 个空，请按页面顺序用 | 分隔全部答案。"
        if answer is None and llm_solver.enabled:
            la, conf, reason = llm_solver.solve(stem_for_model, q.options, q.type)
            if la and conf < min_conf:
                log.warning(f"  大模型置信度 {conf:.2f} < 门槛 {min_conf:.2f} → 放弃该题（宁缺勿错）")
                la = None
            if answer_fits_options(la, q.options, q.type):
                answer = la
                rec_source = "llm"
                source = f"大模型(置信{conf:.1f})"
                log.info(f"  大模型作答：{q.stem[:26]}… → {la}"
                         + (f"（{reason}）" if reason else ""))
                # 置信度校准：模型自报 conf 普遍虚高，单靠 min_confidence 门槛拦不住。
                # 触发复核：显式全量复核(cross_check_with_search)，或自置信度低于
                # 灰区阈值 verify_below（0=关闭）。用独立证据给虚高的自信"称重"。
                from .online_answer import same_answer
                verify_all = bool(llm_cfg.get("cross_check_with_search"))
                verify_below = float(llm_cfg.get("verify_below", 0) or 0)
                need_verify = online is not None and (
                    verify_all or (verify_below > 0 and conf < verify_below))
                if need_verify:
                    cres = online.search_cross(session.context, q.stem, q.options, q.type)
                    sa = cres.get("answer")
                    if answer_fits_options(sa, q.options, q.type):
                        same = same_answer(str(sa), str(la), q.options)
                        log.info(f"  大模型交叉复核：搜索={sa} / 模型={la} → "
                                 + ("一致 ✔" if same else "不一致 ⚠"))
                        if same:
                            # 互相印证 → 升级为可信来源，入库后不会被弱证据推翻
                            rec_source = "llm_verified"
                            source = f"大模型+搜索互证(置信{conf:.1f})"
                        else:
                            # 冲突仲裁：不再无脑采信模型。搜索双源一致的证据强于单模型；
                            # 模型高置信但搜索未达双源一致时保留模型；否则采信搜索的明确答案。
                            if cres.get("agree"):
                                adopted, why = sa, "搜索双源一致，证据强于单模型"
                            elif conf >= 0.85:
                                adopted, why = la, f"模型置信{conf:.2f}较高，搜索未达双源一致"
                            else:
                                adopted, why = sa, f"模型置信仅{conf:.2f}，采信搜索明确答案"
                            conflicts.append(f"{q.stem[:20]}：大模型={la} / 搜索={sa}"
                                             f"（冲突，{why}）")
                            log.warning(f"  → 大模型与搜索冲突，采信 {adopted}：{why}")
                            if adopted != la:
                                answer = sa
                                rec_source = "cross_checked" if cres.get("agree") else "online_conflict"
                                source = "搜索复核(覆盖大模型)"
        if answer is None and online is not None:
            use_cross = (bool(cfg.quiz.online_search.get("cross_check", True))
                         and hasattr(online, "search_cross"))
            if use_cross:
                cres = online.search_cross(session.context, q.stem, q.options, q.type)
                answer = cres.get("answer")
                rec_source = cres.get("source") or "online"
                if cres.get("agree"):
                    source = "双源一致"
                elif rec_source == "online_conflict":
                    source = "冲突采信"
                    conflicts.append(q.stem[:22] + "：" + str(cres.get("note", ""))[:70])
                elif answer:
                    source = "单源(未验证)"
            else:
                answer = online.search(session.context, q.stem, q.options, q.type)
                source = "联网搜索"
        # ★ 多选题完整性：没答案或只选到 1 项（漏选=部分分/0 分）→ 补搜完整答案列表
        if q.type == "multi" and online is not None and (
                len(find_answer_options(q.options, answer, q.type)) < 2):
            try:
                full_ans, ev = online.search_multi_full(session.context, q.stem, q.options)
                current = {o["letter"] for o in find_answer_options(q.options, answer, q.type)}
                full = {o["letter"] for o in find_answer_options(q.options, full_ans, q.type)}
                if len(full) >= 2 and current <= full:
                    answer, rec_source = full_ans, "online"
                    source = "多选补全(逐选项核对)"
                    log.info(f"  ☑ 多选补全：{q.stem[:22]}… → {full_ans}"
                             + (f"｜依据: {ev}" if ev else ""))
            except Exception as exc:  # noqa: BLE001
                log.debug(f"多选补全失败: {str(exc)[:60]}")

        # ★ 判断题兜底：穷尽搜索（含多路变体）后仍无答案 → 按题库惯例给出最可能判断，
        #   明确标注置信度，禁止留空提交（留空与答错同样 0 分，但放弃 = 必错）
        if answer is None and q.type == "judge" and not q.recovered:
            v, conf, why = reasoning.judge_best_guess(q.stem)
            for i, o in enumerate(q.options):
                t = (o.get("text") or "")
                hit = (v == 0 and re.search(r"对|正确|√|是", t)) or \
                      (v == 1 and re.search(r"错|不正确|不对|×|否", t))
                if hit:
                    answer = o.get("letter") or ("TR" if v == 0 else "FA")
                    source = f"推理判断(置信{conf:.2f})"
                    rec_source = "reasoning"
                    log.info(f"  ⚖ 判断题兜底：{q.stem[:22]}… → {'对' if v == 0 else '错'}"
                             f"（置信 {conf:.2f}｜{why}）")
                    break

        if answer is None and not q.recovered:
            # ★ 最后兜底：留空=必错，而且平台会用"还有X道题未作答"拦住提交（6.4 就是这么失败的）
            g, gconf, gwhy = reasoning.best_guess(q.stem, q.options, q.type)
            if g:
                answer, source, rec_source = g, f"兜底推理(置信{gconf:.2f})", "reasoning"
                log.info(f"  ⚑ 兜底作答（{q.type}）：{q.stem[:22]}… → {g}｜{gwhy}")
            else:
                unknown.append(q)
                log.warning(f"  ✘ 无法作答（题型 {q.type}，无选项可猜）：{q.stem[:26]}…")
                continue
        filled = bool(answer and fill_answer(q, answer, log) and _answer_confirmed(q, answer))
        if not filled and llm_solver.available()[0]:
            log.info("  当前答案未能写入或核对，通过大模型补答一次")
            repaired, confidence, _ = llm_solver.solve(
                f"请独立复核本题，严格按题型填写全部答案。\n{stem_for_model}", q.options, q.type
            )
            if (confidence >= min_conf and answer_fits_options(repaired, q.options, q.type)
                    and fill_answer(q, repaired, log) and _answer_confirmed(q, repaired)):
                answer, source, rec_source = repaired, "大模型补答", "llm"
                filled = True
        if filled:
            recorded_answers.append((q, answer))
            if source.startswith("本地题库"):
                local_hits += 1
            elif rec_source == "tiku":
                tiku_hits += 1
            elif rec_source == "reasoning" or source.startswith(("兜底推理", "推理判断")):
                guess_hits += 1
            elif source.startswith("大模型") or source.startswith("搜索复核"):
                llm_hits += 1
                # 互证通过的答案按 llm_verified(4) 入库，可被结果页回读(5)覆盖，
                # 但不会被单源搜索等弱证据推翻。
                bank.record(q.stem, answer, q.type, source=rec_source)
            else:
                online_hits += 1
                # 记录来源：双源一致=已核对 / 冲突采信 / 单源未验证（结果页回读可覆盖）
                bank.record(q.stem, answer, q.type, source=rec_source)
            log.info(f"  已作答（{source}）: {q.stem[:24]} → {str(answer)[:20]}")
        else:
            unknown.append(q)
    log.info(f"  作答统计：本地题库 {local_hits} 题 / 第三方题库 {tiku_hits} 题 / "
             f"大模型 {llm_hits} 题 / 联网搜索 {online_hits} 题"
             f" / 兜底推理 {guess_hits} 题 / 未确认 {len(unknown)} 题")
    if conflicts:
        log.warning(f"  双源冲突 {len(conflicts)} 题（已按策略采信，详见上方日志）：")
        for c in conflicts[:4]:
            log.warning(f"     - {c}")

    if unknown:
        return "failed", f"{len(unknown)} 题未完成或未确认写入，本轮未提交"

    def ready():
        return (_quiz_controls_ready(page, len(questions))
                and all(_answer_confirmed(q, a) for q, a in recorded_answers))

    if not ready():
        return "failed", "提交前检查发现题量不符或仍有未完成题目，本轮未提交"
    submitted = submit_quiz(page, log, humanizer, ready=ready)
    if submitted is None:
        # 页面上根本没有提交按钮（不是点了失败）→ 跳过本节，不进入复核等待
        return "skipped", "未找到提交按钮 → 跳过本节，直接进入下一节"
    if not submitted:
        if _unanswered_hint(page):
            return "failed", "提交被拦截：平台提示仍有题目未作答"
        return "failed", "提交状态未确认，本轮停止自动提交"
    score = read_result(page, questions, bank, log)
    note = "已提交"
    if score is not None:
        note += f"，得分 {score}"
    if conflicts:
        note += f"；双源冲突 {len(conflicts)} 题（已按策略采信）：" + "；".join(conflicts[:2])
    return "done", note
