"""手动实机取页检查。默认离线断言见 test_search_channels.py 和 test_channels.py。"""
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
