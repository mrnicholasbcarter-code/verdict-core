from __future__ import annotations

import socket
import urllib.error

import pytest

from verdict.orchestration import run
from verdict.orchestration.contracts import OrchestrationError


def test_fetch_json_retries_transient_failures_with_bounded_timeout(monkeypatch):
    sleeps: list[float] = []
    timeouts: list[float] = []
    outcomes = iter(
        [
            TimeoutError(),
            urllib.error.HTTPError("http://u:p@x", 503, "secret", {}, None),
            {"data": []},
        ]
    )

    def get_json(url, *, api_key, timeout):
        timeouts.append(timeout)
        outcome = next(outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(run, "_get_json", get_json)
    result = run._get_json_retry(
        "http://u:p@x", api_key="secret", timeout=30, clock=lambda: 0, sleep=sleeps.append
    )
    assert result == {"data": []}
    assert timeouts == [30, 30, 30]
    assert sleeps == [1, 3]


def test_fetch_json_never_retries_invalid_payload(monkeypatch):
    calls = 0

    def get_json(url, *, api_key, timeout):
        nonlocal calls
        calls += 1
        return {"invalid": []}

    monkeypatch.setattr(run, "_get_json", get_json)
    with pytest.raises(OrchestrationError, match="no data array"):
        run.fetch_inventory("http://gateway", api_key=None, clock=lambda: 0, sleep=lambda _: None)
    assert calls == 1


def test_fetch_json_retries_incomplete_and_bad_status_lines(monkeypatch):
    import http.client

    for failure in (http.client.IncompleteRead(b"half"), http.client.BadStatusLine("bad")):
        calls = 0

        def get_json(url, *, api_key, timeout, error=failure):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise error
            return {"data": []}

        monkeypatch.setattr(run, "_get_json", get_json)
        assert run.fetch_inventory("http://gateway", api_key=None, sleep=lambda _: None) == []
        assert calls == 2


def test_fetch_json_budget_cuts_timeout_sleep_and_blocks_late_attempt(monkeypatch):
    now = 0.0
    attempted: list[float] = []
    sleeps: list[float] = []

    def clock():
        return now

    def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    def get_json(url, *, api_key, timeout):
        nonlocal now
        attempted.append(timeout)
        now += 1.5
        raise TimeoutError()

    monkeypatch.setattr(run, "_get_json", get_json)
    with pytest.raises(TimeoutError, match="2 attempts"):
        run._get_json_retry(
            "http://gateway", api_key=None, timeout=30, budget=5, clock=clock, sleep=sleep
        )
    assert attempted == [5, 2.5]
    assert sleeps == [1, 1]
    assert now == 5


def test_fetch_json_does_not_retry_403_redirect_or_malformed_json(monkeypatch):
    failures = (
        urllib.error.HTTPError("http://gateway", 403, "private", {}, None),
        urllib.error.HTTPError("http://gateway", 302, "redirect", {}, None),
        ValueError("malformed json private"),
    )
    for failure in failures:
        calls = 0

        def get_json(url, *, api_key, timeout, error=failure):
            nonlocal calls
            calls += 1
            raise error

        monkeypatch.setattr(run, "_get_json", get_json)
        with pytest.raises(type(failure)):
            run.fetch_inventory(
                "http://gateway", api_key=None, clock=lambda: 0, sleep=lambda _: None
            )
        assert calls == 1


def test_fetch_json_timeout_parameter_is_its_own_budget(monkeypatch):
    now = 0.0
    attempted: list[float] = []

    def get_json(url, *, api_key, timeout):
        nonlocal now
        attempted.append(timeout)
        now += timeout
        raise TimeoutError()

    monkeypatch.setattr(run, "_get_json", get_json)
    with pytest.raises(TimeoutError, match="1 attempts"):
        run.fetch_inventory(
            "http://gateway", api_key=None, timeout=2, clock=lambda: now, sleep=lambda seconds: None
        )
    assert attempted == [2]


def test_fetch_json_final_error_is_sanitized_and_counts_attempts(monkeypatch):
    calls = 0

    def get_json(url, *, api_key, timeout):
        nonlocal calls
        calls += 1
        raise urllib.error.URLError(TimeoutError("private response"))

    monkeypatch.setattr(run, "_get_json", get_json)
    with pytest.raises(urllib.error.URLError) as raised:
        run.fetch_inventory(
            "http://user:password@gateway", api_key="secret", clock=lambda: 0, sleep=lambda _: None
        )
    assert calls == 3
    message = str(raised.value)
    assert "3 attempts" in message and "timeout" in message
    assert all(
        secret not in message for secret in ("user", "password", "secret", "private response")
    )


def test_fetch_json_retries_502_then_succeeds(monkeypatch):
    calls = 0
    sleeps: list[float] = []

    def get_json(url, *, api_key, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(url, 502, "secret response", {}, None)
        return {"connections": []}

    monkeypatch.setattr(run, "_get_json", get_json)
    assert (
        run.fetch_connections("http://gateway", api_key=None, clock=lambda: 0, sleep=sleeps.append)
        == []
    )
    assert calls == 2
    assert sleeps == [1]


def test_fetch_json_does_not_retry_dns_or_permanent_http(monkeypatch):
    for error in (
        urllib.error.URLError(socket.gaierror("private dns")),
        urllib.error.HTTPError("http://user:pass@gateway", 401, "private", {}, None),
    ):
        calls = 0

        def get_json(url, *, api_key, timeout, failure=error):
            nonlocal calls
            calls += 1
            raise failure

        monkeypatch.setattr(run, "_get_json", get_json)
        with pytest.raises(type(error)):
            run._get_json_retry(
                "http://gateway", api_key=None, timeout=30, clock=lambda: 0, sleep=lambda _: None
            )
        assert calls == 1


@pytest.mark.parametrize("fetch", [run.fetch_inventory, run.fetch_connections])
def test_default_budget_leaves_room_inside_the_callers_own_limits(monkeypatch, fetch) -> None:
    """Two reads fit in acceptance's 180 second limit, and one in systemd's 90."""
    now = [0.0]

    def slow(*_args, timeout, **_kwargs):
        now[0] += timeout
        raise TimeoutError("slow")

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.delenv("VERDICT_CONNECTIONS_SNAPSHOT", raising=False)
    monkeypatch.setattr(run, "_get_json", slow)
    with pytest.raises(OSError):
        fetch("http://gateway.test", api_key=None, clock=lambda: now[0], sleep=sleep)
    assert now[0] <= 60
