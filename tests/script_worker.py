"""Run a single reviewed legacy script in a fresh interpreter."""
import os
import runpy
import sys
from pathlib import Path

# coverage run on Python 3.10 may omit the script directory from sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from inventory import LEGACY
from offline import Guard, ROOT, TESTS, clean_environment


def main():
    name = sys.argv[1]
    if (name not in LEGACY and name != "invalid_cli") or not __debug__:
        raise SystemExit("Unknown script or disabled assertions")
    home = Path.cwd()
    if home != Path(os.environ["TMP"]) or home == TESTS.parent:
        raise SystemExit("Expected temporary working directory")
    clean_environment(home)
    guard = Guard(home)
    guard.writable = home
    if name == "test_new_features":
        guard.children = (Path(sys.executable).name.lower(),)
    guard.install()
    try:
        if name == "invalid_cli":
            sys.path.insert(0, str(ROOT))
            sys.argv = [str(ROOT / "main.py"), *sys.argv[2:]]
            runpy.run_path(sys.argv[0], run_name="__main__")
        else:
            runpy.run_path(str(TESTS / (name + ".py")), run_name="__main__")
    finally:
        guard.restore()  # The measurement tool saves its own data after test execution.
        if guard.violations:
            raise SystemExit(f"Forbidden test I/O: {guard.violations}")


if __name__ == "__main__":
    main()
