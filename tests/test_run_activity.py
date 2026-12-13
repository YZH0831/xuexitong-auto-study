"""Use private lock names and short-lived helper processes."""
import os
import subprocess
import sys
import uuid
from unittest.mock import Mock

import pytest

from cxlab import run_activity
from defects import require
from offline import ROOT
from tools import autopilot, web_ui


def test_registered_run_releases_even_on_interrupt(tmp_path):
    logfile = tmp_path / "run_fixture.log"
    with pytest.raises(KeyboardInterrupt):
        with run_activity.register_run(tmp_path, logfile):
            [registered] = run_activity.active_runs(tmp_path)
            assert registered.pid == os.getpid() and registered.log == logfile
            raise KeyboardInterrupt()
    assert not run_activity.active_runs(tmp_path)
    assert not list((tmp_path / "state/active_runs").iterdir())


def test_file_lock_excludes_second_process(tmp_path):
    script = (
        "from cxlab.run_activity import _try_lock; import sys\n"
        "with open(sys.argv[1], 'r+b', buffering=0) as f: print(int(_try_lock(f)))"
    )
    path = tmp_path / "lock"
    path.write_bytes(b"x")

    def claim():
        return subprocess.check_output(
            [sys.executable, "-B", "-c", script, str(path)], cwd=ROOT, timeout=10
        ).strip()

    with path.open("r+b", buffering=0) as handle:
        assert run_activity._try_lock(handle)
        assert claim() == b"0"
    assert claim() == b"1"


@pytest.mark.skipif(os.name != "nt", reason="Windows named mutex only")
def test_actual_console_mutex_excludes_competitor(monkeypatch):
    import ctypes
    name = "Local\\Offline_" + uuid.uuid4().hex
    monkeypatch.setattr(web_ui, "_MUTEX_NAME", name)
    monkeypatch.setattr(web_ui, "_MUTEX_HANDLE", None)

    def claim():
        script = ("from tools import web_ui as ui; import sys; ui._MUTEX_NAME=sys.argv[1]; "
                  "print(int(ui.acquire_instance_mutex()))")
        return subprocess.check_output(
            [sys.executable, "-B", "-c", script, name], cwd=ROOT, timeout=10
        ).strip()

    assert web_ui.acquire_instance_mutex() and web_ui._MUTEX_HANDLE
    try:
        assert claim() == b"0"
    finally:
        assert ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(web_ui._MUTEX_HANDLE))
    assert claim() == b"1"


def test_discard_abandoned_incomplete_record(tmp_path):
    path = tmp_path / "state/active_runs/partial.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\0")
    assert not run_activity.active_runs(tmp_path)
    require(not path.exists(), "abandoned run record remains")


def test_watcher_checks_exit_status(tmp_path, monkeypatch):
    (tmp_path / "run_fixture.log").write_text("登录失败\n运行结束\n", encoding="utf-8")
    monkeypatch.setattr(autopilot, "LOG_DIR", tmp_path)
    monkeypatch.setattr(autopilot, "STOP_FILE", tmp_path / "stop")
    monkeypatch.setattr(sys, "argv", ["autopilot", "--max-restarts", "0", "--delay", "0"])
    child = Mock(return_value=1)
    popup = Mock()
    monkeypatch.setattr(autopilot.subprocess, "call", child)
    monkeypatch.setattr(autopilot, "popup", popup)
    rc = autopilot.main()
    assert child.called
    require(rc != 0 and "任务完成" not in str(popup.call_args_list), "child=1 reported complete")


@pytest.mark.parametrize("code", [2, 130])
def test_supervisors_obey_stop(tmp_path, monkeypatch, code):
    from tools import keepalive
    import ctypes
    monkeypatch.setattr(sys, "argv", ["autopilot", "--max-restarts", "0"])
    monkeypatch.setattr(autopilot, "LOG_DIR", tmp_path)
    monkeypatch.setattr(autopilot, "STOP_FILE", tmp_path / "stop")
    popup = Mock()
    monkeypatch.setattr(autopilot, "popup", popup)
    def run(*args, **kwargs):
        (tmp_path / "run_fixture.log").write_text("运行结束", encoding="utf-8")
        return code
    monkeypatch.setattr(autopilot.subprocess, "call", run)
    assert autopilot.main() == code
    assert "任务完成" not in str(popup.call_args_list)
    monkeypatch.setattr(keepalive, "STOP_FILE", tmp_path / "stop")
    monkeypatch.setattr(keepalive, "PY", ROOT / "main.py")
    monkeypatch.setattr(keepalive, "single_instance", lambda: True)
    monkeypatch.setattr(keepalive, "log", Mock())
    monkeypatch.setattr(keepalive, "session_broken", lambda *_: False)
    monkeypatch.setattr(ctypes, "windll", Mock(), raising=False)
    child = Mock()
    child.poll.return_value = code
    monkeypatch.setattr(keepalive.subprocess, "Popen", Mock(return_value=child))
    wait = Mock(return_value=True)
    monkeypatch.setattr(keepalive, "wait_until", wait)
    assert keepalive.main() == code
    wait.assert_not_called()


def test_locked_incomplete_record_is_kept(tmp_path):
    path = tmp_path / "state/active_runs/partial.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\0")
    with path.open("r+b", buffering=0) as f:
        assert run_activity._try_lock(f)
        assert not run_activity.active_runs(tmp_path)
        assert path.exists()


@pytest.mark.parametrize("code, outcome, complete", [
    (1, "failed", False), (0, "cancelled", False), (0, "review", False), (0, "finished", True),
])
def test_watcher_requires_fresh_matching_success(tmp_path, monkeypatch, code, outcome, complete):
    monkeypatch.setattr(sys, "argv", ["autopilot", "--max-restarts", "0"])
    monkeypatch.setattr(autopilot, "LOG_DIR", tmp_path)
    monkeypatch.setattr(autopilot, "STOP_FILE", tmp_path / "stop")
    def run(*args, **kwargs):
        (tmp_path / "run_new.log").write_text(
            f"平台进度：已完成任务点 2/2\n运行结束 exit_code={code} outcome={outcome}\n", encoding="utf8")
        return code
    popup = Mock()
    monkeypatch.setattr(autopilot.subprocess, "call", run)
    monkeypatch.setattr(autopilot, "popup", popup)
    assert autopilot.main() == code
    assert ("任务完成" in str(popup.call_args_list)) == complete


def test_two_process_pool_saves_merge(tmp_path):
    import json
    script = """
from cxlab.answers import QuestionBank
from pathlib import Path
import logging, sys
base = Path(sys.argv[1])
bank = QuestionBank(base/'answers.json', base/'pool.json', logging.getLogger())
bank.record(sys.argv[2], 'A')
print('ready', flush=True)
input()
bank.save_pool()
"""
    children = []
    try:
        for name in ("first", "second"):
            child = subprocess.Popen([sys.executable, "-B", "-c", script, str(tmp_path), name],
                                     cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            children.append(child)
            assert child.stdout.readline().strip() == b"ready"
        for child in children:
            child.stdin.write(b"save\n")
            child.stdin.flush()
        for child in children:
            assert child.wait(timeout=10) == 0
        saved = json.loads((tmp_path / "pool.json").read_text(encoding="utf-8"))
        assert {x["stem"] for x in saved} == {"first", "second"}
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            child.stdin.close()
            child.stdout.close()


@pytest.mark.parametrize("code", [None, 0, 2, 130])
def test_managed_status_is_one_observation(tmp_path, monkeypatch, code):
    log = tmp_path / "run_old.log"
    log.write_text("进度 3/4s (75%)", encoding="utf-8")
    process = Mock(pid=4321)
    process.poll.side_effect = [code, AssertionError("polled twice")]
    for name, value in dict(ROOT=tmp_path, LOGS=tmp_path, PROC=process, PROC_CMD="dry",
                            PROC_START=42.5, SERVER=None, LOG_SELECTION=(None, 0.0, None)).items():
        monkeypatch.setattr(web_ui, name, value)
    alive = code is None
    assert web_ui.status_payload() == {
        "running": alive, "pid": 4321 if alive else None,
        "cmd": "dry" if alive else "", "label": "试运行" if alive else "",
        "started": 42.5 if alive else 0.0, "last_rc": code,
        "external": False, "version": web_ui.version(), "port": 0,
        "log_file": "" if alive else log.name, "log_mtime": 0 if alive else log.stat().st_mtime,
        "progress": ({"cur": 0, "total": 0, "pct": 0} if alive
                     else {"cur": 3, "total": 4, "pct": 75}),
    }


def test_process_poll_failure_releases_state_lock(monkeypatch):
    process = Mock()
    process.poll.side_effect = OSError("fixture")
    monkeypatch.setattr(web_ui, "PROC", process)
    with pytest.raises(OSError, match="fixture"):
        web_ui.status_payload()
    assert not web_ui.LOCK.locked()
