"""One dropped connection fails one probe; it must not end the whole screen."""

from __future__ import annotations

import http.client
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
        BrokenPipeError(32, "Broken pipe"),
        http.client.RemoteDisconnected("closed without response"),
        http.client.IncompleteRead(b"partial"),
        urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
        urllib.error.URLError(TimeoutError("timed out")),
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
def test_unreachable_gateway_still_stops_the_screen(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A gateway that is down says nothing about a model, so no route is marked failed."""
    with pytest.raises(OSError):
        _send(monkeypatch, error)
