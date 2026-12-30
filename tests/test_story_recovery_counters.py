"""Provider failures use their own counters instead of the story's design attempts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_story_lifecycle_budget_integration import STORY_ID, FakeIntake, Harness
from tests.test_story_size_policy import bind, reserve
from verdict.orchestration import spec_draft as sd
from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle import controller
from verdict.story_lifecycle.budget import RECOVERY_COUNTERS, fold_budget, restore_budget
from verdict.story_lifecycle.controller import StageResult, advance, clear_block
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_lifecycle.size_policy import story_policy


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    (tmp_path / "repo").mkdir()
    identity = RepositoryIdentity(tmp_path / "repo", "Acme", "Project")
    ledger = StageLedger(tmp_path / "home" / "repos" / identity.key / "lifecycle", STORY_ID)
    return Harness(tmp_path, tmp_path / "home", tmp_path / "repo", FakeIntake(), ledger, [1_000.0])


INFRA, MALFORMED = (RECOVERY_COUNTERS[name][0] for name in ("infrastructure", "malformed"))


def stop(recovery: str = "") -> StageResult:
    return StageResult(StoryEvent.BLOCK, {"reason": "stopped"}, recovery=recovery)


def in_specify(harness: Harness, port: Any, **bound: Any) -> dict[str, Any]:
    ports = {"bind_policy": story_policy, "specify": port, **bound}
    bind(harness, "size:S", **ports)
    harness.clock_value[0] = restore_budget(harness.ledger).deadline - 1000
    advance(harness.repo, 42, ports=harness.ports(**ports))
    return ports


def spent(harness: Harness) -> tuple[int, int, int]:
    used = restore_budget(harness.ledger).spent
    return used["specify"], used.get(INFRA, 0), used.get(MALFORMED, 0)


@pytest.mark.parametrize(
    ("recovery", "limit", "waits"),
    [("infrastructure", 5, [15, 30, 45, 60, 0]), ("malformed", 3, [0, 0, 0])],
)
def test_a_provider_failure_retries_on_its_own_counter_then_stops(
    harness: Harness, recovery: str, limit: int, waits: list[int]
) -> None:
    ran: list[int] = []
    ports = in_specify(harness, lambda _c: ran.append(1) or stop(recovery))
    results = [advance(harness.repo, 42, ports=harness.ports(**ports)) for _ in range(limit)]
    assert [r.state for r in results] == [StoryState.SPECIFY] * (limit - 1) + [StoryState.BLOCKED]
    assert [r.retry_after for r in results] == waits
    assert sum(spent(harness)) == limit and spent(harness)[0] == 0

    advance(harness.repo, 42, ports=harness.ports(**ports))
    assert len(ran) == limit  # a stopped story does not run again by itself

    clear_block(harness.repo, 42, reason="gateway is back", ports=harness.ports(**ports))
    for _ in range(3):
        last = advance(harness.repo, 42, ports=harness.ports(**ports))
    assert (len(ran), last.state) == (limit + 1, StoryState.BLOCKED)
    assert spent(harness)[0] == 1  # no counter left, so the design attempt stays charged


def test_a_real_finding_or_unknown_failure_is_never_retried(harness: Harness) -> None:
    ran: list[int] = []
    ports = in_specify(harness, lambda _c: ran.append(1) or stop())
    assert advance(harness.repo, 42, ports=harness.ports(**ports)).state is StoryState.BLOCKED
    assert (len(ran), spent(harness)) == (1, (1, 0, 0))


def test_a_story_without_counters_keeps_its_old_behaviour(harness: Harness) -> None:
    ports = in_specify(harness, lambda _c: stop("infrastructure"), bind_policy=None)
    assert advance(harness.repo, 42, ports=harness.ports(**ports)).state is StoryState.BLOCKED
    assert spent(harness) == (1, 0, 0)
    assert all(entry.kind != "debit_move" for entry in harness.ledger.fold())


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("last", [False, True])
def test_a_crash_around_the_accounting_neither_refunds_twice_nor_adds_a_retry(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, moved: bool, last: bool
) -> None:
    ran: list[int] = []
    ports = in_specify(harness, lambda _c: ran.append(1) or stop("malformed"))
    for _ in range(2 if last else 0):
        advance(harness.repo, 42, ports=harness.ports(**ports))
    earlier = len(ran)
    real = controller.move_debit

    def crash(*args: Any, **kwargs: Any) -> None:
        if moved:
            real(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(controller, "move_debit", crash)
        with pytest.raises(KeyboardInterrupt):
            advance(harness.repo, 42, ports=harness.ports(**ports))
    assert spent(harness) == ((0, 0, earlier + 1) if moved else (1, 0, earlier))

    result = advance(harness.repo, 42, ports=harness.ports(**ports))
    if moved and last:  # the counter was already used up, so nothing runs again
        assert (len(ran), result.state) == (earlier + 1, StoryState.BLOCKED)
        assert spent(harness) == (0, 0, 3)
    else:
        assert len(ran) == earlier + 2
        assert sum(spent(harness)) == earlier + 2


def test_the_ledger_refuses_a_second_or_foreign_refund(harness: Harness) -> None:
    from dataclasses import replace

    ports = in_specify(harness, lambda _c: stop("malformed"))
    advance(harness.repo, 42, ports=harness.ports(**ports))
    entries = harness.ledger.fold()
    move = next(e for e in entries if e.kind == "debit_move")
    for fields in (
        move.fields,
        {**move.fields, "dispatch_id": "other"},
        {**move.fields, "counter": "execute"},
    ):
        with pytest.raises(ValueError, match="invalid_debit_move"):
            fold_budget([*entries, replace(move, seq=len(entries) + 1, fields=fields)])


def test_only_specify_attempts_move_and_never_past_the_counter(harness: Harness) -> None:
    from dataclasses import replace

    ports = in_specify(harness, lambda _c: stop("malformed"))
    advance(harness.repo, 42, ports=harness.ports(**ports))
    entries = harness.ledger.fold()
    at = next(i for i, e in enumerate(entries) if e.kind == "debit_move")
    charged = max(i for i, e in enumerate(entries[:at]) if e.kind == "debit")
    plan = replace(entries[charged], fields={**entries[charged].fields, "budget": "plan"})
    bound = next(i for i, e in enumerate(entries) if e.kind == "story_bound")
    none_left = dict(entries[bound].fields)
    none_left["ceilings"] = {**none_left["ceilings"], MALFORMED: 0}
    fold_budget(entries)
    for index, entry in ((charged, plan), (bound, replace(entries[bound], fields=none_left))):
        with pytest.raises(ValueError, match="invalid_debit_move"):
            fold_budget([*entries[:index], entry, *entries[index + 1 :]])


def test_the_run_loop_waits_before_it_tries_an_outage_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.actions import registry
    from verdict.story_lifecycle.controller import StoryResult

    slept: list[float] = []
    results = iter(
        [
            StoryResult(StoryState.SPECIFY, "s", 15.0),
            StoryResult(StoryState.SPECIFY, "s", 30.0),
            StoryResult(StoryState.WAIT_APPROVAL, "s"),
        ]
    )
    monkeypatch.setattr(registry, "verdict_home", lambda: tmp_path)
    monkeypatch.setattr("verdict.story_run.build_ports", lambda *_a, **_k: object())
    monkeypatch.setattr(controller, "advance", lambda *_a, **_k: next(results))
    monkeypatch.setattr(registry.time, "sleep", slept.append)
    registry._action_story_run(number=7)
    assert slept == [15.0, 30.0]


def terminal(**fields: Any) -> Any:
    return SimpleNamespace(**{"ok": False, "output": "", "error": "", **fields})


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (terminal(status_code=429, error="slow down"), "infrastructure"),
        (terminal(status_code=503), "infrastructure"),
        (terminal(error="timeout"), "infrastructure"),
        (terminal(error="transport: connection reset"), "infrastructure"),
        (terminal(error="no_final_answer", stop_reason="length"), "malformed"),
        (terminal(error="malformed: <html>"), "malformed"),
        (terminal(error="empty_output"), "malformed"),
        (terminal(status_code=401, error="timeout"), ""),
        (terminal(status_code=402), ""),
        (terminal(status_code=403, error="malformed"), ""),
        (terminal(error="model_mismatch"), ""),
        (terminal(error="model_mismatch", stop_reason="length"), ""),
        (terminal(error="empty_output", served_check={"status": "mismatch"}), ""),
        (terminal(error="empty_output", served_check={"status": "match"}), "malformed"),
        (terminal(error="something new"), ""),
        (terminal(output="timeout: please retry, status 429"), ""),
        (terminal(ok=True, output="malformed"), ""),
    ],
)
def test_failures_are_classed_from_typed_fields_never_from_model_text(
    reply: Any, expected: str
) -> None:
    assert sd._recovery_class(reply) == expected
    if not reply.ok:
        assert sd._classify_failed_drafter_call(reply).recovery == expected


def loop(outcomes: list[sd._DraftOutcome], revisions: int) -> sd._DraftOutcome:
    replies = iter(outcomes)
    _, problem = sd._run_revision_loop(
        "p", draft=lambda _p, _b: (None, next(replies)), gates=[], max_revisions=revisions
    )
    assert problem is not None
    return problem


def test_an_attempt_that_met_a_real_defect_is_not_refunded_as_an_outage() -> None:
    bad_json = sd._DraftOutcome("draft_unparseable", "invalid_json", recovery="malformed")
    outage = sd._DraftOutcome("route_unavailable", "drafter_quota", recovery="infrastructure")
    defect = sd._DraftOutcome("shape_invalid", "missing section")
    assert loop([bad_json, bad_json], 1).recovery == "malformed"
    assert loop([bad_json, outage], 2).recovery == "infrastructure"
    assert loop([defect, outage], 2).recovery == ""
    assert loop([defect, bad_json], 1).recovery == ""


def test_reviewer_replies_that_are_no_verdict_differ_from_a_negative_review() -> None:
    verdict = SimpleNamespace(status="FAIL", findings=["gap"], findings_lost=0, detail="fix")
    lost = SimpleNamespace(
        status="FAIL", findings=["review_unparseable_or_failed"], findings_lost=1,
        detail="", recovery="malformed",
    )  # fmt: skip
    negative, unusable = (sd._evaluate_review_result(r) for r in (verdict, lost))
    assert negative is not None and unusable is not None
    assert (negative.recovery, unusable.recovery) == ("", "malformed")
    for raw in ("{", "[]", '{"blocking": "x"}'):
        problem = sd._evaluate_builder_payload(raw)
        assert problem is not None and problem.recovery == "malformed"
    blocked = sd._evaluate_builder_payload('{"blocking": ["timeout"]}')
    assert blocked is not None and blocked.recovery == ""


def test_a_provider_failure_returns_the_draft_attempt_but_not_its_calls(tmp_path: Path) -> None:
    seen: list[int] = []

    def outage(allowance: Any) -> sd._DraftOutcome:
        seen.append(allowance.calls)
        allowance.record_call()
        return sd._DraftOutcome("route_unavailable", "x", recovery="infrastructure")

    for _ in range(12):
        reserve(tmp_path, outage, lambda: 0.0)
    assert seen == list(range(24, 12, -1))
