# -*- coding: utf-8 -*-
"""提交前密钥/隐私扫描：防止把 API Key、Cookie、手机号带进公开仓库。

用法：
    python tools/check_secrets.py            # 扫描所有将被提交的文件
    python tools/check_secrets.py --all      # 连 .gitignore 里的文件也扫（自测用）
    python tools/check_secrets.py --tracked  # 全部索引文件及其实际字节（CI）
    python tools/check_secrets.py --staged   # 只扫 git 暂存区（pre-commit 钩子用）

退出码：0 = 干净；1 = 发现疑似泄露（会列出 文件:行号 与隐藏标记）。

除了扫「将被提交的文件」，默认模式还会检查本地备份 config.yaml.bak、config.yaml.webbak 里有没有留下
明文 api_key（备份不需要密钥；它被 gitignore，普通扫描按设计是跳过它的）。

配合 `.githooks/pre-commit` 使用（`bash tools/install_hooks.sh` 一键安装）。
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent

# ---------- 规则 ----------
# 密钥：真实 DeepSeek/OpenAI Key 形如 sk-xxxxxxxxxxxxxxxx（长度较长）
KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
TOKEN_RES = [
    ("疑似凭据赋值", re.compile(
        r"""(?i)\b(?:api[_-]?key|access[_-]?token|token|secret[_-]?key)["']?\s*[:=]\s*"""
        r"""["']?[a-z0-9_./+=-]{16,}(?=["'\s,;#]|$)""")),
    ("疑似认证头", re.compile(
        r"""(?i)\b(?:proxy-)?authorization["']?\s*[:=]\s*["']?(?:basic|bearer)\s+\S{8,}""")),
    ("疑似 Cookie 头", re.compile(r"""(?i)\bcookie["']?\s*[:=]\s*["']?[^\s"']{12,}""")),
    ("疑似 API 密钥", KEY_RE),
    ("疑似 Cookie/会话", re.compile(r"\"(?:STUDENTCOOKIE|fid|_uid|uf|k8s-ed)\"\s*:\s*\"[^\"]{8,}\"")),
    ("疑似手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("疑似密码字段", re.compile(r"^\s*password\s*:\s*[\"']?[^\s\"'#]{4,}", re.M)),
]

# 这些文件/目录永远不需要扫描（要么被 gitignore，要么是二进制/第三方）
SKIP_DIRS = {".git", ".venv", "__pycache__", "logs", "output", "state", "dist", "build", "node_modules",
             ".mypy_cache", ".ruff_cache", ".pytest_cache"}
SKIP_FILES = {"config.yaml", "config.yaml.bak", "question_pool.json", "answers.json"}
SKIP_SUFFIX = {".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".whl", ".exe", ".dll",
               ".ttf", ".otf", ".woff", ".woff2", ".mp4", ".pdf"}

# 扫描到也不拦的文件（自检代码里本来就有假 Key）
ALLOW_LIST = {
    "data/font_map_table.json",   # 开源字形哈希表，键都是数字哈希，会误报成手机号
}

# ---------- 本地私有文件的密钥形态检查 ----------
# config.yaml / config.yaml.bak 含密钥，被 gitignore，扫描器按设计跳过它们——
# 但这正是个盲区：明文 Key 落在备份里时，主文件已是密文、扫描也报「通过」。
# 实测踩坑：用 SetDeepSeekKey 加密迁移时，旧明文正好被备份进了 config.yaml.bak。
# 备份只是给「配置写坏了」兜底的，根本不需要带密钥，所以这里要求：
# 备份里的 api_key 只能是空值或 DPAPI 密文（dpapi:…），否则报错。
LOCAL_KEY_FILES = ("config.yaml.bak", "config.yaml.webbak")


def mask(s):
    """历史调用入口。扫描结果不再包含原值片段。"""
    return "***"


def private_path(rel: str) -> bool:
    path = PurePosixPath(rel.casefold())
    name = path.name
    return (
        any(part in {"state", "logs", "output", "tikuadapter", ".git", ".venv"}
            for part in path.parts[:-1])
        or name.startswith(("config.yaml", ".env.", "config.yml"))
        or name in {".env", "answers.json", "question_pool.json", "storage_state.json", "cookies"}
        or ".local." in name or ".bak-" in name
        or name.endswith((".bak", ".webbak", ".log", ".key", ".pem", ".dpapi", ".private"))
    )


def tracked_paths():
    result = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    for raw in result.stdout.split(b"\0"):
        if raw:
            yield ROOT / raw.decode("utf-8")


def iter_files(all_files=False, staged=False):
    if staged:
        # Never use display-quoted filenames or the current working tree.
        result = subprocess.run(
            ["git", "diff", "--cached", "--no-renames", "--name-only", "-z", "--diff-filter=ACMTU"],
            cwd=ROOT, capture_output=True, check=True,
        )
        for raw in result.stdout.split(b"\0"):
            if raw:
                yield ROOT / raw.decode("utf-8")
        return
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIX:
            continue
        if not all_files and p.name in SKIP_FILES:
            continue
        yield p


def scan_file(path, *, staged=False):
    rel = path.relative_to(ROOT).as_posix()
    if staged and private_path(rel):
        return [(rel, 0, "私人文件不得提交", "***")]
    if staged and path.suffix.lower() in SKIP_SUFFIX:
        return []
    if staged:
        data = subprocess.run(["git", "cat-file", "blob", ":" + rel], cwd=ROOT,
                              capture_output=True, check=True).stdout
        text = data.decode("utf-8", errors="ignore")
    elif path.is_symlink():
        return [(rel, 0, "不扫描链接指向的文件", "***")]
    else:
        text = path.read_text(encoding="utf-8", errors="ignore")
    return scan_text(rel, text)


def scan_text(rel: str, text: str):
    if rel in ALLOW_LIST:
        return []
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for label, rx in TOKEN_RES:
            for m in rx.finditer(line):
                got = m.group(0)
                hits.append((rel, lineno, label, mask(got)))
    return hits


def scan_local_key_files():
    """Check both recovery copies for credential fields without printing their values."""
    sys.path.insert(0, str(ROOT))
    from cxlab.backup import scrub_backup

    hits = []
    for name in LOCAL_KEY_FILES:
        path = ROOT / name
        if path.is_symlink():
            hits.append((name, 0, "备份文件是链接", "***"))
        elif path.is_file():
            text = path.read_text(encoding="utf-8")
            if scrub_backup(text) != text:
                hits.append((name, 0, "备份文件含明文凭据", "***"))
    return hits


def main():
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--tracked", action="store_true", help="检查全部 Git 索引路径和内容")
    mode.add_argument("--all", action="store_true", help="连被 gitignore 的文件也扫（自测）")
    mode.add_argument("--staged", action="store_true", help="只扫 git 暂存区（pre-commit 用）")
    args = ap.parse_args()

    hits, checked = [], 0
    try:
        if not (args.staged or args.tracked) and (ROOT / ".git").exists():
            for path in tracked_paths():
                rel = path.relative_to(ROOT).as_posix()
                if private_path(rel):
                    hits.append((rel, 0, "索引中有私人文件", "***"))
        paths = tracked_paths() if args.tracked else iter_files(all_files=args.all, staged=args.staged)
        for f in paths:
            checked += 1
            hits.extend(scan_file(f, staged=args.staged or args.tracked))
        if not (args.staged or args.tracked):
            hits.extend(scan_local_key_files())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"✘ 扫描未完成（{type(exc).__name__}），请检查文件、备份与 Git 索引")
        return 1

    if not hits:
        print(f"✔ 密钥扫描通过（检查了 {checked} 个文件，未发现密钥/Cookie/手机号）")
        return 0

    print("✘ 发现疑似敏感信息，已阻止提交：\n")
    for rel, lineno, label, masked in hits:
        print(f"  {rel}:{lineno}  [{label}]  {masked}")
    print("\n处理办法：")
    print("  1) 密钥/密码请放到 config.yaml（已被 .gitignore 排除），不要写进代码或文档；")
    print("  2) 如果确实要写示例，用占位符 sk-你的key；")
    print("  3) 误报可加到 tools/check_secrets.py 的 ALLOW_LIST；")
    print("  4) 请检查配置备份，妥善保留恢复所需的非敏感设置。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
