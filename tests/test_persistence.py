"""Independent acceptance criteria for durable state and private output."""
import json
import logging
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from cxlab.answers import QuestionBank
from cxlab.logutil import setup_logging
from cxlab.report import Report
from defects import known, require
from tools import tiku_gui, web_ui


def bank_for(path):
    return QuestionBank(str(path.with_name("answers.json")), str(path), Mock())


def stems(path):
    return {r["stem"] for r in json.loads(path.read_text(encoding="utf-8"))}


def test_replace_failure_keeps_original_and_retryable_changes(tmp_path):
    path = tmp_path / "pool.json"
    bank = bank_for(path)
    bank.record("old", "A", "single")
    bank.save_pool()
    before = path.read_bytes()
    bank.record("new", "B", "single")
    with patch("os.replace", side_effect=PermissionError("busy")):
        with pytest.raises(PermissionError, match="busy"):
            bank.save_pool()
    assert path.read_bytes() == before
    bank.save_pool()
    assert stems(path) == {"old", "new"}


@known("F06", "preserve supported mapping records on save")
def test_mapping_round_trip(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text('{"previous":"A"}', encoding="utf-8")
    bank = bank_for(path)
    assert bank.size == 1
    bank.record("added", "B", "single")
    bank.save_pool()
    require(stems(path) == {"previous", "added"}, "legacy entries were dropped")


@pytest.mark.parametrize("damaged", [False, True])
@known("F06", "do not replace an unreadable pool with partial data")
def test_unreadable_pool_preserves_bytes(tmp_path, damaged):
    path = tmp_path / "pool.json"
    before = b"{" if damaged else b'[{"stem":"previous","answer":"A"}]'
    path.write_bytes(before)
    bank = bank_for(path)
    bank.record("new", "B", "single")
    try:
        if damaged:
            bank.save_pool()
        else:
            with patch.object(Path, "read_text", side_effect=OSError("read fault")):
                bank.save_pool()
    except (OSError, ValueError):
        pass
    require(path.read_bytes() == before, "unreadable input overwritten")


@known("F06", "writers must not replace each other's temporary files")
def test_controlled_writer_interleaving(tmp_path):
    path = tmp_path / "pool.json"
    a, b = bank_for(path), bank_for(path)
    a.record("first", "A", "single")
    b.record("second", "B", "single")
    original = os.replace

    def interleave(source, target):
        with patch.object(os, "replace", original):
            b.save_pool()
        original(source, target)

    with patch.object(os, "replace", side_effect=interleave) as switch:
        try:
            a.save_pool()
        except FileNotFoundError:
            pass
    assert switch.called and path.exists()
    require(stems(path) == {"first", "second"}, f"surviving keys: {stems(path)}")


@known("F08", "snapshot failure must be observable")
def test_snapshot_failure(tmp_path):
    log = Mock()
    report = Report(tmp_path, "test", log)
    with patch.object(Path, "write_text", side_effect=OSError("fixture full")) as write:
        try:
            report.add("group", "title", "failed")
        except OSError:
            return
    assert write.called and report.counts()["failed"] == 1
    require(log.warning.called or log.error.called or log.exception.called,
            "failed snapshot had no diagnostic")


@pytest.mark.parametrize("kind", ["snapshot", "final"])
@known("F08", "independent runs must retain their own reports")
def test_same_second_reports(tmp_path, kind):
    a, b = [Report(tmp_path, name, Mock()) for name in ("a", "b")]
    b.start = a.start
    a.add("group", "first", "done")
    b.add("group", "second", "failed")
    first = a.write()
    if kind == "snapshot":
        require(b.progress_path.exists(), "finishing A removed B's active snapshot")
        assert json.loads(b.progress_path.read_text(encoding="utf-8"))["course"] == "b"
    else:
        second = b.write()
        require(set(first).isdisjoint(second), "same-second Markdown / JSON overwrite")
        assert json.loads(first[1].read_text(encoding="utf-8"))["course"] == "a"


@pytest.mark.parametrize("entry", ["web", "tiku"])
@known("F09", "legacy plaintext must not survive in a backup")
def test_backup_removes_sensitive_marker(tmp_path, monkeypatch, entry):
    config = tmp_path / "config.yaml"
    marker = "SYNTHETIC_VALUE"
    config.write_text(f"quiz:\n  llm:\n    api_key: {marker}\n", encoding="utf-8")
    if entry == "tiku":
        tiku_gui.save_tiku(False, [], config)
        backup = tmp_path / "config.yaml.bak"
    else:
        monkeypatch.setattr(web_ui, "ROOT", tmp_path)
        monkeypatch.setattr(web_ui, "CONFIG", config)
        request = web_ui.Handler.__new__(web_ui.Handler)
        request.path = "/api/config"
        request.headers = {"Host": "127.0.0.1"}
        request._body = lambda: {"text": "{}"}
        request._json = Mock()
        request.do_POST()
        assert request._json.call_args.args[0]["ok"] and config.read_bytes() == b"{}"
        backup = tmp_path / "config.yaml.webbak"
    assert backup.exists()
    require(marker not in backup.read_text(encoding="utf-8"), "sensitive backup content")


@known("F09", "exception text must be redacted like normal messages")
def test_mask_final_exception_output(tmp_path, capsys):
    path = tmp_path / "fixture.log"
    logger = logging.getLogger("cxlab")
    handlers, level = list(logger.handlers), logger.level
    marker = "SYNTHETIC_VALUE"
    try:
        setup_logging(tmp_path, logfile=path)
        logger.warning("password=%s", marker)
        assert marker not in path.read_text(encoding="utf-8")
        try:
            raise ValueError("password=" + marker)
        except ValueError:
            logger.exception("fixture")
        console = capsys.readouterr().out
        contents = path.read_text(encoding="utf-8")
        assert "fixture" in contents
        require(marker not in console and marker not in contents, "unmasked exception")
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)
