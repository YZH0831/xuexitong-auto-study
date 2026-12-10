# -*- coding: utf-8 -*-
"""弹题三级答题链路的集成测试：本地题库 → 联网搜题 → 大模型。

验证重点是**顺序与额度节约**，以及「答出来必须沉淀进题库」：
- 题库命中时绝不能再联网（否则白烧额度）
- 联网答出后要入库，下次同一题直接命中
- 联网失败才轮到大模型，答出后同样入库
- 全都答不出时如实返回 None，不编造、不污染题库
- 弹题默认只做单源搜索（popup_online_mode=single），cross / off 行为正确

不依赖 config.yaml、不联网、不真调大模型（全部注入假对象），
所以 CI 的干净环境里也能跑。

用法：.venv\\Scripts\\python.exe tests/test_popup_solver_chain.py
"""
import copy
import logging
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cxlab.answers import QuestionBank  # noqa: E402
from cxlab.config import DEFAULTS, Config  # noqa: E402
from cxlab.video import build_popup_solver  # noqa: E402

PASS = FAIL = 0
STEM = "实验室安全中，下列哪种做法是正确的？"
OPTS = [{"letter": "A", "text": "直接用手拿试剂"},
        {"letter": "B", "text": "佩戴防护手套"}]


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[OK]   {name} {extra}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {extra}")


class FakeOnline:
    """假联网搜题：记录单源 / 双源各被调用了几次。"""

    def __init__(self, answer=None, agree=False, enabled=True):
        self.enabled = enabled
        self.answer = answer
        self.agree = agree
        self.search_calls = 0
        self.cross_calls = 0

    def search(self, context, stem, options, qtype=""):
        self.search_calls += 1
        return self.answer

    def search_cross(self, context, stem, options, qtype=""):
        self.cross_calls += 1
        return {"answer": self.answer, "agree": self.agree, "source": "online"}


class FakeLLM:
    """假大模型：记录调用次数，**不真发 API 请求**（测试不该烧额度）。"""

    def __init__(self, answer=None):
        self.answer = answer
        self.calls = 0

    def solve(self, stem, options, qtype="single"):
        self.calls += 1
        if self.answer is None:
            return None, 0.0, "模型未给出可用答案"
        return self.answer, 0.85, "假模型作答"


class FakeSession:
    def __init__(self, online=None, bank=None):
        self.online = online
        self.bank = bank
        self.context = None


def make_cfg(**video):
    """从内置默认值构造配置（不读 config.yaml：CI 上没有这个文件）。"""
    return Config(copy.deepcopy(DEFAULTS) | {"video": dict(DEFAULTS["video"], **video)})


def make_bank():
    d = Path(tempfile.mkdtemp())
    return QuestionBank(d / "a.json", d / "p.json", logging.getLogger("b"))


def main():
    logging.basicConfig(level=logging.ERROR, format="%(message)s")
    log = logging.getLogger("t")
    cfg = make_cfg()
    no_llm = FakeLLM(None)     # 显式注入「答不出」的假模型：保证任何用例都不会真发请求

    # 1) 题库已有答案 → 不该联网
    bank = make_bank()
    bank.record(STEM, "B", "single", source="cross_checked")
    online = FakeOnline(answer="A", agree=True)
    solver, desc = build_popup_solver(FakeSession(online, bank), cfg, log, llm=no_llm)
    ans, conf, _ = solver(STEM, OPTS, "single")
    check("题库命中返回正确答案", ans == "B", f"(ans={ans})")
    check("题库命中时没有联网", online.search_calls + online.cross_calls == 0,
          f"(联网调用 {online.search_calls + online.cross_calls} 次)")
    check("题库已验证答案置信度高", conf >= 0.9, f"(conf={conf})")
    check("描述里有本地题库", "本地题库" in desc, f"({desc})")

    # 2) 默认（single）：只做一次单源搜索，答出后入库，第二次同题直接命中
    bank2 = make_bank()
    online2 = FakeOnline(answer="B")
    solver2, desc2 = build_popup_solver(FakeSession(online2, bank2), cfg, log, llm=no_llm)
    ans2, conf2, why2 = solver2(STEM, OPTS, "single")
    check("默认 single：联网答出", ans2 == "B", f"(ans={ans2})")
    check("默认 single：只调单源搜索", online2.search_calls == 1 and online2.cross_calls == 0,
          f"(search={online2.search_calls} cross={online2.cross_calls})")
    check("单源结果置信度较低且如实标注", conf2 < 0.9 and "单源" in why2, f"(conf={conf2}, {why2})")
    hit = bank2.lookup(STEM)
    check("联网答案已沉淀进题库", hit is not None and hit.get("answer") == "B", f"(hit={hit})")
    solver2(STEM, OPTS, "single")
    check("第二次同题不再联网", online2.search_calls == 1, f"(联网调用 {online2.search_calls} 次)")
    check("描述里标注单源", "单源" in desc2, f"({desc2})")

    # 3) cross：走双源；一致才给高置信
    bank3 = make_bank()
    online3 = FakeOnline(answer="B", agree=True)
    solver3, desc3 = build_popup_solver(FakeSession(online3, bank3), make_cfg(popup_online_mode="cross"),
                                        log, llm=no_llm)
    ans3, conf3, _ = solver3(STEM, OPTS, "single")
    check("cross：走双源核对", ans3 == "B" and online3.cross_calls == 1 and online3.search_calls == 0,
          f"(search={online3.search_calls} cross={online3.cross_calls})")
    check("cross 双源一致 → 高置信", conf3 >= 0.9, f"(conf={conf3})")
    check("cross 结果入库为已验证", (bank3.lookup(STEM) or {}).get("verified") is True)
    check("描述里标注双源", "双源" in desc3, f"({desc3})")
    bank3b = make_bank()
    online3b = FakeOnline(answer="B", agree=False)
    solver3b, _ = build_popup_solver(FakeSession(online3b, bank3b), make_cfg(popup_online_mode="cross"),
                                     log, llm=no_llm)
    _, conf3b, _ = solver3b(STEM, OPTS, "single")
    check("cross 仅单源命中 → 置信度降低", conf3b < 0.9, f"(conf={conf3b})")

    # 4) off：完全不联网，直接大模型
    bank4 = make_bank()
    online4 = FakeOnline(answer="A")
    llm4 = FakeLLM("B")
    solver4, _ = build_popup_solver(FakeSession(online4, bank4), make_cfg(popup_online_mode="off"),
                                    log, llm=llm4)
    ans4, _, _ = solver4(STEM, OPTS, "single")
    check("off：不联网", online4.search_calls + online4.cross_calls == 0)
    check("off：直接由大模型答出", ans4 == "B" and llm4.calls == 1, f"(ans={ans4})")

    # 5) 非法的模式值 → 回退 single，不崩
    bank5 = make_bank()
    online5 = FakeOnline(answer="B")
    solver5, _ = build_popup_solver(FakeSession(online5, bank5), make_cfg(popup_online_mode="whatever"),
                                    log, llm=no_llm)
    solver5(STEM, OPTS, "single")
    check("非法模式值回退为 single", online5.search_calls == 1 and online5.cross_calls == 0)

    # 6) 联网答不出 → 大模型兜底并入库
    bank6 = make_bank()
    online6 = FakeOnline(answer=None)
    llm6 = FakeLLM("B")
    solver6, _ = build_popup_solver(FakeSession(online6, bank6), cfg, log, llm=llm6)
    ans6, _, why6 = solver6(STEM, OPTS, "single")
    check("联网无果 → 大模型兜底答出", ans6 == "B", f"(ans={ans6}, {why6})")
    check("大模型答案已入库", bank6.lookup(STEM) is not None)
    check("大模型只被调用 1 次", llm6.calls == 1, f"(calls={llm6.calls})")

    # 7) 联网与大模型都答不出 → 如实返回 None，且不污染题库
    bank7 = make_bank()
    solver7, _ = build_popup_solver(FakeSession(FakeOnline(answer=None), bank7), cfg, log, llm=no_llm)
    ans7, _, why7 = solver7(STEM, OPTS, "single")
    check("两级都无果 → 如实返回 None", ans7 is None, f"(ans={ans7}, {why7})")
    check("失败时不污染题库", bank7.lookup(STEM) is None)

    # 8) 联网关闭但题库有 → 仍能答题
    bank8 = make_bank()
    bank8.record(STEM, "A", "single", source="online")
    solver8, _ = build_popup_solver(FakeSession(FakeOnline(enabled=False), bank8), cfg, log, llm=no_llm)
    ans8, _, _ = solver8(STEM, OPTS, "single")
    check("联网关闭时题库仍可用", ans8 == "A", f"(ans={ans8})")

    # 9) 三级全都不可用 → 不构造答题器
    solver9, desc9 = build_popup_solver(FakeSession(None, None), cfg, log, llm=None)
    check("三级全不可用 → 返回 None", solver9 is None and desc9 == "")

    # 10) 配置残缺（只有 video 段）也能构造，不抛异常
    solver10, _ = build_popup_solver(FakeSession(FakeOnline(answer="B"), make_bank()),
                                     Config({"video": {}}), log, llm=no_llm)
    check("配置残缺时按默认值工作", solver10 is not None)

    print(f"\n通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
