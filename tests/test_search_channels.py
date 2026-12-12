"""原有十二项离线检查，取页与释放行为另见 test_channels.py。"""
import copy
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cxlab.config import DEFAULTS, Config  # noqa: E402
from cxlab.online_answer import OnlineAnswer  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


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

    assert (PASS, FAIL) == (12, 0)


def test_offline_contracts():
    global PASS, FAIL
    PASS = FAIL = 0
    main()


if __name__ == "__main__":
    test_offline_contracts()
