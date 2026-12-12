"""Tripwire self-tests exercise public operations inside the active guard."""
import os
import socket
import subprocess
import sys
import urllib.request

import pytest
from playwright.sync_api import sync_playwright

from offline import ForbiddenIO, ROOT


@pytest.mark.parametrize("attempt", [
    pytest.param(lambda: urllib.request.urlopen("https://fixture.invalid"), id="http"),
    pytest.param(lambda: socket.getaddrinfo("fixture.invalid", 443), id="dns"),
    pytest.param(lambda: socket.create_connection(("127.0.0.1", 9)), id="local-service"),
    pytest.param(sync_playwright, id="playwright"),
    pytest.param(lambda: subprocess.run([sys.executable, "-c", "pass"]), id="child"),
    pytest.param(lambda: (ROOT / "config.yaml").read_bytes(), id="config"),
    pytest.param(lambda: (ROOT / "data/answers.json").read_bytes(), id="private-bank"),
    pytest.param(lambda: (ROOT / "state/storage_state.json").read_bytes(), id="cookie"),
    pytest.param(lambda: (ROOT / "logs/guard-never-created").open("x"), id="write"),
])
def test_forbidden_operation(offline_case, attempt):
    assert not offline_case.violations
    with pytest.raises(ForbiddenIO) as exc:
        attempt()
    assert offline_case.violations == [str(exc.value)]
    offline_case.violations.clear()


def test_home_and_keys(tmp_path):
    assert os.environ["HOME"] == str(tmp_path)
    assert not any(name in os.environ for name in (
        "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "MOONSHOT_API_KEY", "CXLAB_LIVE",
        "HTTP_PROXY", "HTTPS_PROXY", "KEYGUI_CONFIG",
    ))
    synthetic = tmp_path / "config.yaml"
    synthetic.write_text("{}", encoding="utf-8")
    assert synthetic.read_text(encoding="utf-8") == "{}"
