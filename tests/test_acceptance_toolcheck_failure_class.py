"""#1466 4.1: ``ToolCheck`` carries a failure class and the start of its attempt.

Only class ``model`` is ever recorded as an agentic failure (design D6), so the
class is decided where the failure happens, never from the detail string.
"""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests.test_inband_credit_refusal import refusal_body
from verdict import acceptance_toolcheck
from verdict.acceptance_toolcheck import UntrustedReplyError, check_route

T0 = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
NOTE = acceptance_toolcheck._NOTE


def _call(name: str, args: dict[str, Any]) -> tuple[int, Any]:
    call = {"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}
    return 200, {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}


def _turn(body: dict[str, Any]) -> int:
    return 2 if any(m.get("role") == "tool" for m in body["messages"]) else 1


def _good(body: dict[str, Any]) -> tuple[int, Any]:
    if _turn(body) == 1:
        return _call("read_file", {"path": "notes.txt"})
    return _call("write_file", {"path": "out.txt", "content": NOTE.upper()})


def _turn_one(reply: Callable[[], tuple[int, Any]]) -> Callable[[str, dict[str, Any]], Any]:
    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        return reply()

    return post


def _turn_two(reply: Callable[[], tuple[int, Any]]) -> Callable[[str, dict[str, Any]], Any]:
    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        return _good(body) if _turn(body) == 1 else reply()

    return post


def _raise(exc: BaseException) -> Callable[[], tuple[int, Any]]:
    def reply() -> tuple[int, Any]:
        raise exc

    return reply


def test_pass_has_no_failure_class() -> None:
    result = check_route("p/m", lambda path, body: _good(body))
    assert result.outcome == "pass"
    assert result.failure_class is None


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_account_outcome_has_no_failure_class(status: int) -> None:
    result = check_route("p/m", _turn_one(lambda: (status, None)))
    assert result.outcome == "account"
    assert result.failure_class is None


@pytest.mark.parametrize(
    "post",
    [
        pytest.param(_turn_one(_raise(TimeoutError("read timed out"))), id="timeout"),
        pytest.param(
            _turn_one(lambda: (200, {"choices": [{"message": {"content": "hi"}}]})),
            id="no-call-turn1",
        ),
        pytest.param(
            _turn_one(lambda: _call("write_file", {"path": "out.txt"})), id="wrong-tool-turn1"
        ),
        pytest.param(_turn_one(lambda: _call("read_file", {"path": "other.txt"})), id="wrong-path"),
        pytest.param(
            _turn_two(lambda: (200, {"choices": [{"message": {"content": "done"}}]})),
            id="no-call-turn2",
        ),
        pytest.param(
            _turn_two(lambda: _call("write_file", {"path": "out.txt", "content": "nope"})),
            id="wrong-output",
        ),
        pytest.param(_turn_two(_raise(TimeoutError("read timed out"))), id="timeout-turn2"),
    ],
)
def test_model_behaviour_failures_are_class_model(post: Any) -> None:
    result = check_route("p/m", post)
    assert result.outcome == "fail"
    assert result.failure_class == "model"


def test_untrusted_reply_is_class_cache() -> None:
    result = check_route("p/m", _turn_one(_raise(UntrustedReplyError("omniroute_cache_hit"))))
    assert result.outcome == "fail"
    assert result.failure_class == "cache"
    assert result.detail == "turn1: omniroute_cache_hit"


def test_untrusted_reply_on_turn_two_is_class_cache() -> None:
    result = check_route("p/m", _turn_two(_raise(UntrustedReplyError("omniroute_fallback"))))
    assert result.failure_class == "cache"


@pytest.mark.parametrize("status", [400, 404, 422, 405, 409, 418, 451])
def test_non_account_4xx_is_class_request(status: int) -> None:
    result = check_route("p/m", _turn_one(lambda: (status, None)))
    assert result.outcome == "fail"
    assert result.failure_class == "request"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_class_gateway(status: int) -> None:
    result = check_route("p/m", _turn_one(lambda: (status, None)))
    assert result.outcome == "fail"
    assert result.failure_class == "gateway"


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError(TimeoutError("connect timed out")),
        ConnectionRefusedError("refused"),
        ConnectionResetError("reset"),
        urllib.error.URLError(ConnectionRefusedError("refused")),
        urllib.error.URLError("no route to host"),
        OSError("network unreachable"),
        json.JSONDecodeError("bad body", "", 0),
    ],
)
def test_connection_errors_are_class_gateway(exc: BaseException) -> None:
    result = check_route("p/m", _turn_one(_raise(exc)))
    assert result.outcome == "fail"
    assert result.failure_class == "gateway"


def test_status_on_turn_two_is_classified_too() -> None:
    assert check_route("p/m", _turn_two(lambda: (400, None))).failure_class == "request"
    assert check_route("p/m", _turn_two(lambda: (503, None))).failure_class == "gateway"


def test_started_at_is_read_before_the_attempt() -> None:
    reads = iter([T0, T0 + timedelta(seconds=90)])
    seen_at_post: list[int] = []

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        seen_at_post.append(len(seen_at_post))
        return 502, None

    result = check_route("p/m", post, clock=lambda: next(reads))
    assert result.started_at == T0
    assert seen_at_post == [0]


def test_started_at_is_the_start_not_the_end_of_a_two_turn_attempt() -> None:
    times = iter([T0, T0 + timedelta(minutes=5)])
    result = check_route(
        "p/m",
        _turn_two(lambda: _call("write_file", {"path": "out.txt", "content": "x"})),
        clock=lambda: next(times),
    )
    assert result.started_at == T0


def test_pass_and_account_also_record_a_start() -> None:
    assert check_route("p/m", lambda p, b: _good(b), clock=lambda: T0).started_at == T0
    assert check_route("p/m", _turn_one(lambda: (429, None)), clock=lambda: T0).started_at == T0


def test_measure_reports_the_final_failing_attempts_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A listed route is retried once; the time recorded is the retry's start."""
    clock = iter(T0 + timedelta(minutes=minute) for minute in range(10))
    monkeypatch.setattr(acceptance_toolcheck, "_utcnow", lambda: next(clock))

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        return _call("write_file", {"path": "out.txt"})  # never reads notes.txt

    listed = [
        {
            "route_id": "p/a",
            "provider": "p",
            "capacity_class": "free",
            "reached": "TASK_ELIGIBLE",
            "supports_tools": True,
        }
    ]
    quality = acceptance_toolcheck.measure(
        listed, listed, synced={"p": [{"id": "a"}]}, cooling=set(), post=post, seed="s"
    )

    attempts = [c for c in quality["checks"] if c["route"] == "p/a"]
    assert [c["attempt"] for c in attempts] == [1, 2]
    assert quality["listed_measured"] == 1
    assert quality["listed_failures"] == [
        {
            "route": "p/a",
            "failure_class": "model",
            "started_at": (T0 + timedelta(minutes=1)).isoformat(),
        }
    ]
    # The check log stays JSON-serialisable.
    json.dumps(quality)
    assert attempts[1]["started_at"] == (T0 + timedelta(minutes=1)).isoformat()
    assert attempts[1]["failure_class"] == "model"


def test_inband_credit_refusal_is_an_account_outcome() -> None:
    """A 200 whose body is a provider credit refusal is a payment problem, not the model's."""
    result = check_route("p/m", _turn_one(lambda: (200, refusal_body("p/m"))))
    assert result.outcome == "account"
    assert result.failure_class is None
    assert result.detail == "turn1: in-band credit refusal"


def test_inband_credit_refusal_on_turn_two_is_an_account_outcome() -> None:
    result = check_route("p/m", _turn_two(lambda: (200, refusal_body("p/m"))))
    assert result.outcome == "account"
    assert result.failure_class is None


def _listed(route: str) -> list[dict[str, Any]]:
    return [
        {
            "route_id": route,
            "provider": "p",
            "capacity_class": "free",
            "reached": "TASK_ELIGIBLE",
            "supports_tools": True,
        }
    ]


def _measure_listed(*replies: Callable[[], tuple[int, Any]]) -> dict[str, Any]:
    """Attempt N of the single listed route gets ``replies[N-1]`` on turn 1."""
    sent = iter(replies)

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        return next(sent)()

    listed = _listed("p/a")
    return acceptance_toolcheck.measure(
        listed, listed, synced={"p": [{"id": "a"}]}, cooling=set(), post=post, seed="s"
    )


def _model() -> tuple[int, Any]:
    return 200, {"choices": [{"message": {"content": "no tool for you"}}]}


def _fail_class(quality: dict[str, Any]) -> str | None:
    (row,) = quality["listed_failures"]
    return row["failure_class"]


def test_model_then_model_is_recorded_as_model() -> None:
    assert _fail_class(_measure_listed(_model, _model)) == "model"


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        pytest.param(_raise(UntrustedReplyError("omniroute_cache_hit")), "cache", id="cache"),
        pytest.param(lambda: (502, None), "gateway", id="502"),
        pytest.param(lambda: (404, None), "request", id="404"),
    ],
)
def test_a_non_model_first_attempt_keeps_the_final_class_off_model(
    first: Callable[[], tuple[int, Any]], expected: str
) -> None:
    """Every failing attempt must be a model failure for the route to be recorded."""
    assert _fail_class(_measure_listed(first, _model)) == expected


def test_model_then_non_model_is_not_model() -> None:
    assert _fail_class(_measure_listed(_model, lambda: (502, None))) == "gateway"


def test_first_non_model_class_wins_when_both_attempts_fail_differently() -> None:
    assert _fail_class(_measure_listed(lambda: (404, None), lambda: (502, None))) == "request"
