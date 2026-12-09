# ruff: noqa: PLR2004
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest
import requests

from submitter import errors
from submitter.rate_limit import (
    DSpaceRetry,
    compute_backoff,
    mount_retry_adapter,
    raise_on_rate_limit,
)


@pytest.fixture
def rate_limited_server():
    """Local HTTP server answering with the queued status codes, then 200."""
    state = {"statuses": [], "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def _respond(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            state["requests"].append((self.command, body))
            status = state["statuses"].pop(0) if state["statuses"] else 200
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "900")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        do_GET = do_POST = do_DELETE = _respond  # noqa: N815

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def sleeps():
    with patch("submitter.rate_limit.time.sleep") as mock_sleep:
        yield mock_sleep


def test_compute_backoff_doubles_from_base():
    assert [compute_backoff(n) for n in range(1, 6)] == [
        120,
        240,
        480,
        960,
        1800,  # capped by RATE_LIMIT_MAX_WAIT_SECONDS
    ]


def test_compute_backoff_attempt_zero_is_zero():
    assert compute_backoff(0) == 0


def test_compute_backoff_uses_config(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_BACKOFF_BASE_SECONDS", "10")
    monkeypatch.setenv("RATE_LIMIT_MAX_WAIT_SECONDS", "25")
    assert [compute_backoff(n) for n in (1, 2, 3)] == [10, 20, 25]


def test_retry_succeeds_after_429s_and_waits_progressively(rate_limited_server, sleeps):
    rate_limited_server["statuses"] = [429, 429]
    session = requests.Session()
    mount_retry_adapter(session)

    response = session.get(rate_limited_server["url"])

    assert response.status_code == 200
    assert len(rate_limited_server["requests"]) == 3
    assert [call.args[0] for call in sleeps.call_args_list] == [120, 240]


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_retry_applies_to_non_idempotent_methods(rate_limited_server, sleeps, method):
    rate_limited_server["statuses"] = [429]
    session = requests.Session()
    mount_retry_adapter(session)

    response = session.request(method, rate_limited_server["url"], data=b"payload")

    assert response.status_code == 200
    assert [r[0] for r in rate_limited_server["requests"]] == [method, method]
    if method == "POST":  # body is replayed on retry
        assert [r[1] for r in rate_limited_server["requests"]] == [b"payload"] * 2


def test_retry_exhausted_returns_final_429(rate_limited_server, sleeps, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MAX_RETRIES", "2")
    rate_limited_server["statuses"] = [429] * 5
    session = requests.Session()
    mount_retry_adapter(session)

    response = session.get(rate_limited_server["url"])

    assert response.status_code == 429
    assert len(rate_limited_server["requests"]) == 3  # first try + 2 retries
    assert sleeps.call_count == 2


@pytest.mark.parametrize("status", [404, 500, 503])
def test_retry_ignores_other_statuses(rate_limited_server, sleeps, status):
    rate_limited_server["statuses"] = [status]
    session = requests.Session()
    mount_retry_adapter(session)

    assert session.get(rate_limited_server["url"]).status_code == status
    assert len(rate_limited_server["requests"]) == 1
    sleeps.assert_not_called()


def test_retry_does_not_retry_connection_errors(sleeps):
    session = requests.Session()
    mount_retry_adapter(session)
    with pytest.raises(requests.exceptions.ConnectionError):
        session.get("http://127.0.0.1:1")
    sleeps.assert_not_called()


def test_retry_disabled_when_max_retries_zero(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MAX_RETRIES", "0")
    session = requests.Session()
    default_adapter = session.get_adapter("https://dspace.edu")
    mount_retry_adapter(session)
    assert session.get_adapter("https://dspace.edu") is default_adapter


def test_retry_logs_warning_and_ignores_retry_after_header(
    rate_limited_server, sleeps, caplog
):
    caplog.set_level(logging.WARNING)
    rate_limited_server["statuses"] = [429]
    session = requests.Session()
    mount_retry_adapter(session)

    session.get(rate_limited_server["url"])

    assert "retry 1 of 5" in caplog.text
    assert "Retry-After header: 900, not used" in caplog.text
    assert sleeps.call_args.args[0] == 120


def test_retry_sleep_zero_wait_does_not_sleep(sleeps):
    DSpaceRetry(total=5).sleep()
    sleeps.assert_not_called()


def test_raise_on_rate_limit_raises_on_429(rate_limited_server, sleeps, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MAX_RETRIES", "1")
    rate_limited_server["statuses"] = [429, 429]
    session = requests.Session()
    mount_retry_adapter(session)

    with (
        pytest.raises(errors.DSpaceRateLimitError, match="PackageID=abc"),
        raise_on_rate_limit(session, "PackageID=abc"),
    ):
        session.get(rate_limited_server["url"])
    assert session.hooks["response"] == []


def test_raise_on_rate_limit_ignores_other_statuses(rate_limited_server):
    rate_limited_server["statuses"] = [500]
    session = requests.Session()
    with raise_on_rate_limit(session, "ctx"):
        assert session.get(rate_limited_server["url"]).status_code == 500


def test_raise_on_rate_limit_noop_when_disabled(rate_limited_server, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MAX_RETRIES", "0")
    rate_limited_server["statuses"] = [429]
    session = requests.Session()
    with raise_on_rate_limit(session, "ctx"):
        assert session.get(rate_limited_server["url"]).status_code == 429
