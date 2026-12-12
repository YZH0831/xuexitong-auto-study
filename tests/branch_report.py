"""Show branch-only fractions separately from coverage.py's combined percentage."""
import json
import sys
from pathlib import Path


def show(name, summary):
    hits = summary["covered_branches"]
    count = summary["num_branches"]
    if count:
        print(f"{name:36} {hits:4}/{count:4}  {hits / count:6.1%}")


if __name__ == "__main__":
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "coverage.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not data["meta"]["branch_coverage"] or not data["totals"]["num_branches"]:
        raise SystemExit("Missing branch measurements")
    for filename, info in sorted(data["files"].items()):
        show(filename, info["summary"])
    show("TOTAL BRANCHES", data["totals"])
