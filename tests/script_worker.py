"""Run a single reviewed legacy script in a fresh interpreter."""
import os
import runpy
import sys
from pathlib import Path

from inventory import LEGACY
from offline import Guard, TESTS, clean_environment


def main():
    name = sys.argv[1]
    if name not in LEGACY or not __debug__:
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
        runpy.run_path(str(TESTS / (name + ".py")), run_name="__main__")
    finally:
        if guard.violations:
            raise SystemExit(f"Forbidden test I/O: {guard.violations}")


if __name__ == "__main__":
    main()
