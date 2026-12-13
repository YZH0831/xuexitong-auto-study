"""State, stop, cancellation and resource ownership under injected failures."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from cxlab import browser, course, homework, quiz, runner
from cxlab.answers import QuestionBank
from cxlab.config import ConfigError, parse_config
from cxlab.popups import RiskControlStop
from cxlab.report import Report
from defects import require


@pytest.fixture
def app(tmp_path):
    cfg = parse_config("{}")
    cfg.output_dir = str(tmp_path / "out")
    cfg.state_dir = str(tmp_path / "state")
    cfg.quiz.answers_file = str(tmp_path / "answers.json")
    cfg.quiz.pool_file = str(tmp_path / "pool.json")
    args = SimpleNamespace(dry_run=False, only="", pick=False, select="", list_courses=False)
    return runner.Runner(cfg, logging.getLogger("audit"), args)


@pytest.mark.parametrize("scope", ["chapters", "task_center", "both"])
def test_dry_run_never_dispatches_work(app, scope, monkeypatch):
    app.cfg.course.scope = scope
    app.args.dry_run = True
    app.course = SimpleNamespace(url="")
    calls = []
    app.process_chapters = lambda: None  # scanner itself is outside this boundary
    app.process_task_center = lambda: calls.append("task_center")
    monkeypatch.setattr(homework, "run_homework", lambda *a: calls.append("homework"))
    app.process_one_course()
    require(not calls, f"dry-run dispatched {calls}")


@pytest.mark.parametrize("bad", ["course: []", "browser: false", "quiz: {on_unknown: typo}",
                                 "account: {login_method: password}", "course: {scope: other}"])
def test_reject_malformed_config(bad):
    with pytest.raises(ConfigError):
        parse_config(bad)


def test_reject_unknown_homework_mode():
    try:
        cfg = parse_config("homework: {mode: manuall}")
    except ConfigError:
        return
    require(cfg.homework.mode == "manual", "invalid mode reached automatic path")


@pytest.mark.parametrize("value", ["window_width: bad", "headless: 'false'"])
def test_browser_settings_checked_before_launch(value):
    try:
        cfg = parse_config("browser: {" + value + "}")
    except ConfigError:
        return
    require(cfg.browser.headless is False and type(cfg.browser.window_width) is int
            and cfg.browser.window_width > 0, "unsafe browser scalar accepted")


def test_quiz_stop_precedes_parsing(app, monkeypatch):
    popup = Mock()
    popup.tick.side_effect = RiskControlStop("fixture stop")
    parsed = []
    monkeypatch.setattr(quiz, "_wait", lambda *a: None)
    monkeypatch.setattr(quiz, "extract_questions", lambda *a: parsed.append(True) or [])
    monkeypatch.setattr(quiz, "_containers", lambda page: [])
    try:
        quiz.run_quiz(None, app.cfg, app.log, object(), popup, None)
    except RiskControlStop as exc:
        assert str(exc) == "fixture stop" and not parsed
        return
    require(False, f"stop was swallowed, entered parser={bool(parsed)}")


def prepare_chapter(app, monkeypatch, hint):
    app.report = Report(app.cfg.output_dir, "synthetic", app.log)
    app.session = Mock()
    app.humanizer = Mock()
    app._ensure_session = lambda *a: True
    app._try_local_repair = lambda *a: False
    app._open_chapter = lambda ch: (object(), object())
    app._process_attachment_cards = lambda *a: ("done", "local result", "video")
    app._refresh_platform_progress = lambda *a, **kw: None
    app._verify_chapter = lambda *a, **kw: hint
    monkeypatch.setattr(course, "card_jobs", lambda cards: [
        {"jobid": "fixture", "kind": "video", "passed": False}
    ])


@pytest.mark.parametrize("hint, outcome", [(0, "done"), (1, "failed")])
def test_verified_result_controls_report(app, monkeypatch, hint, outcome):
    prepare_chapter(app, monkeypatch, hint)
    result = app.process_chapter(course.Chapter("x", "sample", None, 1))
    assert result == outcome
    on_disk = json.loads(app.report.progress_path.read_text(encoding="utf-8"))
    assert on_disk["rows"][-1]["status"] == result
    assert ("sample" in app.done_this_run) == (result == "done")
    assert ("sample" in app.failed_this_run) == (result == "failed")


def test_unknown_is_never_reported_done(app, monkeypatch, caplog):
    prepare_chapter(app, monkeypatch, None)
    app.cfg.safety.retry_rounds = 0
    with caplog.at_level(logging.INFO, logger="audit"):
        app._run_rounds([course.Chapter("x", "sample", None, 1)])
    snapshot = json.loads(app.report.progress_path.read_text(encoding="utf-8"))
    outcomes = [r["status"] for r in snapshot["rows"]]
    assert outcomes
    require("done" not in outcomes and not app.done_this_run and "平台已登记" not in caplog.text,
            f"unknown reported as {outcomes}, completed={app.done_this_run}")


@pytest.fixture
def session(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(runner, "BrowserSession", lambda *a: fake)
    monkeypatch.setattr(runner.login_mod, "ensure_login", lambda *a: True)
    return fake


def test_retry_never_crosses_course(app, session, monkeypatch):
    a, b = (SimpleNamespace(name=name) for name in ("A", "B"))
    monkeypatch.setattr(course, "choose_courses", lambda *args: [a, b])
    monkeypatch.setattr(course, "enter_course", lambda session, card, *args: card)
    app.cfg.safety.retry_rounds = 1
    app._ensure_session = lambda *a: True
    app._try_local_repair = lambda *a: False
    app.process_one_course = lambda: app._run_rounds([
        course.Chapter(app.course.name, "item", None, 1)
    ])
    seen = []

    def visit(ch):
        seen.append((app.course.name, ch.id))
        if ch.id == "A":
            app.failed_chapters.append(ch)
            return "failed"
        ch.hint = 0
        return "done"

    app.process_chapter = visit
    with patch.object(runner.Humanizer, "scroll"), patch.object(runner.Humanizer, "task_interval"):
        assert app.run() == 0
    assert ("A", "A") in seen and ("B", "B") in seen
    require(("B", "A") not in seen, f"visits={seen}")


@pytest.mark.parametrize("reason, code", [("interrupt", 130), ("risk", 2),
                                          ("error", 1), ("cancel", None), ("login", 1)])
def test_run_exit_and_cleanup(app, session, monkeypatch, reason, code):
    app.cfg.safety.confirm_before_run = True
    app._confirm_plan = lambda *a: False
    select = Mock(return_value=[SimpleNamespace(name="fixture")])
    if reason == "login":
        monkeypatch.setattr(runner.login_mod, "ensure_login", lambda *a: False)
    elif reason != "cancel":
        select.side_effect = {"interrupt": KeyboardInterrupt(), "risk": RiskControlStop("stop"),
                              "error": ValueError("synthetic")}[reason]
    monkeypatch.setattr(course, "choose_courses", select)
    with patch.object(course, "enter_course") as enter:
        assert app.run() == code
        enter.assert_not_called()
    session.close.assert_called_once()
    assert not app.report.progress_path.exists()
    [final] = app.report.output_dir.glob("*.json")
    data = json.loads(final.read_text(encoding="utf-8"))
    assert data["exit_code"] == (code or 0)
    assert data["outcome"] == {"risk": "safety_stop", "cancel": "cancelled",
                               "interrupt": "interrupted"}.get(reason, "failed")
    rows = data["rows"]
    assert not any(row["status"] == "done" for row in rows)
    if reason == "cancel":
        assert any("取消" in row["note"] for row in rows)
    if reason == "risk":
        assert any(row["status"] == "manual" for row in rows)


@pytest.mark.parametrize("failure", ["pool", "report", "init"])
def test_cleanup_after_failure(app, session, monkeypatch, failure):
    monkeypatch.setattr(runner.login_mod, "ensure_login", lambda *a: False)
    target, attr = {"pool": (QuestionBank, "save_pool"), "report": (Report, "write"),
                    "init": (runner, "Humanizer")}[failure]
    fault = Mock(side_effect=OSError("fixture failure"))
    monkeypatch.setattr(target, attr, fault)
    with patch.object(runner.OnlineAnswer, "close") as close:
        try:
            rc = app.run()
        except OSError as exc:
            assert str(exc) == "fixture failure"
        else:
            assert rc == 1
        assert fault.called
        require(session.close.call_count == 1 and close.call_count == int(failure != "init"),
                f"{failure}: session={session.close.call_count}, online={close.call_count}")


def test_partial_browser_construction(app, monkeypatch):
    factory = Mock()
    driver = factory.return_value.start.return_value
    child = driver.chromium.launch.return_value
    child.new_context.side_effect = OSError("fixture context")
    monkeypatch.setattr(browser, "sync_playwright", factory)
    with pytest.raises(OSError, match="fixture context"):
        browser.BrowserSession(app.cfg, app.log)
    require(child.close.call_count == driver.stop.call_count == 1, "context startup leaked")


def test_close_remaining_resources():
    obj = browser.BrowserSession.__new__(browser.BrowserSession)
    obj.context, obj.browser, obj.pw, obj.save_state = Mock(), Mock(), Mock(), Mock()
    obj.context.close.side_effect = OSError("fixture close")
    obj.close()
    obj.context.close.assert_called_once()
    require(obj.browser.close.call_count == obj.pw.stop.call_count == 1, "driver not stopped")


@pytest.mark.parametrize("scope", ["chapters", "task_center", "both"])
def test_real_dispatch_keeps_selected_scope(app, scope, monkeypatch):
    app.cfg.course.scope = scope
    app.course = SimpleNamespace(url="")
    visited = []
    app.process_chapters = lambda: visited.append("chapters")
    app.process_task_center = lambda: visited.append("center")
    monkeypatch.setattr(homework, "run_homework", lambda *a: visited.append("homework"))
    app.process_one_course()
    assert visited == {"chapters": ["chapters", "homework"], "task_center": ["center"],
                       "both": ["chapters", "center", "homework"]}[scope]


@pytest.mark.parametrize("route", ["card", "preview", "center"])
def test_stop_reaches_run_and_prevents_next_course(app, session, monkeypatch, route):
    courses = [SimpleNamespace(name=name, url="") for name in ("A", "B")]
    monkeypatch.setattr(course, "choose_courses", lambda *a: courses)
    visited = []
    def enter(session, card, *args):
        visited.append(card.name)
        return card
    monkeypatch.setattr(course, "enter_course", enter)
    fault = Mock(side_effect=RiskControlStop("protective stop"))
    ch = course.Chapter("a", "sample", None, 1)
    if route == "preview":
        app.args.dry_run = True
        app._open_chapter = fault
        app.process_chapters = lambda: app._dry_run_chapters([ch])
    elif route == "card":
        app._handle_live = lambda *a, **kw: None
        app._placeholder_note = lambda cards: None
        app._ensure_session = lambda *a: True
        app._handle_quiz = fault
        app.process_chapters = lambda: app._handle_card(session.page, None, "quiz", ch)
        monkeypatch.setattr(homework, "run_homework", Mock())
        monkeypatch.setattr(runner.Humanizer, "scroll", Mock())
    else:
        app.cfg.course.scope = "task_center"
        session.page.url = "https://fixture.invalid/"
        app.cfg.popup.auto_close = False
        session.click_capture.return_value = (session.page, False)
        app._first_actionable_card = Mock(side_effect=[object(), None])
        app._card_title = lambda card: "task"
        monkeypatch.setattr(course, "guess_type", lambda title: "quiz")
        monkeypatch.setattr(quiz, "run_quiz", fault)
    assert app.run() == 2
    assert visited == ["A"] and fault.call_count == 1
    session.close.assert_called_once()
    assert any(r["status"] == "manual" and "protective stop" in r["note"]
               for r in app.report.rows)


@pytest.mark.parametrize("value", ["window_height: -1", "window_width: true",
                                   "slow_mo: -1", "page_timeout_ms: bad", "headless: []"])
def test_bad_browser_values(value):
    with pytest.raises(ConfigError):
        parse_config("browser: {" + value + "}")


def test_legacy_numeric_settings():
    cfg = parse_config("browser: {window_width: '1024', slow_mo: 0, headless: 'false'}")
    assert cfg.browser.window_width == 1024 and cfg.browser.headless is False


def test_cleanup_keeps_primary_stop_and_closes_everything(app, session, monkeypatch):
    monkeypatch.setattr(course, "choose_courses", Mock(side_effect=RiskControlStop("halt")))
    monkeypatch.setattr(QuestionBank, "save_pool", Mock(side_effect=OSError("pool")))
    monkeypatch.setattr(Report, "write", Mock(side_effect=OSError("report")))
    with patch.object(runner.OnlineAnswer, "close", side_effect=OSError("service")) as close:
        assert app.run() == 2
    close.assert_called_once()
    session.close.assert_called_once()


def test_init_after_context_never_saves_partial_state(app, monkeypatch):
    factory = Mock()
    driver = factory.return_value.start.return_value
    child = driver.chromium.launch.return_value
    ctx = child.new_context.return_value
    ctx.new_page.side_effect = KeyboardInterrupt
    monkeypatch.setattr(browser, "sync_playwright", factory)
    with pytest.raises(KeyboardInterrupt):
        browser.BrowserSession(app.cfg, app.log)
    ctx.storage_state.assert_not_called()
    ctx.close.assert_called_once()
    child.close.assert_called_once()
    driver.stop.assert_called_once()


def test_same_title_and_retry_are_counted_by_identity(app, monkeypatch):
    prepare_chapter(app, monkeypatch, 0)
    a = course.Chapter("a", "same", None, 1)
    b = course.Chapter("b", "same", None, 1)
    assert app.process_chapter(a) == "done"
    app._verify_chapter = lambda *a, **kw: 1
    assert app.process_chapter(b) == "failed"
    assert app.done_this_run == ["same"] and app.failed_this_run == ["same"]
    app._verify_chapter = lambda *a, **kw: 0
    assert app.process_chapter(b) == "done"
    assert app.done_this_run == ["same", "same"] and not app.failed_this_run
    assert a.hint == b.hint == 0


def test_unconfirmed_result_does_not_repeat_side_effects(app, monkeypatch):
    prepare_chapter(app, monkeypatch, None)
    app.cfg.safety.retry_rounds = 2
    work = Mock(return_value=("done", "attempted", "video"))
    app._process_attachment_cards = work
    app._run_rounds([course.Chapter("x", "sample", None, 1)])
    assert work.call_count == 1
    assert not app.done_this_run and not app.failed_chapters
    row = app.report.rows[-1]
    assert row["status"] == "manual" and "未确认" in row["note"]


def test_homework_click_is_not_confirmation(app, monkeypatch):
    app.cfg.homework.mode = "auto"
    page, item = Mock(), Mock()
    item.inner_text.return_value = "fixture 未提交"
    page.url = "https://fixture.invalid/work/"
    page.query_selector_all.return_value = [item]
    session = Mock(page=page)
    session.click_capture.return_value = (page, False)
    monkeypatch.setattr(course, "all_frames", lambda current: [page])
    monkeypatch.setattr(homework.time, "sleep", lambda *_: None)
    report = Report(app.cfg.output_dir, "fixture", app.log)
    homework.run_homework(session, app.cfg, app.log, Mock(), report)
    assert page.query_selector.return_value.click.called
    assert report.rows[-1]["status"] == "manual" and "未确认" in report.rows[-1]["note"]


def test_browser_launch_abort_retains_nonzero_outcome(app, monkeypatch, caplog):
    monkeypatch.setattr(runner, "BrowserSession", Mock(side_effect=SystemExit("fixture launch")))
    with caplog.at_level(logging.INFO, logger="audit"), pytest.raises(SystemExit, match="fixture launch"):
        app.run()
    assert app.exit_code == 1
    assert "exit_code=1 outcome=failed" in caplog.text


@pytest.mark.parametrize("local,hint,event,final,suffix", [
    ("done", -2, "skipped", "skipped", "小圆显示未开放，按规则跳过"),
    ("failed", 0, "done", "done", "复核：平台已标记完成"),
    ("manual", 0, "manual", "manual", "复核：平台已标记完成"),
    ("done", -1, "skipped", "skipped", "复核：平台显示橙色 0（无未完成任务点）"),
    ("failed", -1, "failed", "failed", "复核：平台显示橙色 0（无未完成任务点）"),
    ("done", 3, "failed", "failed", "复核：平台仍显示 3 个未完成"),
    ("manual", 3, "manual", "manual", "复核：平台仍显示 3 个未完成"),
    ("done", None, "manual", "unknown", "平台结果未确认，本轮不重复处理"),
    ("failed", None, "failed", "failed", ""),
    ("skipped", None, "skipped", "skipped", ""),
])
def test_chapter_review_effects(app, monkeypatch, caplog, local, hint, event, final, suffix):
    prepare_chapter(app, monkeypatch, hint)
    app._should_handle = lambda kind: False
    app._process_attachment_cards = lambda *args: (local, "fixture", "document")
    app._rescan_current_tasks = lambda *args, **kw: ("skipped", "")
    app._continue_next_block = lambda *args: False
    chapter = course.Chapter("a", "sample", None, 7)
    if final == "unknown":
        app.failed_chapters.append(chapter)
    with caplog.at_level(logging.INFO, logger="audit"):
        assert app.process_chapter(chapter) == event
    note = "fixture" + ("；" + suffix if suffix else "")
    assert app._last_chapter_note == note
    assert f"结果: {event} | {note}" in caplog.text
    assert chapter.hint == (7 if hint is None and final != "unknown" else hint)
    assert app._unconfirmed == ({"a"} if final == "unknown" else set())
    assert app.failed_chapters == ([chapter] if final in ("failed", "manual") else [])
    assert app._chapter_results == {(0, "a"): {
        "course_index": 0, "id": "a", "title": "sample", "status": final, "note": note,
    }}
    snapshot = json.loads(app.report.progress_path.read_text(encoding="utf-8"))
    assert snapshot["rows"] == app.report.rows
    assert snapshot["rows"][-1]["status"] == event
    assert snapshot["rows"][-1]["note"] == note


def test_chapter_review_error_precedes_record(app, monkeypatch):
    prepare_chapter(app, monkeypatch, None)
    app._should_handle = lambda kind: False
    app._verify_chapter = Mock(side_effect=RiskControlStop("review stop"))
    with pytest.raises(RiskControlStop, match="review stop"):
        app.process_chapter(course.Chapter("a", "sample", None, 7))
    assert not app._chapter_results and not app.report.rows
    assert not app.report.progress_path.exists()


def test_stop_retained_when_cleanup_also_fails(app, caplog):
    order = []

    def fail():
        order.append("save")
        raise OSError("synthetic")

    def execute():
        app.exit_code = 2
        raise SystemExit(2)

    app._execute = execute
    app._summarize = lambda: order.append("stats")
    app.bank = SimpleNamespace(save_pool=fail)
    app.online = SimpleNamespace(close=lambda: order.append("online"))
    app.session = SimpleNamespace(close=lambda: order.append("session"))
    app.report = Report(app.cfg.output_dir, "synthetic", app.log)
    with caplog.at_level(logging.INFO, logger="audit"), pytest.raises(SystemExit) as stopped:
        app.run()
    assert stopped.value.code == 2
    assert order == ["stats", "save", "online", "session"]
    assert "收尾失败 [保存题库] OSError" in caplog.text
    assert "exit_code=2 outcome=safety_stop" in caplog.text
    [path] = app.report.output_dir.glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert (data["outcome"], data["exit_code"]) == ("safety_stop", 2)
