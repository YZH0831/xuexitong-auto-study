"""One pytest item per standalone script until its assertions are migrated."""
import os
import subprocess
import sys

import pytest

from inventory import LEGACY
from offline import ROOT, TESTS


@pytest.mark.parametrize("name", LEGACY)
def test_script(name, tmp_path):
    if name == "test_key_backup_scrub" and sys.platform != "win32":
        pytest.skip("Windows DPAPI only")
    command = [sys.executable, "-B"]
    env = os.environ.copy()
    if os.environ.get("CXLAB_TEST_COVERAGE") == "1":
        env.setdefault("COVERAGE_FILE", str(ROOT / ".coverage"))
        command += ["-m", "coverage", "run", "--parallel-mode", "--branch",
                    "--rcfile=" + str(TESTS / "worker.coveragerc")]
    result = subprocess.run(
        command + [str(TESTS / "script_worker.py"), name],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", errors="replace", timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output[-4000:]
    assert "[SKIP]" not in output and "[FAIL]" not in output, output[-2000:]
    assert output.strip(), f"No checks reported by {name}"
