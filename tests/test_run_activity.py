"""Use private lock names and short-lived helper processes."""
import os
import subprocess
import sys
import uuid
from unittest.mock import Mock

import pytest

from cxlab import run_activity
from defects import known, require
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


@known("F15", "unlocked truncated run record is never reclaimed")
def test_discard_abandoned_incomplete_record(tmp_path):
    path = tmp_path / "state/active_runs/partial.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\0")
    assert not run_activity.active_runs(tmp_path)
    require(not path.exists(), "abandoned run record remains")


@known("F12", "a failure exit must not display completion")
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
