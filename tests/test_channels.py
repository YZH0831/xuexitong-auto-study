"""Deterministic API and page fixtures. No live provider or Playwright driver."""
import io
import logging
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError

import pytest

from cxlab.browser import BrowserSession
from cxlab.config import parse_config
from cxlab.llm_answer import LLMAnswer
from cxlab.online_answer import OnlineAnswer
from offline import TESTS

URL = "https://fixture.invalid/"
LOG = logging.getLogger(__name__)


@pytest.fixture
def client():
    return OnlineAnswer(parse_config("{}"), LOG)


def response(status):
    body = (TESTS / "fixtures/response.html").read_bytes()
    stream = io.BytesIO(body)
    stream.status = status
    stream.headers = Message()
    stream.headers["Content-Type"] = "text/html; charset=utf-8"
    return stream


@pytest.mark.parametrize("status", [200, 503])
def test_anonymous_http_releases_response(client, monkeypatch, status):
    stream = response(status)
    def fetch(request, timeout):
        assert request.full_url == URL and timeout > 0
        assert not request.has_header("Cookie") and not request.has_header("Authorization")
        return stream

    monkeypatch.setattr("urllib.request.urlopen", fetch)
    text = client._http_fetch(object(), URL)
    assert stream.closed
    if status == 200:
        assert "测试 正文" in text and "DROP_" not in text
        assert not client._looks_blocked(text)
    else:
        assert text == ""


@pytest.mark.parametrize("failed", [False, True])
def test_page_lifetime(client, failed):
    primary = Mock()
    secondary = primary.browser.new_context.return_value
    page = secondary.new_page.return_value
    page.evaluate.return_value = "fixed content " * 32
    client._win_parent = primary
    if failed:
        page.goto.side_effect = TimeoutError("test timeout")
        with pytest.raises(TimeoutError, match="test timeout"):
            client._window_fetch(URL)
    else:
        assert client._window_fetch(URL) == "fixed content " * 32
    assert client._win_ctx is secondary and secondary is not primary
    page.close.assert_called_once()
    client.close()
    client.close()
    assert client._win_ctx is None
    secondary.close.assert_called_once()
    primary.close.assert_not_called()


def test_unavailable_service_is_bounded(client, monkeypatch):
    client.max_searches = 1
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=URLError("offline")))
    primary = Mock()
    primary.browser.new_context.side_effect = TimeoutError("unavailable")
    assert client._fetch_text(primary, "fixture") == ""
    assert client.remaining() == 0 and client._win_ctx is None
    assert client._fetch_text(primary, "again") == ""
    assert client.count == 1


@pytest.mark.parametrize("result, expected", [
    (200, "ok"), (401, "logged_out"), (403, "logged_out"),
    (TimeoutError("ERR_CONNECTION_RESET"), "offline"), (RuntimeError("other"), "unknown"),
])
def test_probe_classifies_response(result, expected):
    session = BrowserSession.__new__(BrowserSession)
    session.context = Mock()
    session.context.cookies.return_value = [{"name": "_uid"}]
    if isinstance(result, Exception):
        session.context.request.get.side_effect = result
    else:
        session.context.request.get.return_value = SimpleNamespace(
            url=URL, status=result, text=lambda: "fixture")
    assert session.probe_session(url=URL) == expected


@pytest.mark.parametrize("mode", ["pause", "submit_blank"])
def test_legacy_allow_blank_is_migrated_to_skip(mode):
    assert parse_config(f"quiz: {{on_unknown: {mode}}}").quiz.on_unknown == "skip"


def test_invalid_model_response_closes_stream_and_counts(monkeypatch):
    solver = LLMAnswer(parse_config(
        "quiz: {llm: {enabled: true, api_key: synthetic, max_calls: 1}}"), LOG)
    stream = io.BytesIO(b'{"choices":[]}')
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: stream)
    answer, error = solver._request_chat("fixture", "fixture")
    assert not answer and error and stream.closed
    assert solver.calls == 1 and not solver.available()[0]
