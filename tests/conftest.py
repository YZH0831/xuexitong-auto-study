"""Install offline defaults before collecting any product imports."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

from inventory import LEGACY, LIVE
from offline import Guard, clean_environment

# Shell COM needs the registered profile on a disposable GitHub Windows runner.
_HOSTED_SHELL_PROFILE = {
    key: os.environ[key] for key in ("USERPROFILE", "APPDATA", "LOCALAPPDATA")
    if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and key in os.environ
}


@pytest.fixture
def hosted_shell_profile():
    return _HOSTED_SHELL_PROFILE.copy()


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


def pytest_addoption(parser):
    parser.addoption("--check-inventory", action="store_true",
                     help="Require the exact offline inventory and reject unexpected skips")


def pytest_collection_finish(session):
    session.config.offline_count = len(session.items)
    if not session.config.getoption("--check-inventory"):
        return
    expected = {}
    for line in Path(__file__).with_name("collection.txt").read_text(encoding="utf-8").splitlines():
        target, node = line.split(" ", 1)
        if target not in ("all", "windows") or node in expected:
            raise pytest.UsageError(f"Invalid inventory row {line!r}")
        expected[node] = target
    actual = {item.nodeid for item in session.items}
    missing = expected.keys() - actual
    extra = actual - expected.keys()
    if not expected or missing or extra or len(actual) != len(session.items):
        raise pytest.UsageError(
            f"Offline inventory mismatch or duplicate. Missing={sorted(missing)} extra={sorted(extra)}"
        )
    for item in session.items:
        if item.get_closest_marker("xfail"):
            raise pytest.UsageError(f"Expected failure in required inventory: {item.nodeid}")
    session.config.allowed_skips = {
        node for node, target in expected.items() if target == "windows" and os.name != "nt"
    }


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if not item.config.getoption("--check-inventory") or not report.skipped:
        return
    if hasattr(report, "wasxfail") or item.nodeid not in item.config.allowed_skips:
        # pytest does not count failures carrying wasxfail towards the process exit code.
        if hasattr(report, "wasxfail"):
            del report.wasxfail
        report.outcome = "failed"
        report.longrepr = f"Unexpected skip for {item.nodeid} {report.longrepr}"


def pytest_terminal_summary(terminalreporter):
    stats = terminalreporter.stats
    counts = {k: len(stats.get(k, [])) for k in
              ("passed", "failed", "error", "skipped", "xfailed", "xpassed", "deselected")}
    count = getattr(terminalreporter.config, "offline_count", 0)
    terminalreporter.write_line(f"Offline selected={count} {counts}")
    terminalreporter.write_line(f"Outside offline suite ({len(LIVE)}): " + ", ".join(LIVE))
