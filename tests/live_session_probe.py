"""Manual session integration only. Do not collect in pytest."""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cxlab.browser import BrowserSession
from cxlab.config import load_config


if __name__ == "__main__":
    cfg = load_config(str(ROOT / "config.yaml"))
    cfg.browser.headless = True
    session = BrowserSession(cfg, logging.getLogger(__name__))
    try:
        assert session.probe_session() in ("ok", "logged_out")
        assert session.probe_session(url="http://no-such-host-abcxyz.invalid/x",
                                     timeout_ms=8000) == "offline"
    finally:
        session.close()
