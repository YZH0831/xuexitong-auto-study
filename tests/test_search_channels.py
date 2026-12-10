# -*- coding: utf-8 -*-
"""验证联网搜题的两条取页通道：HTTP 直取（主）与独立小窗（退路）。

- 离线部分（任何环境都跑）：HTML→文本、限流页判定、额度计算、默认配置项齐全。
- 联网/浏览器部分（能跑才跑）：真的去取一次搜索页。取不到不算失败——CI 的机房 IP
  常被搜索引擎弹验证码、Linux 上也没有 Edge；这属于环境不可用，标 SKIP。
  在开发机上它是一次真实的端到端验证。

为什么要测退路：HTTP 直取是主路径，一旦网络环境变化取不到内容，全靠小窗兜底；
如果这条路是坏的，搜题会静默失效。

用法：.venv\\Scripts\\python.exe tests/test_search_channels.py
"""
import copy
import logging
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cxlab.config import DEFAULTS, Config  # noqa: E402
from cxlab.online_answer import OnlineAnswer, ENGINES  # noqa: E402

PASS = FAIL = SKIPPED = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


def skip(name, why=""):
    global SKIPPED
    SKIPPED += 1
    print(f"[SKIP] {name} {why}")


def try_fetch(getter):
    """跑一次真实取页；环境不可用（异常/空页/验证码页）返回 (None, 原因)，不算失败。"""
    try:
        text = getter()
    except Exception as exc:  # noqa: BLE001
        return None, f"（{type(exc).__name__}: {str(exc)[:60]}）"
    if not text:
        return None, "（搜索引擎返回空页）"
    if OnlineAnswer._looks_blocked(text):
        return None, "（搜索引擎对当前 IP 弹了验证码页）"
    return text, ""


def main():
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    # 不读 config.yaml（CI 上没有）：直接用内置默认值
    cfg = Config(copy.deepcopy(DEFAULTS))
    o = OnlineAnswer(cfg, logging.getLogger("ch"))

    # ---------- 离线：HTML → 文本 ----------
    html = ("<html><head><script>var a=1;</script><style>x{}</style></head>"
            "<body><div>正确答案：A</div><p>解析&nbsp;内容</p></body></html>")
    text = OnlineAnswer._html_to_text(html)
    check("HTML 转文本去掉 script/style", "var a" not in text and "x{}" not in text, f"({text!r})")
    check("HTML 转文本还原实体", "解析 内容" in text)
    check("验证码页会被识别为限流", OnlineAnswer._looks_blocked(
        "搜狗搜索 返回首页>> IP：1.2.3.4 此验证码用于确认这些请求不是自动程序发出的 验证码："))
    check("正常结果页不会被误判", not OnlineAnswer._looks_blocked(
        "实验室安全 正确答案 - 搜索 " + "相关结果内容" * 40))

    # ---------- 离线：额度 ----------
    check("初始剩余额度 = 上限", o.remaining() == o.max_searches)
    o.count = o.max_searches - 3
    check("额度计算正确", o.remaining() == 3)
    o.count = o.max_searches
    ok, _ = o.can_search()
    check("用尽后不可再搜", ok is False)
    o.count = 0

    # ---------- 离线：默认配置项齐全 ----------
    osc = DEFAULTS["quiz"]["online_search"]
    check("默认开启后台 HTTP 直取", osc.get("background_fetch") is True and o.background is True)
    check("默认保留额度已配置", osc.get("quota_reserve", 0) > 0, f"(reserve={o.reserve})")
    check("退路小窗尺寸已配置", o.win_w > 0 and o.win_h > 0, f"({o.win_w}x{o.win_h})")
    check("弹题默认单源搜索", DEFAULTS["video"].get("popup_online_mode") == "single")

    # ---------- 离线：没开过小窗时 close() 是空操作 ----------
    o.close()
    check("未开小窗时 close() 安全", o._win_ctx is None)

    # ---------- 联网：HTTP 直取 ----------
    url = ENGINES["bing"].format(q=urllib.parse.quote("实验室安全 正确答案"))
    http_text, why = try_fetch(lambda: o._http_fetch(None, url))
    if http_text is None:
        skip("HTTP 直取拿到正文", why)
    else:
        check("HTTP 直取拿到正文", len(http_text) > 300, f"({len(http_text)} 字)")

    # ---------- 联网 + 浏览器：独立小窗退路 ----------
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001
        print(f"[SKIP] 小窗通道（无法导入 playwright：{exc}）")
        print(f"\n通过 {PASS} / 跳过 {SKIPPED} / 失败 {FAIL}")
        return 0 if FAIL == 0 else 1

    with sync_playwright() as p:
        browser = None
        for ch in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(channel=ch, headless=True)
                break
            except Exception:  # noqa: BLE001
                continue
        if browser is None:
            skip("小窗退路", "（本机没有 Edge/Chrome，CI 的 Linux 上属正常）")
        else:
            ctx = browser.new_context()
            o._win_parent = ctx
            win_text, why = try_fetch(lambda: o._window_fetch(url))
            if win_text is None:
                skip("小窗退路拿到正文", why)
            else:
                check("小窗退路拿到正文", len(win_text) > 300, f"({len(win_text)} 字)")
            # 小窗必须用独立 context，不能污染主学习页的 context
            check("小窗用了独立 context",
                  o._win_ctx is not None and o._win_ctx is not ctx,
                  f"(win_ctx={'已创建' if o._win_ctx is not None else '未创建'})")
            o.close()
            check("close() 后小窗 context 已释放", o._win_ctx is None)
            o.close()
            check("重复 close() 安全", o._win_ctx is None)
            browser.close()

    print(f"\n通过 {PASS} / 跳过 {SKIPPED} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
