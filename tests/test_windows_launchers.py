import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import venv

import pytest


PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "Windows launcher integration")
class WindowsLauncherTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def use_hosted_shell_profile(self, hosted_shell_profile):
        self.hosted_shell_profile = hosted_shell_profile

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory(prefix="cx-")
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name) / "项目 (Windows)"
        self.root.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.python = self.root / ".venv/Scripts/python.exe"
        self.sitecustomize = self.root / ".venv/Lib/site-packages/sitecustomize.py"
        self.env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONNOUSERSITE="1")
        for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
            self.env.pop(key, None)

    def copy(self, filename):
        target = self.root / filename
        shutil.copyfile(PROJECT / filename, target)
        return target

    def install_python(self):
        venv.EnvBuilder(with_pip=False).create(self.python.parents[1])

    def run_batch(self, name, arguments, reply=b""):
        cmd = os.environ["COMSPEC"]
        return subprocess.run(
            f'"{cmd}" /d /s /c ""{self.root / name}" {arguments}"',
            cwd=self.root.parent, env=self.env, input=reply, capture_output=True, timeout=20,
        )

    def test_menu_uses_package_version_when_version_file_is_missing(self):
        self.copy("start.bat")
        self.install_python()
        (self.root / "cxlab").mkdir()
        self.copy("cxlab/__init__.py")
        self.copy("cxlab/version.py")
        result = self.run_batch("start.bat", "menu", reply=b"0\r\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"v" + (PROJECT / "VERSION").read_bytes().strip(), result.stdout)

    def test_webui_forwards_option_without_opening_a_browser(self):
        self.copy("start.bat")
        self.copy("webui.bat")
        self.install_python()
        (self.tools / "web_ui.py").write_text(
            "import sys\nprint(' '.join(sys.argv[1:]))\nraise SystemExit(7)\n",
            encoding="utf-8",
        )
        result = self.run_batch("start.bat", "webui --no-browser")
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn(b"--launch --no-browser", result.stdout)

    def test_setup_rejects_a_crashed_python_probe(self):
        self.copy("setup.bat")
        self.install_python()
        (self.root / "requirements.txt").touch()
        self.sitecustomize.write_text(
            """import os
from pathlib import Path
import sys

if "-c" in sys.orig_argv:
    os._exit(-1073741819)
Path("probe-accepted").touch()
os._exit(0)
""",
            encoding="utf-8",
        )
        self.env["PATH"] = str(self.root)
        self.env["ERRORLEVEL"] = "0"
        result = self.run_batch("setup.bat", "--no-pause")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.root / "probe-accepted").exists())

    def test_setup_retries_after_crashed_pip_and_stops_after_failed_retry(self):
        self.copy("setup.bat")
        self.install_python()
        (self.root / "requirements.txt").touch()
        self.sitecustomize.write_text(
            """import os
from pathlib import Path
import sys

args = sys.orig_argv[1:]
if "-m" in args:
    if "--version" in args:
        os._exit(0)
    with Path("pip-runs").open("a", encoding="utf-8") as log:
        log.write(args[-1] + "\\n")
    os._exit(-1073741819)
""",
            encoding="utf-8",
        )
        (self.tools / "doctor.py").write_text(
            "from pathlib import Path\nPath('doctor-ran').touch()\n",
            encoding="utf-8",
        )
        result = self.run_batch("setup.bat", "--no-pause")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            (self.root / "pip-runs").read_text(encoding="utf-8").splitlines(),
            ["https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple"],
        )
        self.assertFalse((self.root / "doctor-ran").exists())

    def test_setup_passes_explicit_shortcut_mode(self):
        self.copy("setup.bat")
        self.install_python()
        (self.tools / "create_desktop_shortcut.py").write_text(
            "import sys\nprint('SHORTCUT=' + ' '.join(sys.argv[1:]))\nraise SystemExit(7)\n",
            encoding="utf-8",
        )
        for switch, expected in (
            ("--shortcut", b"SHORTCUT=\r\n"),
            ("--replace-shortcut", b"SHORTCUT=--replace-existing\r\n"),
        ):
            with self.subTest(switch=switch):
                result = self.run_batch("setup.bat", switch)
                self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)

    def test_shortcut_replace(self):
        generator = self.copy("tools/create_desktop_shortcut.py")
        (self.tools / "web_ui.py").touch()
        self.install_python()
        desktop = self.root.parent / "测试桌面"
        desktop.mkdir()
        link = desktop / "学习通自动化助手.lnk"
        command = [str(self.python), str(generator), "--desktop-dir", str(desktop)]
        self.env.update(self.hosted_shell_profile)
        first = subprocess.run(command, env=self.env, capture_output=True, timeout=75)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(link.is_file())
        original = link.read_bytes()
        again = subprocess.run(command, env=self.env, capture_output=True, timeout=75)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(link.read_bytes(), original)

        second_root = self.root.parent / "moved project"
        shutil.copytree(self.root, second_root)
        second_python = second_root / ".venv/Scripts/python.exe"
        replacement = [
            str(second_python), str(second_root / "tools" / generator.name),
            "--desktop-dir", str(desktop),
        ]
        conflict = subprocess.run(replacement, env=self.env, capture_output=True, timeout=75)
        self.assertNotEqual(conflict.returncode, 0, conflict.stdout + conflict.stderr)
        self.assertEqual(link.read_bytes(), original)
        replaced = subprocess.run(
            [*replacement, "--replace-existing"], env=self.env, capture_output=True, timeout=75,
        )
        self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
        self.assertEqual(list(desktop.iterdir()), [link])

        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        inspect = r"""
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$entry = (New-Object -ComObject WScript.Shell).CreateShortcut($env:CXLAB_TEST_LINK)
[pscustomobject]@{target=$entry.TargetPath; args=$entry.Arguments; root=$entry.WorkingDirectory} |
    ConvertTo-Json -Compress
"""
        metadata = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", inspect],
            env={**self.env, "CXLAB_TEST_LINK": str(link)}, capture_output=True,
            encoding="utf-8", check=True, timeout=60,
        )
        info = json.loads(metadata.stdout)
        self.assertEqual(Path(info["target"]), second_root / ".venv/Scripts/pythonw.exe")
        self.assertEqual(info["args"], f'"{second_root / "tools/web_ui.py"}" --desktop')
        self.assertEqual(Path(info["root"]), second_root)


if __name__ == "__main__":
    unittest.main()
