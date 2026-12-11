# -*- coding: utf-8 -*-
"""视频弹题作答链路的本地验证：用假 DOM 模拟超星弹题，验证「解析→点选项→提交」。

为什么需要它：真实弹题要登录态+播放到弹题点才能出现，线上验证成本高；
这里用与超星同构的 class 造一个页面，直接跑 solve_video_quiz，
确认候选选择器、答案字母映射、点击提交这条链路是通的。

用法：.venv\\Scripts\\python.exe tests/test_videoquiz_mock.py
"""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

from cxlab.video import (  # noqa: E402
    solve_video_quiz, _query_one, _QUIZ_ATTEMPTS, VIDEO_QUIZ_ROOT_CANDIDATES,
)

# 与超星播放器同构的弹题结构（class 名取自 uXueScript 实测）
MOCK_HTML = """
<!doctype html><html><body>
<div class="ans-videoquiz" style="display:block">
  <div class="tkItem">
    <div class="tkItem_title">实验室安全中，下列哪种做法是正确的？</div>
    <div class="ans-videoquiz-opt"><input type="radio" name="q1"><label>A 直接用手拿试剂</label></div>
    <div class="ans-videoquiz-opt"><input type="radio" name="q1"><label>B 佩戴防护手套</label></div>
    <div class="ans-videoquiz-opt"><input type="radio" name="q1"><label>C 穿拖鞋进实验室</label></div>
  </div>
  <div id="videoquiz-submit">提交</div>
  <div id="videoquiz-continue">继续学习</div>
</div>
<div id="result">未提交</div>
<script>
  document.getElementById('videoquiz-submit').addEventListener('click', () => {
    const picked = [...document.querySelectorAll('.ans-videoquiz-opt input')]
      .map((el, i) => el.checked ? String.fromCharCode(65 + i) : null).filter(Boolean);
    document.getElementById('result').textContent = '已提交:' + picked.join('');
    // 真实平台提交后弹层会消失；这里照做，否则「提交后弹层未消失」校验会误判
    document.querySelector('.ans-videoquiz').style.display = 'none';
  });
</script>
</body></html>
"""

# 变体：class 写法不同的另一种播放器版本，验证候选选择器能兜住
VARIANT_HTML = MOCK_HTML.replace("ans-videoquiz-opt", "videoquiz-opt-item") \
                         .replace("tkItem_title", "topic-title") \
                         .replace('class="tkItem"', 'class="tk_item"')

PASS = FAIL = 0

# 卡住的弹层：选项能选中、提交也能点，但弹层始终不消失（平台没受理）。
# 用来验证「提交后弹层未消失 → 报失败」，而不是当成答对了继续播。
STUCK_HTML = MOCK_HTML.replace(
    "document.querySelector('.ans-videoquiz').style.display = 'none';", ""
)

# 纯 div 选项（没有 input）。分两种：
#  - DIV_MARKED：点击后 JS 给选项加 selected 类 —— 真实播放器常见，状态可观测。
#  - STUBBORN ：点了没有任何状态变化 —— 状态「无法观测」，不是「没选中」。
DIV_MARKED_HTML = """
<!doctype html><html><body>
<div class="ans-videoquiz" style="display:block">
  <div class="tkItem">
    <div class="tkItem_title">纯div选项点击后加selected类</div>
    <div class="ans-videoquiz-option">A 选项一</div>
    <div class="ans-videoquiz-option">B 选项二</div>
  </div>
  <div id="videoquiz-submit">提交</div>
</div>
<div id="result">未提交</div>
<script>
  document.querySelectorAll('.ans-videoquiz-option').forEach((el, i) => {
    el.addEventListener('click', () => {
      document.querySelectorAll('.ans-videoquiz-option').forEach(o => o.classList.remove('selected'));
      el.classList.add('selected');
    });
  });
  document.getElementById('videoquiz-submit').addEventListener('click', () => {
    const picked = [...document.querySelectorAll('.ans-videoquiz-option')]
      .map((el, i) => el.classList.contains('selected') ? String.fromCharCode(65 + i) : null)
      .filter(Boolean).join('');
    document.getElementById('result').textContent = '已提交:' + picked;
    document.querySelector('.ans-videoquiz').style.display = 'none';
  });
</script>
</body></html>
"""

# input 存在但被禁用：状态可观测（input.checked），却怎么点都选不中 → 必须拒绝提交。
DISABLED_HTML = MOCK_HTML.replace('<input type="radio" name="q1">',
                                  '<input type="radio" name="q1" disabled>')

STUBBORN_HTML = """
<!doctype html><html><body>
<div class="ans-videoquiz" style="display:block">
  <div class="tkItem">
    <div class="tkItem_title">选项点了不会有任何状态变化</div>
    <div class="ans-videoquiz-opt">A 选项一</div>
    <div class="ans-videoquiz-opt">B 选项二</div>
  </div>
  <div id="videoquiz-submit">提交</div>
</div>
<div id="result">未提交</div>
<script>
  document.getElementById('videoquiz-submit').addEventListener('click', () => {
    document.getElementById('result').textContent = '已提交:';
    document.querySelector('.ans-videoquiz').style.display = 'none';
  });
</script>
</body></html>
"""


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


def run_case(page, html, answer, expect_picked, label):
    page.set_content(html)
    _QUIZ_ATTEMPTS.clear()      # 每个用例独立，不受「重复尝试上限」影响
    log = logging.getLogger("mock")
    seen = {}

    def solver(stem, options, qtype):
        seen["stem"] = stem
        seen["options"] = options
        seen["qtype"] = qtype
        return answer, 0.9, "mock"

    ok, detail = solve_video_quiz(page, log, solver, dump_dir=None)
    got = page.evaluate("() => document.getElementById('result').textContent")
    check(f"{label} 作答成功", ok, f"({detail})")
    check(f"{label} 选中了 {expect_picked}", got == f"已提交:{expect_picked}", f"实际={got}")
    return seen


def main():
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    with sync_playwright() as p:
        # 用本机已装的 Edge/Chrome（项目本身也走 channel），不依赖 playwright 自带 chromium
        browser = None
        for ch in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(channel=ch, headless=True)
                break
            except Exception:  # noqa: BLE001
                continue
        if browser is None:
            print("[SKIP] 本机没有可用的 Edge/Chrome，跳过（不影响主程序）")
            return 0
        page = browser.new_page()

        # 1) 标准结构 + 字母答案
        seen = run_case(page, MOCK_HTML, "B", "B", "标准结构/字母答案")
        check("题干解析正确", "实验室安全" in seen.get("stem", ""), seen.get("stem", "")[:24])
        check("选项数=3", len(seen.get("options", [])) == 3, str(len(seen.get("options", []))))
        check("题型=single", seen.get("qtype") == "single", str(seen.get("qtype")))

        # 2) 标准结构 + 联网返回的「选项正文」答案（应反查成字母）
        run_case(page, MOCK_HTML, "佩戴防护手套", "B", "标准结构/文本答案")

        # 3) class 写法不同的变体（验证候选选择器兜底）
        run_case(page, VARIANT_HTML, "B", "B", "变体class/候选选择器")

        # 4) 答不出 → 必须返回 False 且不误点
        page.set_content(MOCK_HTML)
        _QUIZ_ATTEMPTS.clear()
        log = logging.getLogger("mock")
        ok, detail = solve_video_quiz(page, log, lambda *a: (None, 0.0, "无"), dump_dir=None)
        got = page.evaluate("() => document.getElementById('result').textContent")
        check("答不出时不提交", (not ok) and got == "未提交", f"ok={ok} 页面={got}")

        for unresolved in ("AB", "Cabinet"):
            page.set_content(MOCK_HTML)
            _QUIZ_ATTEMPTS.clear()
            ok, detail = solve_video_quiz(page, log, lambda *a: (unresolved, 0.9, "mock"))
            got = page.evaluate("() => document.getElementById('result').textContent")
            check(f"无唯一选项时不提交：{unresolved}", not ok and got == "未提交", detail)

        # 5a) 纯 div 选项、点击后加 selected 类 → 可观测，正常选中并提交
        page.set_content(DIV_MARKED_HTML)
        _QUIZ_ATTEMPTS.clear()
        ok, detail = solve_video_quiz(page, log, lambda *a: ("B", 0.9, "mock"), dump_dir=None)
        got = page.evaluate("() => document.getElementById('result').textContent")
        check("纯div+selected类 → 选中并提交 B", ok and got == "已提交:B", f"ok={ok} 页面={got} {detail}")

        # 5b) 纯 div 选项、点了没有任何状态变化 → 状态「无法观测」。
        #     不能当成没选中而拒答（那会让这类弹题全部转人工），按点击成功处理——
        #     与「防交白卷」改动之前的行为一致。
        page.set_content(STUBBORN_HTML)
        _QUIZ_ATTEMPTS.clear()
        ok, detail = solve_video_quiz(page, log, lambda *a: ("B", 0.9, "mock"), dump_dir=None)
        got = page.evaluate("() => document.getElementById('result').textContent")
        check("状态无法观测 → 不因看不见而拒答", ok, f"ok={ok} {detail}")

        # 5c) input 存在但被禁用：可观测、却怎么点都选不中 → 必须拒绝提交
        page.set_content(DISABLED_HTML)
        _QUIZ_ATTEMPTS.clear()
        ok, detail = solve_video_quiz(page, log, lambda *a: ("B", 0.9, "mock"), dump_dir=None)
        got = page.evaluate("() => document.getElementById('result').textContent")
        check("可观测且选不中 → 拒绝提交不交白卷", (not ok) and got == "未提交",
              f"ok={ok} 页面={got} {detail}")

        # 5d) 选中判定不能被子串 "on" 骗过："option" 这个词本身就含 on
        from cxlab.video import _option_selected
        page.set_content('<div id="o" class="ans-videoquiz-option">x</div>'
                         '<div id="s" class="ans-videoquiz-option selected">y</div>')
        plain = page.query_selector("#o")
        marked = page.query_selector("#s")
        check('class="…option" 不被误判为选中', _option_selected(plain) == (False, False),
              str(_option_selected(plain)))
        check('class 含 selected 判为已选中', _option_selected(marked) == (True, True),
              str(_option_selected(marked)))

        # 6) 同一题反复失败要封顶，不能把联网/大模型额度烧光
        page.set_content(MOCK_HTML)
        _QUIZ_ATTEMPTS.clear()
        calls = {"n": 0}

        def counting_solver(*a):
            calls["n"] += 1
            return None, 0.0, "无"

        for _ in range(4):
            solve_video_quiz(page, log, counting_solver, dump_dir=None)
        check("重复尝试有上限", calls["n"] <= 2, f"solver 被调用 {calls['n']} 次（应≤2）")

        # 7) 提交后弹层没消失 → 必须报失败，不能当成功
        page.set_content(STUCK_HTML)
        _QUIZ_ATTEMPTS.clear()
        ok, detail = solve_video_quiz(page, log, lambda *a: ("B", 0.9, "mock"), dump_dir=None)
        check("提交后弹层未消失→报失败", not ok, f"ok={ok} 详情={detail}")

        # 5) 根容器候选选择器能命中变体
        page.set_content(VARIANT_HTML)
        root, sel = _query_one(page, VIDEO_QUIZ_ROOT_CANDIDATES)
        check("变体能定位弹题容器", root is not None, f"选择器={sel}")

        browser.close()

    print(f"\n通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
