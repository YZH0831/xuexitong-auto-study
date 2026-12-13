"""Build only temporary distributions with synthetic data and a local Git index."""
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from defects import require
from offline import ROOT, TESTS


ENTRY = {
    "cxlab/backup.py", "cxlab/persistence.py", "cxlab/__init__.py", "cxlab/run_activity.py",
    "cxlab/version.py", "main.py", "VERSION", "SetDeepSeekKey.bat", "SetTiku.bat",
    "run.bat", "run_dry.bat", "tools/set_key_gui.py", "tools/tiku_gui.py", "tools/doctor.py",
    *("cxlab/" + module + ".py" for module in (
        "answers browser config course document font_decoder homework humanize llm_answer "
        "local_repair login logutil online_answer popups quiz reasoning report runner secret tiku video"
    ).split()),
    "config.example.yaml", "requirements.txt", "tools/web_ui.py", "tools/web_ui.html",
    "tools/windows_console_window.py", "tools/create_desktop_shortcut.py", "setup.bat",
    "start.bat", "webui.bat", "data/font_map_table.json", "tools/check_secrets.py",
    "tools/package.py",
}


def run(root, *command, expected=0):
    env = os.environ.copy()
    if command[0] == sys.executable and env.get("CXLAB_TEST_COVERAGE") == "1":
        env.setdefault("COVERAGE_FILE", str(ROOT / ".coverage"))
        command = (sys.executable, "-m", "coverage", "run",
                   "--rcfile=" + str(TESTS / "worker.coveragerc"), *command[1:])
    result = subprocess.run(
        command, cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=40, stdin=subprocess.DEVNULL,
    )
    if expected is not None:
        assert result.returncode == expected, (result.stdout + result.stderr)[-1200:]
    return result.returncode


@pytest.fixture
def package_root(tmp_path):
    # Deliberately avoid copying the working tree or consulting the user's index.
    root = tmp_path / "project"
    for relative in sorted(ENTRY | {".gitignore"}):
        target = root / relative
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / relative, target)
    run(root, "git", "init", "-q")
    run(root, "git", "add", "--", ".")
    return root


def build(root):
    run(root, sys.executable, "tools/package.py")
    [archive] = (root / "dist").glob("*.zip")
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
        names = [Path(name) for name in z.namelist()]
        assert all(not n.is_absolute() and ".." not in n.parts for n in names)
        assert len({n.parts[0] for n in names}) == 1
        return {Path(*n.parts[1:]).as_posix() for n in names}


def test_zip_entries_and_private_exclusions(package_root):
    private = {"config.yaml", "config.yaml.bak", "config.yaml.webbak",
               "state/storage_state.json", "logs/run_fixture.log", "output/progress.json",
               "data/question_pool.json", "tools/untracked.txt"}
    for relative in private:
        path = package_root / relative
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    paths = build(package_root)
    assert ENTRY <= paths
    assert paths.isdisjoint(private)


def test_missing_required_module_fails(package_root):
    (package_root / "tools/windows_console_window.py").unlink()
    run(package_root, sys.executable, "tools/package.py", expected=2)


def test_untracked_answers_excluded(package_root):
    relative = "data/answers.json"
    (package_root / relative).write_text("[]", encoding="utf-8")
    run(package_root, "git", "check-ignore", "--no-index", relative)
    paths = build(package_root)
    assert ENTRY <= paths
    require(relative not in paths, "ignored answers entered ZIP")


@pytest.mark.parametrize("entry", ["tools/web_ui.html", "tools/web_ui.py", "webui.bat"])
def test_missing_console_entry(package_root, entry):
    (package_root / entry).unlink()
    rc = run(package_root, sys.executable, "tools/package.py", expected=None)
    assert rc in (0, 2)
    require(rc != 0, f"builder accepted missing {entry}")


def test_web_backup_ignored(package_root):
    rc = run(package_root, "git", "check-ignore", "--no-index", "config.yaml.webbak",
             expected=None)
    assert rc in (0, 1)
    require(rc == 0, "backup not ignored")


def test_plain_backup_is_detected(package_root):
    (package_root / "config.yaml.bak").write_text("api_key: synthetic\n", encoding="utf-8")
    run(package_root, sys.executable, "tools/check_secrets.py", expected=1)


@pytest.mark.parametrize("name", ["index.txt", "中文.txt"])
def test_staged_sensitive_field(package_root, name):
    path = package_root / name
    path.write_text("password: synthetic-fixture\n", encoding="utf-8")
    run(package_root, "git", "add", "--", name)
    run(package_root, sys.executable, "tools/check_secrets.py", expected=1)
    if name == "index.txt":
        path.write_text("clean\n", encoding="utf-8")
    rc = run(package_root, sys.executable, "tools/check_secrets.py", "--staged", expected=None)
    assert rc in (0, 1)
    require(rc == 1, "sensitive staged fixture passed")


def test_web_backup_scan_and_staged_inverse(package_root):
    path = package_root / "config.yaml.webbak"
    path.write_text("api_key: synthetic\n", encoding="utf-8")
    run(package_root, sys.executable, "tools/check_secrets.py", expected=1)
    path.unlink()
    name = "a file.txt"
    path = package_root / name
    path.write_text("clean\n", encoding="utf8")
    run(package_root, "git", "add", "--", name)
    path.write_text("password: synthetic-fixture\n", encoding="utf-8")
    run(package_root, sys.executable, "tools/check_secrets.py", "--staged")


def test_staged_private_file_is_rejected(package_root):
    name = "data/answers.json"
    (package_root / name).write_text("[]", encoding="utf-8")
    run(package_root, "git", "add", "-f", "--", name)
    run(package_root, sys.executable, "tools/check_secrets.py", "--staged", expected=1)


def test_repacking_does_not_collect_local_files(package_root, tmp_path):
    original = build(package_root)
    [archive] = (package_root / "dist").glob("*.zip")
    base = tmp_path / "unpacked"
    with zipfile.ZipFile(archive) as z:
        z.extractall(base)
    [copy] = base.iterdir()
    (copy / "tools/untracked.py").write_text("# private local scratch", encoding="utf-8")
    (copy / "data/answers.json").write_text("[]", encoding="utf-8")
    assert build(copy) == original


@pytest.mark.parametrize("missing", ["cxlab/runner.py", "tools/web_ui.html", "start.bat"])
def test_failed_package_does_not_overwrite_good_zip(package_root, missing):
    build(package_root)
    [archive] = (package_root / "dist").glob("*.zip")
    original = archive.read_bytes()
    (package_root / missing).unlink()
    run(package_root, sys.executable, "tools/package.py", expected=2)
    assert archive.read_bytes() == original


@pytest.mark.parametrize("relative", [
    "data/answers.json", "state/session.json", "docs/config.yaml.bak-1",
    "tools/.env.local", "tools/credentials.pem", "tools/tikuAdapter/private.db",
])
def test_forced_private_paths_fail_without_hook(package_root, relative):
    p = package_root / relative
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_text("{}", encoding="utf-8")
    run(package_root, "git", "add", "-f", "--", relative)
    run(package_root, sys.executable, "tools/check_secrets.py", expected=1)
    run(package_root, sys.executable, "tools/check_secrets.py", "--staged", expected=1)
    run(package_root, sys.executable, "tools/package.py", expected=1)
    assert not (package_root / "dist").exists()


@pytest.mark.parametrize("field", ["api_key", "access_token", "Authorization: Bearer", "Cookie"])
def test_index_content_checked_when_worktree_is_cleaned(package_root, field):
    path = package_root / "example.txt"
    value = "A" * 28
    prefix = field + (" " if "Bearer" in field else ": ")
    path.write_text(prefix + value, encoding="utf-8")
    run(package_root, "git", "add", "--", path.name)
    run(package_root, sys.executable, "tools/check_secrets.py", expected=1)
    path.write_text("clean", encoding="utf-8")
    run(package_root, sys.executable, "tools/check_secrets.py", "--staged", expected=1)
    if field == "api_key":
        run(package_root, sys.executable, "tools/check_secrets.py", "--tracked", expected=1)


def test_inventory_dynamic_xfail_returns_nonzero(tmp_path):
    # Exercise pytest's session exit code, not just the terminal statistics.
    root = tmp_path / "mini"
    tests = root / "tests"
    tests.mkdir(parents=True)
    for name in ("conftest.py", "offline.py", "inventory.py"):
        shutil.copyfile(TESTS / name, tests / name)
    shutil.copyfile(ROOT / "pytest.ini", root / "pytest.ini")
    (tests / "collection.txt").write_text("all tests/test_probe.py::test_status\n", encoding="utf-8")
    probe = tests / "test_probe.py"
    cmd = (sys.executable, "-m", "pytest", "-q", "--check-inventory")
    probe.write_text('import pytest\ndef test_status():\n    pytest.xfail("probe")\n', encoding="utf-8")
    run(root, *cmd, expected=1)
    probe.write_text("def test_status():\n    assert True\n", encoding="utf-8")
    run(root, *cmd)
