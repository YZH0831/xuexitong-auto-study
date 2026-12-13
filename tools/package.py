# -*- coding: utf-8 -*-
"""打包可分发版本（zip）。

    python tools/package.py            # 生成 dist/chaoxing-auto-study-v<版本>.zip
    python tools/package.py --list      # 只看会打进去哪些文件

特点：
- 白名单打包：只收代码、示例配置、文档、脚本；`config.yaml`、`state/`、`logs/`、
  `output/`、题库等**私人数据一律不进包**；
- 打包前自动跑密钥扫描（tools/check_secrets.py），有疑似 Key/Cookie 直接终止；
- zip 内是单层目录 `chaoxing-auto-study-v<版本>/`，解压即用。
"""
import argparse
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


from tools import check_secrets

DIST = ROOT / "dist"
NAME = "chaoxing-auto-study"

# 目录白名单（整目录递归收）
INCLUDE_DIRS = ["cxlab", "tools", "tests", "docs", ".githooks", ".github"]
# 启动所需文件在工作区新增后也要能打包，避免把同目录的本地文件一起收进来。
REQUIRED_FILES = [
    "main.py", "requirements.txt", "config.example.yaml", "data/font_map_table.json",
    "tools/create_desktop_shortcut.py", "tools/windows_console_window.py", "VERSION",
    "tools/web_ui.py", "tools/web_ui.html", "tools/check_secrets.py", "tools/package.py",
    "tools/doctor.py", "tools/set_key_gui.py", "tools/tiku_gui.py",
    "setup.bat", "start.bat", "webui.bat", "SetDeepSeekKey.bat", "SetTiku.bat",
    "run.bat", "run_dry.bat",
] + ["cxlab/" + name + ".py" for name in (
    "__init__ answers backup browser config course document font_decoder homework humanize "
    "llm_answer local_repair login logutil online_answer persistence popups quiz reasoning "
    "report run_activity runner secret tiku version video"
).split()]
MANIFEST = "DISTRIBUTION-FILES.txt"
INCLUDE_FILES = REQUIRED_FILES + [
    "publish.bat", "setup.sh", "start.sh",
    "README.md", "CHANGELOG.md", "LICENSE", ".gitignore",
]
# 永远排除
EXCLUDE_NAMES = {"__pycache__", ".venv", ".git", "dist", "build", "node_modules"}
EXCLUDE_SUFFIX = {".pyc", ".pyo", ".log", ".zip", ".bak", ".err"}


def _allowed_paths():
    if (ROOT / ".git").exists():
        result = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                                capture_output=True, check=True, timeout=30)
        return set(result.stdout.decode("utf-8").split("\0"))
    manifest = ROOT / MANIFEST
    if manifest.is_file() and not manifest.is_symlink():
        return set(manifest.read_text(encoding="utf-8").splitlines())
    print("  ! 无 Git 或分发清单，只收显式列出的文件")
    return set(INCLUDE_FILES)


def _safe_file(path):
    return path.is_file() and not path.is_symlink() and path.resolve() == path


def collect():
    tracked = _allowed_paths()
    files = []
    for f in INCLUDE_FILES:
        p = ROOT / f
        if _safe_file(p):
            files.append(p)
        else:
            print(f"  ! 缺少 {f}（跳过）")
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.relative_to(ROOT).as_posix() not in tracked or not _safe_file(p):
                continue
            if check_secrets.private_path(p.relative_to(ROOT).as_posix()) or p.suffix.lower() == ".lock":
                continue
            if any(part in EXCLUDE_NAMES for part in p.parts):
                continue
            if p.suffix.lower() in EXCLUDE_SUFFIX:
                continue
            # 临时/调试文件（_foo.py、_脚本.sh）跳过，但 __init__.py / __main__.py 必须保留
            if p.name.startswith("_") and not p.name.startswith("__"):
                continue
            # 私人笔记（.gitignore 里的 *.local.md 等）：不进包，双保险
            if ".local." in p.name or p.suffix in {".local", ".private"}:
                continue
            files.append(p)
    return sorted(set(files))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只列出文件，不打包")
    args = ap.parse_args()

    missing = [name for name in REQUIRED_FILES
               if not _safe_file(ROOT / name) or not (ROOT / name).stat().st_size]
    if missing:
        print(f"✘ 缺少必需文件或文件为空 {missing}")
        return 2
    from cxlab.version import __version__
    print("① 密钥扫描 …")
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "check_secrets.py")],
                       cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace",
                       env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    print("   " + (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else "")
    if r.returncode != 0:
        print(r.stdout)
        print("✘ 扫描未通过，已终止打包。")
        return 1

    try:
        files = collect()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"✘ 无法确认分发清单 {type(exc).__name__}")
        return 2
    print(f"② 收集文件：{len(files)} 个")
    if args.list:
        for p in files:
            print("   ", p.relative_to(ROOT).as_posix())
        return 0

    DIST.mkdir(exist_ok=True)
    out = DIST / f"{NAME}-v{__version__}.zip"
    top = f"{NAME}-v{__version__}"
    entries = [p.relative_to(ROOT).as_posix() for p in files]
    with tempfile.NamedTemporaryFile(dir=DIST, suffix=".tmp", delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for path, rel in zip(files, entries):
                if rel == "VERSION":
                    z.writestr(f"{top}/{rel}", f"{__version__}\n")
                else:
                    z.write(path, f"{top}/{rel}")
            z.writestr(f"{top}/{MANIFEST}", "\n".join(entries) + "\n")
        with zipfile.ZipFile(pending) as z:
            names = set(z.namelist())
            total = sum(item.file_size for item in z.infolist())
            if z.testzip() or any(f"{top}/{name}" not in names for name in REQUIRED_FILES):
                print("✘ 分发包损坏或缺少必要文件")
                return 2
            expected = {f"{top}/{rel}" for rel in entries + [MANIFEST]}
            if names != expected or len(names) != len(z.infolist()):
                print("✘ 分发包条目与构建清单不一致或存在重名")
                return 2
            for item in z.infolist():
                rel = item.filename[len(top) + 1:]
                if check_secrets.private_path(rel) or "DEVLOG" in rel:
                    print("✘ 分发包含私人路径")
                    return 3
                if Path(rel).suffix.lower() not in check_secrets.SKIP_SUFFIX:
                    text = z.read(item).decode("utf-8", errors="ignore")
                    if check_secrets.scan_text(rel, text):
                        print("✘ 分发包含疑似敏感内容")
                        return 3
        pending.replace(out)
    finally:
        pending.unlink(missing_ok=True)

    print(f"③ 完成：{out}")
    print(f"   原始 {total/1024/1024:.1f} MB → 压缩后 {out.stat().st_size/1024/1024:.1f} MB")
    print(f"   解压后目录：{top}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
