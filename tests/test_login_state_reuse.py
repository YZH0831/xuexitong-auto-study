# -*- coding: utf-8 -*-
"""回归测试：网络抖动不能把已保存的登录态误判成失效、逼用户重新扫码。

用法：python tests/test_login_state_reuse.py
"""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cxlab.login as login_mod  # noqa: E402

log = logging.getLogger("test-login-state")
PASS, FAIL = 0, 0


def check(name, fn):
    global PASS, FAIL
    try:
        fn()
        PASS += 1
        print(f"  ✓ {name}")
    except Exception as exc:  # noqa: BLE001
        FAIL += 1
        print(f"  ✗ {name} — {type(exc).__name__}: {exc}")


class FakeSession:
    def __init__(self, has_state, script):
        self.has_state = has_state
        self.script = list(script)
        self.probes = 0

    def state_exists(self):
        return self.has_state

    def probe_session(self, *a, **k):
        self.probes += 1
        return self.script.pop(0) if self.script else "ok"


def run_case(has_state, script):
    calls = {"login": 0}
    orig_login, orig_sleep = login_mod.do_login, login_mod.time.sleep
    login_mod.do_login = lambda *a, **k: calls.__setitem__("login", calls["login"] + 1) or True
    login_mod.time.sleep = lambda *_: None
    sess = FakeSession(has_state, script)
    try:
        ok = login_mod.ensure_login(sess, object(), log)
    finally:
        login_mod.do_login, login_mod.time.sleep = orig_login, orig_sleep
    return ok, calls["login"], sess.probes


def t_ok_reuses():
    ok, logins, probes = run_case(True, ["ok"])
    assert ok and logins == 0 and probes == 1, (ok, logins, probes)


def t_logged_out_relings():
    ok, logins, probes = run_case(True, ["logged_out"])
    assert ok and logins == 1 and probes == 1, (ok, logins, probes)


def t_offline_retries_then_reuses():
    ok, logins, probes = run_case(True, ["offline", "offline", "ok"])
    assert ok and logins == 0 and probes == 3, (ok, logins, probes)


def t_unknown_never_forces_qr():
    ok, logins, probes = run_case(True, ["unknown", "unknown", "unknown"])
    assert ok and logins == 0 and probes == 3, (ok, logins, probes)


def t_no_state_logs_in_directly():
    ok, logins, probes = run_case(False, ["ok"])
    assert ok and logins == 1 and probes == 0, (ok, logins, probes)


print("[登录态复用 · 回归测试]")
check("探测 ok 直接复用", t_ok_reuses)
check("明确掉线才重新登录", t_logged_out_relings)
check("断网重试后恢复则复用", t_offline_retries_then_reuses)
check("探测不确定也不强制扫码", t_unknown_never_forces_qr)
check("没有登录态才直接登录", t_no_state_logs_in_directly)

print("\n" + "=" * 60)
print(f"结果：{PASS}/{PASS + FAIL} 通过" + (f"，{FAIL} 失败" if FAIL else "，全绿 ✓"))
print("=" * 60)
raise SystemExit(1 if FAIL else 0)
