"""Create the Windows desktop shortcut for the local web console."""

import argparse
import base64
import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parent.parent
SHORTCUT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$desktop = $env:CXLAB_SHORTCUT_DESKTOP
if (-not $desktop) {
    $desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)
}
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw '找不到桌面文件夹。'
}
$path = Join-Path $desktop '学习通自动化助手.lnk'
$arguments = '"' + $env:CXLAB_SHORTCUT_UI + '" --desktop'
$shell = New-Object -ComObject WScript.Shell
$exists = Test-Path -LiteralPath $path
if ($exists) {
    $previous = $shell.CreateShortcut($path)
    if ($previous.TargetPath -eq $env:CXLAB_SHORTCUT_PYTHON -and
        $previous.Arguments -ceq $arguments -and
        $previous.WorkingDirectory -eq $env:CXLAB_SHORTCUT_ROOT) {
        Write-Output "桌面快捷方式已就绪：$path"
        exit 0
    }
    if ($env:CXLAB_SHORTCUT_REPLACE -ne '1') {
        throw '已存在指向其他位置的同名快捷方式。如需替换，请运行 setup.bat --replace-shortcut。'
    }
}
$temporary = Join-Path $desktop ('.cxlab-' + [Guid]::NewGuid().ToString('N') + '.lnk')
try {
    $shortcut = $shell.CreateShortcut($temporary)
    $shortcut.TargetPath = $env:CXLAB_SHORTCUT_PYTHON
    $shortcut.Arguments = $arguments
    $shortcut.WorkingDirectory = $env:CXLAB_SHORTCUT_ROOT
    $shortcut.Description = '打开学习通自动化助手的本地控制台'
    $shortcut.Save()
    if ($exists) {
        # File.Replace 需要指定备份路径。替换失败时保留备份以便恢复。
        $backup = "$temporary.previous"
        [IO.File]::Replace($temporary, $path, $backup)
        [IO.File]::Delete($backup)
    } else {
        [IO.File]::Move($temporary, $path)
    }
} finally {
    [IO.File]::Delete($temporary)
}
Write-Output "桌面快捷方式已就绪：$path"
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-dir", type=Path, help="指定快捷方式所在目录")
    parser.add_argument("--replace-existing", action="store_true", help="替换已有同名快捷方式")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("桌面快捷方式仅支持 Windows。")

    python = ROOT / ".venv/Scripts/pythonw.exe"
    web_ui = ROOT / "tools/web_ui.py"
    if not python.is_file():
        parser.error("找不到项目的 pythonw.exe，请先运行 setup.bat 修复环境。")
    if not web_ui.is_file():
        parser.error(f"找不到控制台程序：{web_ui}")

    env = {
        **os.environ,
        "CXLAB_SHORTCUT_DESKTOP": str(args.desktop_dir.resolve()) if args.desktop_dir else "",
        "CXLAB_SHORTCUT_ROOT": str(ROOT),
        "CXLAB_SHORTCUT_PYTHON": str(python),
        "CXLAB_SHORTCUT_UI": str(web_ui),
        "CXLAB_SHORTCUT_REPLACE": "1" if args.replace_existing else "0",
    }
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    encoded_script = base64.b64encode(SHORTCUT_SCRIPT.encode("utf-16-le")).decode("ascii")
    try:
        return subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Sta",
             "-EncodedCommand", encoded_script],
            env=env,
            timeout=60,
        ).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        parser.error(f"无法创建桌面快捷方式：{exc}")


if __name__ == "__main__":
    raise SystemExit(main())
