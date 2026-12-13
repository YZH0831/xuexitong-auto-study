"""Independent acceptance criteria for durable state and private output."""
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import logging
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from cxlab.answers import QuestionBank
from cxlab.logutil import setup_logging
from cxlab.report import Report
from defects import require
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


def test_mapping_round_trip(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text('{"previous":"A"}', encoding="utf-8")
    bank = bank_for(path)
    assert bank.size == 1
    bank.record("added", "B", "single")
    bank.save_pool()
    require(stems(path) == {"previous", "added"}, "legacy entries were dropped")


@pytest.mark.parametrize("damaged", [False, True])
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


def test_controlled_writer_interleaving(tmp_path):
    path = tmp_path / "pool.json"
    a, b = bank_for(path), bank_for(path)
    a.record("first", "A", "single")
    b.record("second", "B", "single")
    original = os.replace

    # Independent writer: a synchronous nested save cannot wait for its own outer lock.
    jobs = []
    def interleave(source, target):
        if not jobs:
            with patch.object(os, "replace", original):
                jobs.append(worker.submit(b.save_pool))
                try:
                    jobs[0].result(timeout=0.4)
                except FutureTimeout:
                    pass  # The second writer should be waiting on the lock.
        original(source, target)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with patch.object(os, "replace", side_effect=interleave) as switch:
            a.save_pool()
        jobs[0].result(timeout=5)
    assert switch.called and path.exists()
    require(stems(path) == {"first", "second"}, f"surviving keys: {stems(path)}")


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


def test_mask_final_exception_output(tmp_path, capsys):
    path = tmp_path / "fixture.log"
    logger = logging.getLogger("cxlab")
    handlers, level, propagate = list(logger.handlers), logger.level, logger.propagate
    logger.handlers.clear()
    marker = "SYNTHETIC_VALUE"
    try:
        setup_logging(tmp_path, logfile=path)
        logger.warning("password=%s", marker)
        assert marker not in path.read_text(encoding="utf-8")
        try:
            raise ValueError(f"password={marker}\nAuthorization: Bearer {marker}\n"
                             "Cookie: " f"session={marker}\napi_key={marker}\n"
                             f"token={marker}\ndpapi:{marker}")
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
        logger.propagate = propagate


@pytest.mark.parametrize("raw", ["null", '{"questions":false}', '[{"stem":"only"}]'])
def test_damaged_shapes_preserve_original(tmp_path, raw):
    path = tmp_path / "pool.json"
    path.write_text(raw, encoding="utf-8")
    bank = bank_for(path)
    bank.record("new", "A")
    with pytest.raises(ValueError):
        bank.save_pool()
    assert path.read_text(encoding="utf-8") == raw


def test_failed_snapshot_replace_keeps_last_and_retries(tmp_path):
    report = Report(tmp_path, "sample", Mock())
    report.add("one", "sample", "done")
    before = report.progress_path.read_bytes()
    with patch("os.replace", side_effect=PermissionError("busy")):
        report.add("two", "sample", "manual")
    assert report.progress_path.read_bytes() == before
    report.add("three", "sample", "failed")
    assert len(json.loads(report.progress_path.read_text(encoding="utf-8"))["rows"]) == 3
    assert not list(tmp_path.glob("*.tmp"))


def test_save_failure_leaves_snapshot(tmp_path):
    report = Report(tmp_path, "sample", Mock())
    report.add("one", "sample", "done")
    with patch("os.replace", side_effect=PermissionError("busy")), pytest.raises(PermissionError):
        report.write()
    assert report.progress_path.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_stale_removal_preserves_newer_replacement(tmp_path):
    path = tmp_path / "pool.json"
    path.write_text('[{"stem":"one","answer":"A","source":"online"}]', encoding="utf8")
    a, b = bank_for(path), bank_for(path)
    assert a.forget("one")
    b.record("one", "B", source="quiz_result")
    b.save_pool()
    a.save_pool()
    assert stems(path) == {"one"}


def test_failed_session_save_preserves_old_bytes(tmp_path):
    from cxlab.browser import BrowserSession
    from types import SimpleNamespace
    obj = BrowserSession.__new__(BrowserSession)
    obj.cfg = SimpleNamespace(state_dir=tmp_path)
    obj.context, obj.log = Mock(), Mock()
    obj.context.storage_state.return_value = {"cookies": [], "origins": []}
    obj.state_file.write_text('{"previous":true}', encoding="utf-8")
    with patch("os.replace", side_effect=PermissionError("busy")), pytest.raises(PermissionError):
        obj.save_state()
    assert json.loads(obj.state_file.read_text(encoding="utf-8")) == {"previous": True}
    obj.save_state()
    assert json.loads(obj.state_file.read_text(encoding="utf-8")) == {"cookies": [], "origins": []}


def test_backup_inline_nested_multiline_and_comments():
    import yaml
    from cxlab.backup import scrub_backup
    text = ("account: {password: SYNTH_PASS, phone: 'SYNTH_PHONE'}\n"
            "quiz:\n  llm:\n    api_key: |\n      SYNTH_KEY\n"
            "  tiku:\n    providers:\n    - token: 'SYNTH_TOKEN' # sample\n"
            "label: keep\n")
    cleaned = scrub_backup(text)
    assert "SYNTH_" not in cleaned and "# sample" in cleaned
    assert yaml.safe_load(cleaned)["label"] == "keep"


def test_gui_without_yaml_scrubs_or_refuses_ambiguous_syntax(monkeypatch):
    import sys
    from cxlab.backup import scrub_backup
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert "MARK" not in scrub_backup('quiz:\n  api_key: "MARK" # note\n')
    with pytest.raises(ValueError):
        scrub_backup("quiz: {api_key: MARK}")
    with pytest.raises(ValueError):
        scrub_backup("token: first\n  continuation")


def test_backup_failure_prevents_main_write(tmp_path):
    path = tmp_path / "config.yaml"
    original = 'quiz:\n  llm:\n    api_key: "fixture"\n'
    path.write_text(original, encoding="utf-8")
    with patch("os.replace", side_effect=PermissionError("busy")), pytest.raises(PermissionError):
        tiku_gui.save_tiku(False, [], path)
    assert path.read_text(encoding="utf-8") == original
