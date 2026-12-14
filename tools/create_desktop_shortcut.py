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
# Use the wide Shell Link API for both the .lnk filename and its contents.
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
class ShellLink {}

[ComImport, Guid("000214F9-0000-0000-C000-000000000046"),
 InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IShellLinkW {
    void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, IntPtr data, uint flags);
    void GetIDList(out IntPtr list);
    void SetIDList(IntPtr list);
    void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
    void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
    void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder dir, int size);
    void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string dir);
    void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder args, int size);
    void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
    void GetHotkey(out short key);
    void SetHotkey(short key);
    void GetShowCmd(out int cmd);
    void SetShowCmd(int cmd);
    void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, out int index);
    void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
    void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
    void Resolve(IntPtr window, uint flags);
    void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
}

public static class DesktopLink {
    public static bool Matches(string file, string target, string args, string root) {
        var link = (IShellLinkW)new ShellLink();
        try {
            ((IPersistFile)link).Load(file, 0);
            var value = new StringBuilder(32768);
            link.GetPath(value, value.Capacity, IntPtr.Zero, 4); // SLGP_RAWPATH
            if (!String.Equals(value.ToString(), target, StringComparison.OrdinalIgnoreCase)) return false;
            link.GetArguments(value.Clear(), value.Capacity);
            if (value.ToString() != args) return false;
            link.GetWorkingDirectory(value.Clear(), value.Capacity);
            return String.Equals(value.ToString(), root, StringComparison.OrdinalIgnoreCase);
        } finally { Marshal.ReleaseComObject(link); }
    }
    public static void Create(string file, string target, string args, string root) {
        var link = (IShellLinkW)new ShellLink();
        try {
            link.SetPath(target);
            link.SetArguments(args);
            link.SetWorkingDirectory(root);
            link.SetDescription("打开学习通自动化助手的本地控制台");
            ((IPersistFile)link).Save(file, true);
        } finally { Marshal.ReleaseComObject(link); }
    }
}
'@
$exists = Test-Path -LiteralPath $path
if ($exists) {
    if ([DesktopLink]::Matches($path, $env:CXLAB_SHORTCUT_PYTHON, $arguments, $env:CXLAB_SHORTCUT_ROOT)) {
        Write-Output "桌面快捷方式已就绪：$path"
        exit 0
    }
    if ($env:CXLAB_SHORTCUT_REPLACE -ne '1') {
        throw '已存在指向其他位置的同名快捷方式。如需替换，请运行 setup.bat --replace-shortcut。'
    }
}
$temporary = Join-Path $desktop ('.cxlab-' + [Guid]::NewGuid().ToString('N') + '.lnk')
try {
    [DesktopLink]::Create($temporary, $env:CXLAB_SHORTCUT_PYTHON, $arguments, $env:CXLAB_SHORTCUT_ROOT)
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
