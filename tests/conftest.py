"""Install offline defaults before collecting any product imports."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

from inventory import LEGACY, LIVE
from offline import Guard, clean_environment

collect_ignore = [name + ".py" for name in LEGACY + LIVE]


def pytest_configure(config):
    if not __debug__:
        raise pytest.UsageError("Offline assertions require an unoptimized Python interpreter")
    folder = tempfile.TemporaryDirectory(prefix="cx-offline-")
    previous = os.environ.copy(), tempfile.tempdir, sys.dont_write_bytecode
    clean_environment(Path(folder.name))
    guard = Guard(Path(folder.name))
    guard.install()
    config.offline_guard = guard

    def restore():
        guard.restore()
        os.environ.clear()
        os.environ.update(previous[0])
        tempfile.tempdir, sys.dont_write_bytecode = previous[1:]
        folder.cleanup()

    config.add_cleanup(restore)


@pytest.fixture(autouse=True)
def offline_case(request, tmp_path, monkeypatch):
    guard = request.config.offline_guard
    module = request.path.stem
    python = (Path(sys.executable).name.lower(), Path(sys._base_executable).name.lower())
    guard.children = {
        "test_legacy": python,
        "test_web_console_resilience": python,
        "test_console_polling": ("node", "node.exe"),
        "test_windows_launchers": ("python.exe", "cmd.exe", "powershell.exe"),
        "test_distribution": python + ("git", "git.exe"),
        "test_run_activity": python,
    }.get(module, ())
    guard.loopback = module == "test_web_console_resilience"
    guard.writable = tmp_path.resolve()
    # Tests must remain isolated even with an explicit pytest --basetemp outside TEMP.
    old_home = guard.home
    guard.home = guard.writable
    monkeypatch.chdir(tmp_path)
    for key in ("TMP", "TEMP", "TMPDIR", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA",
                "WORKBUDDY_RESOURCES_PATH"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    try:
        yield guard
    finally:
        guard.children = ()
        guard.loopback = False
        guard.writable = None
        guard.home = old_home
        if guard.violations:
            pytest.fail(f"Offline isolation breached: {guard.violations}")


def pytest_sessionfinish(session, exitstatus):
    if session.config.offline_guard.violations:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
