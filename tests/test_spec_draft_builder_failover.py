"""A failed buildability call tries another route before the draft is blocked."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_spec_draft_band_routes import _deps, _v
from verdict.orchestration import spec_draft as sd

ROWS = [
    _v("strong/qwen-one-32b:free", 1),
    _v("strong/qwen-two-32b:free", 2),
    _v("reviewerfam/deepseek-32b:free", 3),
    _v("strong/qwen-three-32b:free", 4),
    _v("strong/qwen-four-32b:free", 5),
]


def _call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, results: dict[str, Any]
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    called: list[str] = []

    async def run(self: Any, prompt: str, *, route_id: str, **_: Any) -> Any:
        called.append(route_id)
        result = results.get(route_id, SimpleNamespace(ok=False, output="", error="quota: secret"))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(sd.AnswerOnlyExecutor, "run", run)
    deps = _deps(tmp_path, ROWS)
    bundle = SimpleNamespace(files=lambda: {"proposal.md": b"text"})
    return json.loads(deps["builder_call"](bundle)), called, deps


OK = SimpleNamespace(ok=True, output='{"blocking": []}', error="")


def test_first_route_answering_is_the_only_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, called, deps = _call(tmp_path, monkeypatch, {"strong/qwen-one-32b:free": OK})
    assert payload == {"blocking": []}
    assert called == [deps["builder_route"]] == ["strong/qwen-one-32b:free"]


@pytest.mark.parametrize("failure", [None, RuntimeError("boom")])
def test_failed_call_moves_to_the_next_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception | None
) -> None:
    results: dict[str, Any] = {"strong/qwen-two-32b:free": OK}
    if failure is not None:
        results["strong/qwen-one-32b:free"] = failure
    payload, called, _ = _call(tmp_path, monkeypatch, results)
    assert payload == {"blocking": []}
    assert called == ["strong/qwen-one-32b:free", "strong/qwen-two-32b:free"]


def test_a_blocking_answer_is_a_verdict_and_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = SimpleNamespace(ok=True, output='{"blocking": ["missing path"]}', error="")
    payload, called, _ = _call(tmp_path, monkeypatch, {"strong/qwen-one-32b:free": blocked})
    assert payload == {"blocking": ["missing path"]}
    assert called == ["strong/qwen-one-32b:free"]


def test_exhausted_calls_are_bounded_reported_and_skip_the_reviewer_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, called, deps = _call(tmp_path, monkeypatch, {})
    assert called == [
        "strong/qwen-one-32b:free",
        "strong/qwen-two-32b:free",
        "strong/qwen-three-32b:free",
    ]
    assert not set(called) & set(deps["reviewer_candidates"])
    [reason] = payload["blocking"]
    assert reason.startswith("builder call failed")
    assert all(route in reason for route in called)
    assert "secret" not in reason


def test_three_calls_bound_the_whole_attempt_and_failed_routes_are_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The design allows three buildability calls per attempt, revisions included."""
    _, called, deps = _call(tmp_path, monkeypatch, {"strong/qwen-two-32b:free": OK})
    bundle = SimpleNamespace(files=lambda: {"proposal.md": b"revised"})
    assert json.loads(deps["builder_call"](bundle)) == {"blocking": []}
    assert called == [
        "strong/qwen-one-32b:free",
        "strong/qwen-two-32b:free",
        "strong/qwen-two-32b:free",
    ]
    [reason] = json.loads(deps["builder_call"](bundle))["blocking"]
    assert reason == "builder call failed: call limit reached"
    assert len(called) == 3


def test_calls_never_run_past_the_attempt_wall_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    timeouts: list[float] = []

    async def run(self: Any, prompt: str, *, timeout_seconds: float, **_: Any) -> Any:
        timeouts.append(timeout_seconds)
        now[0] += timeout_seconds
        return SimpleNamespace(ok=False, output="", error="timeout: slow")

    monkeypatch.setattr(sd, "_monotonic", lambda: now[0])
    monkeypatch.setattr(sd.AnswerOnlyExecutor, "run", run)
    deps = _deps(tmp_path, ROWS)
    now[0] = 1700.0  # drafting used most of the 2400 seconds
    bundle = SimpleNamespace(files=lambda: {"proposal.md": b"text"})
    [reason] = json.loads(deps["builder_call"](bundle))["blocking"]
    assert timeouts == [600.0, 100.0]
    assert now[0] == 2400.0
    assert reason.startswith("builder call failed") and "time limit reached" in reason
