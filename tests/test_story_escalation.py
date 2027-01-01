"""Stalled story work moves only to stronger routes and keeps what was learned (#1725)."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from test_orch_escalation import EscalationSelector
from test_story_handoff import PASS, Classifier, Judge, Live, Worker, live  # noqa: F401

from verdict.orchestration.contracts import (
    CapacityClass,
    FailureClassification,
    ReviewResult,
    WorkerTerminal,
)
from verdict.orchestration.credential_pools import pool_of
from verdict.story_lifecycle.budget import restore_budget
from verdict.story_lifecycle.controller import clear_block
from verdict.story_lifecycle.handoff import HandoffBook, fold_handoffs
from verdict.story_lifecycle.machine import StoryState
from verdict.subagent_selection import CONTEXT_LENGTH_CATEGORY

WEAK, SAME, STRONG = "cc/weak", "cx/same", "gm/strong"


def _tiers(*routes: Any) -> EscalationSelector:
    return EscalationSelector(list(routes))


def _attempts(story: Live, name: str) -> list[tuple[str, str]]:
    child = fold_handoffs(story.ledger.fold())[0][name]
    return [(a["route_id"], a["status"].partition(":")[0]) for a in child["attempts"]]


def _events(story: Live, kind: str) -> list[dict[str, Any]]:
    runs = story.ledger.directory.parents[2] / "runs" / story.ledger.directory.name
    rows = [json.loads(line) for line in (runs / "events.jsonl").read_text().splitlines()]
    return [{**row["data"], "node_id": row.get("node_id")} for row in rows if row["type"] == kind]


def test_two_rejected_attempts_move_the_node_to_a_stronger_route(live: Live) -> None:  # noqa: F811
    live.knobs.update(
        selector=_tiers((WEAK, 2), (SAME, 2), (STRONG, 1)), bad={f"two@{WEAK}"}, attempts=4
    )
    assert live.go().state is StoryState.VERIFY
    assert _attempts(live, "one") == [(WEAK, "accepted")]
    assert _attempts(live, "two") == [(WEAK, "failed"), (WEAK, "failed"), (STRONG, "accepted")]
    (change,) = fold_handoffs(live.ledger.fold())[0]["two"]["decisions"]
    assert change == (
        f"attempt 3: escalated from {WEAK} (tier 2) to {STRONG} (tier 1) "
        "after failed: verification_failed"
    )


def test_the_story_stops_when_no_stronger_route_qualifies(live: Live) -> None:  # noqa: F811
    # SAME is healthy but no stronger; the only stronger route is pay-per-token.
    live.knobs.update(
        selector=_tiers((WEAK, 1), (SAME, 1), (STRONG, 0, CapacityClass.METERED)),
        bad={f"two@{WEAK}"},
        attempts=4,
    )
    assert live.go().state is StoryState.BLOCKED
    assert _attempts(live, "two") == [(WEAK, "failed"), (WEAK, "failed")]
    children, parent = fold_handoffs(live.ledger.fold())
    assert (
        "escalation_exhausted: no stronger route than cc/weak"
        in (children["two"]["blockers"][0]["detail"])
    )
    assert parent is not None and parent["phase"] == "blocked"
    (event,) = _events(live, "escalation_exhausted")
    assert event["reason"] == "at_strongest_tier"
    assert children["one"]["phase"] == "accepted"


def test_the_strongest_route_failing_is_the_end(live: Live) -> None:  # noqa: F811
    live.knobs.update(
        selector=_tiers((WEAK, 1), (STRONG, 0), (SAME, 0)),
        bad={f"two@{WEAK}", f"two@{STRONG}"},
        attempts=9,
    )
    assert live.go().state is StoryState.BLOCKED
    assert [r for r, _ in _attempts(live, "two")] == [WEAK, WEAK, STRONG]
    assert len(_events(live, "escalation_exhausted")) == 1


class _DiesOnEscalation(EscalationSelector):
    """Kills the coordinator after the rejections are saved and before the stronger send."""

    def select(self, requirements: Any, *, now: Any) -> Any:
        if requirements.escalation_max_tier is not None:
            os._exit(9)
        return super().select(requirements, now=now)


def test_a_killed_run_keeps_failures_routes_and_level(live: Live) -> None:  # noqa: F811
    routes = ((WEAK, 2), (SAME, 2), (STRONG, 1))
    prompts: list[str] = []
    live.knobs.update(selector=_tiers(*routes), bad={f"two@{WEAK}"}, attempts=4)
    live.die(selector=_DiesOnEscalation(list(routes)))
    live.knobs["prompts"] = prompts
    assert live.go().state is StoryState.VERIFY
    # The weak and same-level routes never come back, and node one never runs again.
    assert _attempts(live, "two") == [(WEAK, "failed"), (WEAK, "failed"), (STRONG, "accepted")]
    assert sum(line.startswith("one") for line in live.lines()) == 1
    (prompt,) = prompts
    assert "failed: verification_failed" in prompt and "attempt 2 on cc/weak" in prompt
    assert restore_budget(live.ledger).spent["execute"] == 2
    (event,) = _events(live, "escalation")
    assert event["from_route"] == WEAK


def test_exhaustion_after_a_restart_names_the_last_route(live: Live) -> None:  # noqa: F811
    routes = ((WEAK, 2), (SAME, 2))
    live.knobs.update(selector=_tiers(*routes), bad={f"two@{WEAK}"}, attempts=4)
    live.die(selector=_DiesOnEscalation(list(routes)))
    assert live.go().state is StoryState.BLOCKED
    child = fold_handoffs(live.ledger.fold())[0]["two"]
    assert f"no stronger route than {WEAK};" in child["blockers"][0]["detail"]


class _DiesAfterStrongFails(EscalationSelector):
    """Kills the coordinator once the failed stronger route is excluded, before the next send."""

    def select(self, requirements: Any, *, now: Any) -> Any:
        if STRONG in requirements.exclude_routes:
            os._exit(9)
        return super().select(requirements, now=now)


def test_a_route_that_failed_stays_excluded_after_a_crash(live: Live) -> None:  # noqa: F811
    routes = ((WEAK, 2), (STRONG, 1), (SAME, 1))
    live.knobs.update(selector=_tiers(*routes), bad={f"two@{WEAK}"}, fail_route=STRONG, attempts=5)
    live.die(selector=_DiesAfterStrongFails(list(routes)))
    assert live.go().state is StoryState.VERIFY
    # The failed route is not sent to again, and the weak one stays below the level.
    assert [r for r, _ in _attempts(live, "two")] == [WEAK, WEAK, STRONG, SAME]


def test_context_overflow_retry_is_not_reset_by_a_crash(
    live: Live,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live.knobs.update(selector=_tiers((WEAK, 2), (SAME, 2)), attempts=4)
    worker = Worker.run
    classify = Classifier.classify
    release = HandoffBook.release

    async def overflow(
        self: Any, prompt: str, *, route_id: str, cwd: Any, timeout_seconds: float
    ) -> Any:
        if cwd.name.startswith("two-a") and route_id == WEAK:
            return WorkerTerminal(ok=False, model=route_id, error="context overflow")
        return await worker(
            self, prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )

    def classify_overflow(self: Any, terminal: Any, *, now: Any) -> FailureClassification:
        if terminal.error == "context overflow":
            return FailureClassification(CONTEXT_LENGTH_CATEGORY, "REROUTE", 0, "none", "overflow")
        return classify(self, terminal, now=now)

    def die_after_release(book: HandoffBook, run: Any, reason: str) -> None:
        release(book, run, reason)
        if run.node.node_id == "two" and run.attempt == 1:
            os._exit(9)

    monkeypatch.setattr(Worker, "run", overflow)
    monkeypatch.setattr(Classifier, "classify", classify_overflow)
    with monkeypatch.context() as patch:
        patch.setattr(HandoffBook, "release", die_after_release)
        live.die()

    progress = fold_handoffs(live.ledger.fold())[0]["two"]["attempts"][-1]["progress"]
    assert progress["context_budget"] == 30_000
    assert progress["repacked_routes"] == [WEAK]
    assert live.go().state is StoryState.VERIFY
    assert [r for r, _ in _attempts(live, "two")] == [WEAK, WEAK, SAME]
    budgets = [
        event["budget_bytes"] for event in _events(live, "hydrate") if event["node_id"] == "two"
    ]
    assert budgets == [60_000, 30_000, 15_000]


@pytest.mark.parametrize("quota", [False, True])
def test_crash_immediately_after_failed_attempt_saves_exclusions(
    live: Live,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    quota: bool,
) -> None:
    routes = ((WEAK, 2), (STRONG, 1), (SAME, 1))
    live.knobs.update(selector=_tiers(*routes), bad={f"two@{WEAK}"}, fail_route=STRONG, attempts=5)
    release = HandoffBook.release
    classify = Classifier.classify

    def die_after_release(book: HandoffBook, run: Any, reason: str) -> None:
        release(book, run, reason)
        if run.route_id == STRONG:
            os._exit(9)

    def classify_quota(self: Any, terminal: Any, *, now: Any) -> FailureClassification:
        if quota and terminal.model == STRONG:
            return FailureClassification("quota_exhausted", "REROUTE", 3600, "provider", "quota")
        return classify(self, terminal, now=now)

    with monkeypatch.context() as patch:
        patch.setattr(HandoffBook, "release", die_after_release)
        patch.setattr(Classifier, "classify", classify_quota)
        live.die()

    progress = fold_handoffs(live.ledger.fold())[0]["two"]["attempts"][-1]["progress"]
    assert STRONG in progress["excluded_routes"]
    assert (pool_of(STRONG) in progress["excluded_pools"]) is quota
    assert live.go().state is StoryState.VERIFY
    assert [r for r, _ in _attempts(live, "two")] == [WEAK, WEAK, STRONG, SAME]


def test_a_worker_killed_after_the_escalated_send_is_not_repeated(live: Live) -> None:  # noqa: F811
    live.knobs.update(
        selector=_tiers((WEAK, 2), (SAME, 2), (STRONG, 1)), bad={f"two@{WEAK}"}, attempts=5
    )
    live.die(die_on=f"two@{STRONG}")
    sent = len(live.lines())
    assert live.go().state is StoryState.BLOCKED
    assert len(live.lines()) == sent
    child = fold_handoffs(live.ledger.fold())[0]["two"]
    assert child["blockers"][0]["code"] == "outcome_ambiguous"


def test_a_replaced_worker_cannot_review_after_a_restart(live: Live) -> None:  # noqa: F811
    asked: list[frozenset[str]] = []

    class Seen(Judge):
        async def review(self, **kwargs: Any) -> ReviewResult:
            asked.append(kwargs["exclude_routes"] | kwargs["exclude_families"])
            return PASS

    live.knobs.update(selector=_tiers((WEAK, 2), (STRONG, 1)), bad={f"one@{WEAK}"}, attempts=4)
    live.die(die_in_review=True)
    live.knobs["reviewer"] = Seen(live.log)
    live.go()
    assert {WEAK, STRONG} <= asked[0]


@pytest.mark.parametrize("attempts", [2, 3])
def test_a_cleared_block_keeps_the_level_and_the_attempt_limit(
    live: Live,  # noqa: F811
    attempts: int,
) -> None:
    live.knobs.update(selector=_tiers((WEAK, 2), (SAME, 2)), bad={f"two@{WEAK}"}, attempts=2)
    assert live.go().state is StoryState.BLOCKED
    clear_block(live.repo, 42, ports=live.ports, reason="added a stronger route")
    live.knobs.update(selector=_tiers((WEAK, 2), (SAME, 2), (STRONG, 1)), attempts=attempts)
    done = live.go().state is StoryState.VERIFY
    assert done is (attempts == 3)
    assert [r for r, _ in _attempts(live, "two")] == [WEAK, WEAK, STRONG][:attempts]
