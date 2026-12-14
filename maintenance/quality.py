"""Local and CI preflight, run from a clean disposable source checkout."""
import argparse
import ast
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from maintenance.checks import HERE, assess, branch_metrics, read_pairs, require, verify_archive


def sample() -> dict:
    """Time only local status/log calls. No browser, child process or service."""
    from tools import web_ui as ui

    with tempfile.TemporaryDirectory() as folder:
        ui.ROOT = ui.LOGS = Path(folder)
        ui.CONSOLE_LOG = ui.LOGS / "console.log"
        ui.CONSOLE_LOG.write_bytes(b"fixture\n")
        log = ui.LOGS / "run_fixture.log"
        log.write_text("进度 3/4s (75%)\n" * 2000, encoding="utf-8")
        revision = ui.logs_payload(log, 260, "")["revision"]
        times = []
        for _ in range(300):
            start = time.perf_counter_ns()
            status = ui.status_payload()
            response = ui.logs_payload(ui.display_run_log(), 260, revision)
            times.append((time.perf_counter_ns() - start) / 1000)
            require(response.get("unchanged") and status["progress"]["pct"] == 75,
                    "Console polling contract failed")
        return {"rounds": len(times), "p50_us": round(statistics.median(times), 2),
                "p95_us": round(sorted(times)[284], 2), "cache_entries": len(ui.LOG_TAILS)}


def debt() -> dict:
    runner = ast.parse((ROOT / "cxlab/runner.py").read_text(encoding="utf-8"))
    return {fn.name: sum(isinstance(n, (ast.If, ast.IfExp)) for n in ast.walk(fn))
            for fn in ast.walk(runner) if isinstance(fn, ast.FunctionDef)
            and fn.name in ("_process_chapter", "_run_rounds")}


def run(folder: Path, release: bool, report: dict):
    require(not folder.is_relative_to(ROOT), "Use a new output directory outside the checkout")
    folder.mkdir(parents=True)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "COVERAGE_FILE": str(folder / ".coverage")}
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("COVERAGE_RCFILE", None)

    def step(name, *args, check=True):
        report["step"] = name
        print(f"--- {name}", flush=True)
        proc = subprocess.run([sys.executable, "-B", *args], env=env, cwd=ROOT, timeout=600)
        report["checks"][name] = proc.returncode
        if check:
            proc.check_returncode()
        return proc.returncode

    report["sha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                             encoding="ascii").strip()
    step("index", "tools/check_secrets.py", "--tracked")
    step("source", "tools/check_secrets.py")
    step("ruff", "-m", "ruff", "check", "--no-cache", ".")
    # The product targets Windows APIs, including DPAPI and the desktop mutex.
    step("mypy", "-m", "mypy", "--platform", "win32", "--cache-dir", str(folder / "types"))
    inventory = read_pairs(ROOT / "tests/collection.txt")
    history = read_pairs(HERE / "history.txt")
    require(set(history.values()) >= {f"F{i:02d}" for i in range(1, 16)}, "Missing issue mapping")
    xml = folder / "offline.xml"
    env["CXLAB_TEST_COVERAGE"] = "1"
    rc = step("pytest", "-m", "coverage", "run", "-m", "pytest", "-q", "--check-inventory",
              "--tb=short", f"--basetemp={folder / 'tmp'}", f"--junitxml={xml}", *(["--runxfail"] if release else []), check=False)
    report["step"] = "inventory"
    report["tests"] = assess(xml, inventory, history, windows=os.name == "nt")
    require(rc == 0 and report["tests"]["ok"], "Offline suite or execution inventory failed")
    step("combine", "-m", "coverage", "combine")
    data = folder / "coverage.json"
    step("coverage", "-m", "coverage", "json", "-o", str(data))
    step("branches", "tests/branch_report.py", str(data))
    report["branches"] = branch_metrics(data)
    report["runner_if_nodes"] = debt()
    report["step"] = "polling"
    report["polling"] = sample()
    step("package", "tools/package.py")
    report["step"] = "archive"
    [archive] = (ROOT / "dist").glob("*.zip")
    report["zip_entries"] = verify_archive(archive)
    report["step"] = "complete"
    report["ok"] = True


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="new evidence directory outside the checkout")
    mode.add_argument("--archive", type=Path, help="verify a built candidate without publishing")
    parser.add_argument("--release", action="store_true", help="include --runxfail in the full run")
    parser.add_argument("--tag", help="require a matching version for --archive")
    args = parser.parse_args()
    if args.archive:
        if args.release:
            parser.error("--release requires --out")
        print("Verified ZIP entries", verify_archive(args.archive, tag=args.tag))
        return 0
    if args.tag is not None:
        parser.error("--tag requires --archive")
    folder = args.out.resolve()
    if folder.exists() or folder.is_relative_to(ROOT):
        parser.error("--out must be a new directory outside the source checkout")
    report = {"ok": False, "checks": {}, "release": args.release,
              "system": platform.system(), "python": platform.python_version()}
    try:
        run(folder, args.release, report)
    finally:
        if folder.is_dir():
            text = json.dumps(report, indent=2)
            (folder / "quality.json").write_text(text + "\n", encoding="utf-8")
            print(text)
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
                    out.write("## Offline quality\n\n~~~json\n" + text + "\n~~~\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
