"""Independent comparisons against reviewed files, never a generated pass threshold."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from cxlab.version import __version__
from tools import check_secrets

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "maintenance"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_pairs(path):
    pairs = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        label, name = line.split(" ", 1)
        require(name and name not in pairs, "Invalid or duplicate registration")
        pairs[name] = label
    require(pairs, "Empty inventory")
    return pairs


def assess(xml: Path, inventory: dict, history: dict, *, windows: bool) -> dict:
    """Count executed cases independently, including missing and repeated reports."""
    require(inventory and set(inventory.values()) <= {"all", "windows"}, "Invalid inventory")
    require(history.keys() <= inventory.keys(), "Unregistered historical contract")
    results = {}
    counts = Counter()
    for case in ElementTree.parse(xml).iter("testcase"):
        module, *classes = case.attrib["classname"].removeprefix("tests.").split(".")
        node = "::".join([f"tests/{module}.py", *classes, case.attrib["name"]])
        if node in results:
            counts["duplicate"] += 1
        skip = case.find("skipped")
        if case.find("error") is not None:
            state = "error"
        elif case.find("failure") is not None:
            state = "failed"
        elif skip is not None:
            if skip.get("type") == "pytest.xfail":
                state = "xfail"
            elif windows or inventory.get(node) != "windows":
                state = "unexpected_skip"
            else:
                state = "skipped"
        else:
            state = "passed"
        results[node] = state
        counts[state] += 1
    counts["missing"] = len(inventory.keys() - results.keys())
    counts["extra"] = len(results.keys() - inventory.keys())
    by_issue = {}
    for node, issue in history.items():
        group = by_issue.setdefault(issue, {"passed": 0, "required": 0})
        group["required"] += 1
        group["passed"] += int(results.get(node) == "passed")
    keys = ("passed", "failed", "error", "skipped", "unexpected_skip", "xfail",
            "missing", "extra", "duplicate")
    return {
        **{key: counts[key] for key in keys}, "expected": len(inventory), "history": by_issue,
        "ok": not any(counts[key] for key in keys if key not in ("passed", "skipped"))
        and all(v["passed"] == v["required"] for v in by_issue.values()),
    }


def branch_metrics(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    files = {name.replace("\\", "/"): info for name, info in data["files"].items()}
    required = {p.relative_to(ROOT).as_posix()
                for part in ("tools", "cxlab") for p in (ROOT / part).glob("*.py")}
    require(data["meta"]["branch_coverage"] and required <= files.keys(), "Coverage missing modules")
    result = {}
    for name, summary in [("total", data["totals"])] + [
        (file, files[file]["summary"]) for file in ("cxlab/runner.py", "tools/web_ui.py")
    ]:
        require(0 < summary["covered_branches"] <= summary["num_branches"], "No branch evidence")
        result[name] = [summary["covered_branches"], summary["num_branches"]]
    return result


def verify_archive(archive: Path, *, tag: str | None = None) -> int:
    """Check the actual candidate against a list separate from the builder."""
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    require(version == __version__ and (tag is None or tag == "v" + version), "Version mismatch")
    top = f"chaoxing-auto-study-v{version}"
    manifest = "DISTRIBUTION-FILES.txt"
    entries = (HERE / "distribution.txt").read_text(encoding="utf-8").splitlines()
    require(entries and len(entries) == len({e.casefold() for e in entries}), "Bad distribution list")
    for rel in entries:
        path = PurePosixPath(rel)
        require(path.as_posix() == rel and not path.is_absolute() and ".." not in path.parts
                and "\\" not in rel and ":" not in rel and not check_secrets.private_path(rel),
                "Unsafe distribution path")
    expected = {f"{top}/{rel}" for rel in [*entries, manifest]}
    with zipfile.ZipFile(archive) as z, tempfile.TemporaryDirectory() as folder:
        require(len(z.infolist()) == len(expected) and set(z.namelist()) == expected,
                "Missing, duplicate or unexpected ZIP member")
        for item in z.infolist():
            require(not stat.S_ISLNK(item.external_attr >> 16), "Link in archive")
            rel = item.filename[len(top) + 1:]
            if rel == manifest:
                listed = z.read(item).decode("utf-8").splitlines()
                require(sorted(listed) == sorted(entries), "Incorrect repack manifest")
                continue
            src = ROOT / rel
            require(src.resolve() == src and src.is_file(), "Missing or redirected input")
            content = z.read(item)
            if rel == "VERSION":
                require(content == (version + "\n").encode(), "Invalid version file")
            else:
                require(content == src.read_bytes(), f"ZIP content mismatch for {rel}")
            if src.suffix.lower() not in check_secrets.SKIP_SUFFIX:
                require(not check_secrets.scan_text(rel, content.decode("utf-8", errors="ignore")),
                        "Suspected secret inside ZIP")
        # Every member was read (including its CRC) before extracting any file.
        z.extractall(folder)
        cwd = Path(folder) / top
        code = ("import cxlab, tools.web_ui, tools.windows_console_window, "
                "tools.create_desktop_shortcut; print(cxlab.__version__)")
        env = {**os.environ, "PYTHONPATH": "", "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1"}
        for args in (["-c", code], ["main.py", "--version"], ["main.py", "--help"]):
            value = subprocess.check_output([sys.executable, "-B", *args], cwd=cwd,
                                            env=env, timeout=30, encoding="utf-8")
            if args[0] == "-c":
                require(value.strip() == version, "Archive import mismatch")
            elif args[-1] == "--version":
                require("v" + version in value, "CLI version mismatch")
            else:
                require("--dry-run" in value and "--config" in value, "CLI options missing")
    return len(expected)

