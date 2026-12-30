"""A failed buildability call tries another route before the draft is blocked."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_spec_draft_band_routes import _deps, _v
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import AnswerOnlyExecutor

ROWS = [
    _v("strong/qwen-one-32b:free", 1),
    _v("strong/qwen-two-32b:free", 2),
    _v("reviewerfam/deepseek-32b:free", 3),
    _v("strong/qwen-three-32b:free", 4),
    _v("strong/qwen-four-32b:free", 5),
]


def _answer(deps: dict[str, Any], text: bytes = b"text") -> dict[str, Any]:
    """The builder's reply, or ``failed`` when no route it may use gave one."""
    try:
        return json.loads(
            deps["builder_call"](SimpleNamespace(files=lambda: {"proposal.md": text}))
        )
    except sd._GateCallError as exc:
        return {"failed": str(exc), "recovery": exc.recovery}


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

    monkeypatch.setattr(AnswerOnlyExecutor, "run", run)
    deps = _deps(tmp_path, ROWS)
    return _answer(deps), called, deps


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
    reason = payload["failed"]
    assert reason.startswith("builder call failed")
    assert all(f"{route} (quota)" in reason for route in called)
    assert "secret" not in reason


def test_route_attempt_cap_resets_and_falls_back_to_the_next_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, called, deps = _call(tmp_path, monkeypatch, {"strong/qwen-four-32b:free": OK})
    reason = payload["failed"]
    assert reason.startswith("builder call failed")
    assert all(f"{route} (quota)" in reason for route in called)
    assert called == [
        "strong/qwen-one-32b:free",
        "strong/qwen-two-32b:free",
        "strong/qwen-three-32b:free",
    ]

    payload = _answer(deps, b"revised again")
    assert payload == {"blocking": []}
    assert called == [
        "strong/qwen-one-32b:free",
        "strong/qwen-two-32b:free",
        "strong/qwen-three-32b:free",
        "strong/qwen-four-32b:free",
    ]


def test_exhausted_routes_report_no_route_left_without_another_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, called, deps = _call(tmp_path, monkeypatch, {})
    failure_reason = _answer(deps, b"revised")["failed"]
    assert failure_reason.startswith("builder call failed")
    assert "strong/qwen-four-32b:free (quota)" in failure_reason
    assert len(called) == 4

    payload = _answer(deps, b"revised again")
    assert payload == {"failed": "builder call failed: no route left", "recovery": ""}
    assert len(called) == 4


def test_a_denied_route_is_remembered_when_later_routes_have_an_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    denied = SimpleNamespace(ok=False, output="", error="auth", status_code=403)
    busy = SimpleNamespace(ok=False, output="", error="quota", status_code=429)
    results: dict[str, Any] = {row.route_id: busy for row in ROWS}
    results |= {"strong/qwen-one-32b:free": denied, "strong/qwen-two-32b:free": OK}
    payload, _, deps = _call(tmp_path, monkeypatch, results)
    assert payload == {"blocking": []}
    results["strong/qwen-two-32b:free"] = busy
    assert _answer(deps, b"revised")["recovery"] == ""


def test_four_revisions_can_exceed_the_route_cap_gate_evaluation_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def run(self: Any, prompt: str, *, route_id: str, **_: Any) -> Any:
        called.append(route_id)
        blockers = ["revise"] if len(called) <= 4 else []
        return SimpleNamespace(ok=True, output=json.dumps({"blocking": blockers}), error="")

    monkeypatch.setattr(AnswerOnlyExecutor, "run", run)
    deps = _deps(tmp_path, ROWS)
    bundle = sd._DraftBundle("proposal", "design", "tasks", {})

    def draft(
        prompt: str, budget: sd._RevisionBudget
    ) -> tuple[sd._DraftBundle | None, sd._DraftOutcome | None]:
        return bundle, None

    def builder_gate(
        current: sd._DraftBundle, budget: sd._RevisionBudget
    ) -> sd._DraftOutcome | None:
        return sd._evaluate_builder_payload(deps["builder_call"](current))

    result, problem = sd._run_revision_loop(
        "initial", draft=draft, gates=[builder_gate], max_revisions=4
    )

    assert problem is None
    assert result == bundle
    assert called == ["strong/qwen-one-32b:free"] * 5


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
    monkeypatch.setattr(AnswerOnlyExecutor, "run", run)
    deps = _deps(tmp_path, ROWS)
    now[0] = 1700.0  # drafting used most of the 2400 seconds
    payload = _answer(deps)
    reason = payload["failed"]
    assert payload["recovery"] == "infrastructure"
    assert timeouts == [600.0, 100.0]
    assert now[0] == 2400.0
    assert reason.startswith("builder call failed") and "time limit reached" in reason


def _fails(**fields: Any) -> SimpleNamespace:
    return SimpleNamespace(**{"ok": False, "output": "", "error": "", **fields})


@pytest.mark.parametrize(
    ("replies", "recovery"),
    [
        ([_fails(status_code=429)] * 4, "infrastructure"),
        ([TimeoutError(), _fails(error="timeout"), _fails(status_code=503)], "infrastructure"),
        ([_fails(status_code=429), _fails(stop_reason="length")] * 2, "malformed"),
        ([_fails(status_code=429), _fails(status_code=403)] * 2, ""),
        ([_fails(status_code=429), RuntimeError("unknown")] * 2, ""),
    ],
)
def test_a_builder_failure_is_recoverable_only_when_every_route_failed_that_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[Any], recovery: str
) -> None:
    routes = [r.route_id for r in ROWS if not r.route_id.startswith("reviewerfam")]
    results = dict(zip(routes, replies, strict=False))
    payload, _, deps = _call(tmp_path, monkeypatch, results)
    assert payload["recovery"] == recovery
    if len(replies) == 4:  # the last route fails too, then none is left
        assert _answer(deps)["recovery"] == recovery
        assert _answer(deps)["recovery"] == recovery
