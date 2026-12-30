"""One dropped connection fails one probe; repeated drops stop the screen."""

from __future__ import annotations

import http.client
import io
import urllib.error

import pytest

from verdict import prove_at_rest
from verdict.prove_at_rest import CATEGORY_TIMEOUT, category_for, live_agentic_transport


def _send(monkeypatch: pytest.MonkeyPatch, error: Exception) -> prove_at_rest.ProbeExchange:
    def dropped(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(prove_at_rest, "open_no_redirect", dropped)
    return live_agentic_transport("http://gateway.test", api_key=None)("p/model", {}, 5.0)


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(104, "Connection reset by peer"),
        ConnectionAbortedError(103, "Software caused connection abort"),
        BrokenPipeError(32, "Broken pipe"),
        http.client.RemoteDisconnected("closed without response"),
        http.client.IncompleteRead(b"partial"),
        urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
        TimeoutError("model response timed out"),
    ],
)
def test_dropped_connection_is_a_transient_probe_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    exchange = _send(monkeypatch, error)
    assert exchange.ok is False and exchange.http_status is None
    assert category_for(exchange) == CATEGORY_TIMEOUT


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(111, "Connection refused"),
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
        urllib.error.URLError("name resolution failed"),
    ],
)
def test_unreachable_gateway_still_raises(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    with pytest.raises(OSError):
        _send(monkeypatch, error)


def test_connect_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(urllib.error.URLError):
        _send(monkeypatch, urllib.error.URLError(TimeoutError("connect timed out")))


def test_third_consecutive_drop_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def dropped(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise ConnectionResetError(104, "reset")

    monkeypatch.setattr(prove_at_rest, "open_no_redirect", dropped)
    transport = live_agentic_transport("http://gateway.test", api_key=None)
    for _ in range(2):
        assert category_for(transport("p/model", {}, 5.0)) == CATEGORY_TIMEOUT
    with pytest.raises(ConnectionResetError):
        transport("p/model", {}, 5.0)


def test_http_response_resets_consecutive_drop_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def sometimes_dropped(*args: object, **kwargs: object):
        nonlocal calls
        calls += 1
        if calls in (1, 2, 4, 5):
            raise ConnectionResetError(104, "reset")
        response = io.BytesIO(b'{"model":"p/model"}')
        response.status = 503
        response.headers = {}
        return response

    monkeypatch.setattr(prove_at_rest, "open_no_redirect", sometimes_dropped)
    transport = live_agentic_transport("http://gateway.test", api_key=None)
    for _ in range(2):
        assert category_for(transport("p/model", {}, 5.0)) == CATEGORY_TIMEOUT
    assert transport("p/model", {}, 5.0).http_status == 503
    for _ in range(2):
        assert category_for(transport("p/model", {}, 5.0)) == CATEGORY_TIMEOUT


def test_http_error_and_refused_redirect_keep_http_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from verdict.http_safety import RedirectRefused

    for error in (
        urllib.error.HTTPError("http://gateway.test", 503, "bad", {}, None),
        RedirectRefused(302),
    ):
        exchange = _send(monkeypatch, error)
        assert exchange.http_status is not None
        assert exchange.error_category != CATEGORY_TIMEOUT


def test_invalid_json_still_escapes(monkeypatch: pytest.MonkeyPatch) -> None:
    response = io.BytesIO(b"not-json")
    response.status = 200
    response.headers = {}
    monkeypatch.setattr(prove_at_rest, "open_no_redirect", lambda *a, **k: response)
    with pytest.raises(ValueError):
        live_agentic_transport("http://gateway.test", api_key=None)("p/model", {}, 5.0)
