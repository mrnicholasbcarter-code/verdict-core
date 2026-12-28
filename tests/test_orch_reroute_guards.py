"""One test per guard in the bounded worker-reroute continuation (#1461, review M3).

``EligibilityLadder._continue_deferred_confirmation`` walks the routes the first
pass had to defer. Each guard below has exactly one test that fails when that
guard alone is removed. The runtime's "a send really happened in the last
attempt" guard has one test per half of its condition.

Every ladder test uses the same shape: the first pass probes ``cc/r0`` (one probe
allowed) and defers ``cc/r1``; the test then changes one fact between the two
passes by wrapping ``_continue_deferred_confirmation`` and asserts that the
deferred route is never sent.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.test_orch_eligibility import NOW, REQ
from tests.test_orch_reroute_confirmations import _batch, _capped_ladder, _ladder, _recording_batch
from tests.test_orch_runtime import Events
from tests.test_orch_serve_denial_runtime import REFUSED, TWIN, RefusingExecutor, RerouteSelector
from tests.test_orch_serve_denial_runtime import repo as repo
from verdict.admission import AdmissionBypassError
from verdict.orchestration.contracts import (
    PROBE_BUDGET_EXHAUSTED,
    CapacityClass,
    EligibilityStage,
    FailureClassification,
    RouteVerdict,
    RunOutcome,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.health_cache import HealthCache, ProbeResult
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.reroute_confirmation import ProbeObservation, RerouteConfirmations
from verdict.orchestration.runtime import DagRuntime, RuntimePolicy
from verdict.orchestration.verified_refresh import _JobLock
from verdict.subagent_selection import HealthResult

ROUTES = ["cc/r0", "cc/r1"]


def _first_pass_fails(_route: str) -> HealthResult:
    return HealthResult(False, "rate_limited")


def _between_passes(ladder: Any, mutate: Any) -> None:
    """Run ``mutate`` after the first pass and before the continuation."""
    original = ladder._continue_deferred_confirmation

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        mutate()
        return original(*args, **kwargs)

    ladder._continue_deferred_confirmation = wrapped


def _count_reassessments(ladder: Any) -> list[str]:
    """Record every ``_assess`` made from the moment the continuation starts."""
    seen: list[str] = []
    original = ladder._continue_deferred_confirmation

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        assess = ladder._assess

        def counting(route_id: str, *a: Any, **k: Any) -> Any:
            seen.append(route_id)
            return assess(route_id, *a, **k)

        ladder._assess = counting
        return original(*args, **kwargs)

    ladder._continue_deferred_confirmation = wrapped
    return seen


def _verdict(verdicts: Any, route: str) -> Any:
    return {v.route_id: v for v in verdicts}[route]


@pytest.fixture(autouse=True)
def _subscription(billing_overlay_subscription: Any) -> None:
    billing_overlay_subscription([("cc", "oauth")])


def test_guard_1_inactive_selection_stops_the_loop(tmp_path: Path) -> None:
    """An inactive selection must stop before any further reassessment.

    The batch refuses a send on its own once cancelled, so the guard is only
    visible in the work it spares: no route is reassessed or re-scored.
    """
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    state = {"cancelled": False}
    batch = _batch(
        tmp_path,
        probe=_recording_batch(tmp_path / "unused", sent)._probe,
        cancelled=lambda: state["cancelled"],
    )
    reassessed = _count_reassessments(ladder)
    _between_passes(ladder, lambda: state.update(cancelled=True))
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0
    assert reassessed == []


def test_guard_2_a_provider_blocked_in_the_first_pass_is_not_sent(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)

    def block_provider(*args: Any, **kwargs: Any) -> Any:
        args[5]["cc"] = "2999-01-01T00:00:00Z"  # the ``blocked`` map
        return original(*args, **kwargs)

    original = ladder._continue_deferred_confirmation
    ladder._continue_deferred_confirmation = block_provider
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0


def _write_cooldown_to_disk(ladder: Any) -> None:
    state = json.loads(ladder._state_path.read_text(encoding="utf-8"))
    state.setdefault("cooldowns", {})["route:cc/r1"] = {
        "until": "2999-01-01T00:00:00Z",
        "category": "rate_limited",
    }
    ladder._state_path.write_text(json.dumps(state), encoding="utf-8")


def test_guard_3_dispatch_blocker_is_consulted_at_confirmation_time(tmp_path: Path) -> None:
    """A cooldown written after the first pass must stop the send."""
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    _between_passes(ladder, lambda: _write_cooldown_to_disk(ladder))
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0


def test_guard_5_a_cooldown_only_dispatch_blocker_sees_is_reported(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """``_assess`` keys the provider cooldown by the connection's raw name.

    A route owned by ``devin-cli-agentic`` aliases to ``devin-cli``, but its only
    connection is named ``devin-cli-agentic``. ``_assess`` falls back to that raw
    name; ``dispatch_blocker`` keeps the alias. A ``provider:devin-cli`` cooldown
    is therefore visible to the blocker alone.
    """
    billing_overlay_subscription([("devin-cli-agentic", "oauth")])
    sent: list[str] = []
    owners = {"dv/r0": "devin-cli-agentic", "dv/r1": "devin-cli-agentic"}
    ladder = _ladder(tmp_path, ["dv/r0", "dv/r1"], owners=owners, first_pass=_first_pass_fails)
    batch = _recording_batch(tmp_path, sent)

    def cool_the_alias() -> None:
        ladder._state["cooldowns"]["provider:devin-cli"] = {
            "until": "2999-01-01T00:00:00Z",
            "category": "rate_limited",
        }

    _between_passes(ladder, cool_the_alias)
    assert ladder._assess("dv/r1", REQ, NOW).failed_stage is None
    cool_the_alias()
    assert ladder._assess("dv/r1", REQ, NOW).failed_stage is None, "_assess cannot see it"
    assert ladder.dispatch_blocker("dv/r1", now=NOW) == "provider:devin-cli"
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0
    verdict = _verdict(verdicts, "dv/r1")
    assert verdict.reason == "cooldown"
    assert verdict.failed_stage is EligibilityStage.AVAILABLE


def test_guard_4_losing_admission_between_the_passes_is_caught_by_assess(tmp_path: Path) -> None:
    """Only ``_assess`` sees run exclusion and admission; ``dispatch_blocker`` does not."""
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    _between_passes(ladder, lambda: ladder.exclude_for_run("cc/r1", "serve_denied:x"))
    assert ladder.dispatch_blocker("cc/r1", now=NOW) is None, "the blocker cannot see it"
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0
    assert _verdict(verdicts, "cc/r1").reason.startswith("admission:")


def test_guard_4_a_route_that_left_the_harness_is_caught_by_assess(tmp_path: Path) -> None:
    """A second ``_assess``-only fact: the harness inventory no longer lists the route."""
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    visible = {"cc/r1": True}
    ladder._harness_visible = lambda route: visible.get(route, True)
    _between_passes(ladder, lambda: visible.update({"cc/r1": False}))
    assert ladder.dispatch_blocker("cc/r1", now=NOW) is None, "the blocker cannot see it"
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0
    assert _verdict(verdicts, "cc/r1").reason == "not_harness_visible"


def test_guard_6_a_route_that_became_metered_is_not_sent(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    original = ladder._capacity_class
    state = {"second_pass": False}

    def metered(*args: Any, **kwargs: Any) -> Any:
        capacity, label, evidence = original(*args, **kwargs)
        if state["second_pass"] and kwargs.get("route_id", args[2] if len(args) > 2 else "") == (
            "cc/r1"
        ):
            return CapacityClass.METERED, label, "billing_overlay_metered:new"
        return capacity, label, evidence

    ladder._capacity_class = metered
    _between_passes(ladder, lambda: state.update(second_pass=True))
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0


def test_guard_7_a_route_at_capacity_is_not_sent(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    _between_passes(ladder, lambda: setattr(ladder, "_load", lambda _r: ladder._max_per_route))
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0
    assert _verdict(verdicts, "cc/r1").reason == "at_capacity"


def _cached_ladder(tmp_path: Path, routes: list[str]) -> tuple[Any, HealthCache]:
    cache = HealthCache(tmp_path / "health-cache.json")
    return _ladder(tmp_path, routes, first_pass=_first_pass_fails, cache=cache), cache


def test_guard_8_a_live_refresh_lease_stops_the_send(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder, cache = _cached_ladder(tmp_path, ROUTES)
    batch = _recording_batch(tmp_path, sent)
    lease = _JobLock(cache.path.parent / "verified-refresh.lock")
    try:
        _between_passes(ladder, lambda: lease.acquire() or pytest.fail("lease not taken"))
        chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    finally:
        lease.release()
    assert chosen is None
    assert sent == [] and batch.requests == 0
    assert _verdict(verdicts, "cc/r1").reason == "lease_held"


def test_guard_9_the_batch_is_reserved_once_for_the_whole_loop(tmp_path: Path) -> None:
    """Reserving again for the second route would be refused and end the loop."""
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ["cc/r0", "cc/r1", "cc/r2"], _first_pass_fails)
    batch = _recording_batch(tmp_path, sent, healthy=False)
    reserves: list[bool] = []
    reserve = batch.reserve
    batch.reserve = lambda *a, **k: reserves.append(True) or reserve(*a, **k)
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert reserves == [True]
    assert sent == ["cc/r1", "cc/r2"]


def test_guard_9_a_refused_reservation_ends_the_loop(tmp_path: Path) -> None:
    """A refusal stops the loop; the later routes are not even reassessed."""
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ["cc/r0", "cc/r1", "cc/r2"], _first_pass_fails)
    assert _batch(tmp_path).reserve(1, 2), "another batch already holds the run claim"
    batch = _recording_batch(tmp_path, sent)
    reassessed = _count_reassessments(ladder)
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None and sent == []
    assert reassessed == ["cc/r1"], "r2 must be left alone once the reservation is refused"


def test_guard_10_a_route_the_batch_declines_is_skipped(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ["cc/r0", "cc/r1", "cc/r2"], _first_pass_fails)
    batch = _recording_batch(tmp_path, sent)
    batch._attempted.add("cc/r1")  # confirm() answers None for a route already sent
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is not None and chosen.route_id == "cc/r2"
    assert sent == ["cc/r2"]


def test_guard_11_a_newer_negative_overrides_a_healthy_probe(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder, cache = _cached_ladder(tmp_path, ROUTES)

    async def probe(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        newer = HealthCache(cache.path)
        newer.record(
            route,
            ProbeResult(category="rate_limited", chat_ok=False, tool_ok=False),
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        newer.save()
        return ProbeObservation(HealthResult(True, "healthy"), 32)

    batch = _batch(tmp_path, probe=probe)
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert sent == ["cc/r1"]
    assert chosen is None
    assert _verdict(verdicts, "cc/r1").reason == "newer_negative"


def test_guard_12_an_unhealthy_confirmation_is_not_chosen(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _recording_batch(tmp_path, sent, healthy=False)
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert sent == ["cc/r1"]
    assert chosen is None
    assert _verdict(verdicts, "cc/r1").failed_stage is EligibilityStage.HEALTHY


def test_guard_13_a_confirmed_route_must_be_launchable(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    ladder._record_confirmation = lambda *a, **k: None  # confirmation never reached admission
    batch = _recording_batch(tmp_path, sent)
    with pytest.raises(AdmissionBypassError):
        ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert sent == ["cc/r1"]


def _run_with(repo: Path, error: str, selector: Any, events: Any) -> RunOutcome:
    """``_run`` from the denial tests, but with the caller's event sink."""
    import asyncio

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-denial",
        graph=WorkGraph("g", (node,)),
        selector=selector,
        executor=RefusingExecutor(error),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=None,
        policy=RuntimePolicy(
            require_review=False, run_repo_gates=False, allow_reroute_confirmations=True
        ),
        now=lambda: NOW,
    )
    return asyncio.run(runtime.run()).outcome


def _drive(
    repo: Path,
    selector: Any,
    *,
    attempt: int = 1,
    dispatched: int = 1,
    reroute: bool = True,
    ceiling: int | None = None,
) -> tuple[RunOutcome, Events]:
    """Run one node; ``reroute`` seeds a previous round that ended in REROUTE.

    ``attempt`` and ``dispatched_attempt`` are seeded so each half of the runtime
    guard can be false on its own.
    """
    import asyncio

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    events = Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-guards",
        graph=WorkGraph("g", (node,)),
        selector=selector,
        executor=RefusingExecutor("unused"),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=None,
        policy=RuntimePolicy(
            require_review=False, run_repo_gates=False, allow_reroute_confirmations=True
        ),
        now=lambda: NOW,
    )
    run = runtime.nodes["a"]
    run.attempt, run.dispatched_attempt = attempt, dispatched
    run.escalation_tier_ceiling = ceiling
    if reroute:
        run.failures.append(FailureClassification("rate_limited", "REROUTE", 0, "route", "seed"))
    return asyncio.run(runtime.run()).outcome, events


def _batches_built(repo: Path, *, attempt: int, dispatched: int) -> int:
    selector = RerouteSelector(["cc/x"], batch=None)  # type: ignore[arg-type]
    outcome, _ = _drive(repo, selector, attempt=attempt, dispatched=dispatched)
    assert outcome is RunOutcome.COMPLETE
    return selector.factories


def test_runtime_guard_a_real_reroute_dispatch_builds_the_batch(repo: Path) -> None:
    """Control: with both halves true the batch is built, so the next two tests can fail."""
    assert _batches_built(repo, attempt=1, dispatched=1) == 1


def test_runtime_guard_dispatched_attempt_must_equal_the_attempt(repo: Path) -> None:
    """The last REROUTE was recorded without a send in this attempt (e.g. permit_denied)."""
    assert _batches_built(repo, attempt=2, dispatched=1) == 0


def test_runtime_guard_dispatched_attempt_must_be_positive(repo: Path) -> None:
    """Nothing was ever sent, so a REROUTE failure on record is not a provider failure."""
    assert _batches_built(repo, attempt=0, dispatched=0) == 0


# --------------------------------------------------------------------------- L5
def test_fence_bound_holds_against_a_writer_holding_the_real_event_log_lock(repo: Path) -> None:
    """A stalled audit append holds ``EventLog._lock``; cancelling must still return.

    The earlier stall test used a fake ``Events`` with no lock, so the cleanup
    event the runtime writes after a failed fence never contended with the
    stalled writer. Here the writer stalls inside ``EventLog.emit`` with the real
    lock held, and the cancelled selection must still unwind within its bound.
    """
    import asyncio
    import threading
    import time

    from verdict.orchestration.contracts import TaskRequirements
    from verdict.orchestration.receipt import EventLog
    from verdict.orchestration.reroute_confirmation import RerouteConfirmations

    run_dir = repo.parent / "run-l5"
    run_dir.mkdir(exist_ok=True)
    stall, release, entered = threading.Event(), threading.Event(), threading.Event()

    def clock() -> datetime:
        if stall.is_set() and threading.current_thread().name == "verdict-reroute-select":
            entered.set()
            release.wait(10)
        return NOW

    log = EventLog(run_dir / "events.jsonl", clock=clock)

    class StalledWriter(RerouteSelector):
        def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
            assert reroute.reserve(1, 1)
            stall.set()
            reroute.finish("exhausted")  # stalls inside EventLog.emit, lock held
            return None, ()

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=WorkGraph("g", (node,)),
        selector=StalledWriter([REFUSED, TWIN], batch=None),
        executor=RefusingExecutor("unused"),
        classifier=FailureIntelligence(),
        events=log,
        prompt_for=lambda n, cwd: n.objective,
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False),
        now=lambda: NOW,
    )
    batch = RerouteConfirmations(
        run_dir, "a", log.emit, remaining_seconds=lambda: 30.0, cancelled=lambda: False
    )
    elapsed: list[float] = []

    async def drive() -> None:
        task = asyncio.ensure_future(
            runtime._select_reroute("a", TaskRequirements.for_node(node), batch)
        )
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.05)
        assert entered.is_set(), "the writer never stalled"
        started = time.monotonic()
        task.cancel()
        try:
            await asyncio.wait_for(task, 6)
        except asyncio.CancelledError:
            pass
        finally:
            elapsed.append(time.monotonic() - started)

    runner = threading.Thread(target=lambda: asyncio.run(drive()), daemon=True)
    runner.start()
    try:
        runner.join(8)
        assert not runner.is_alive(), "cancellation hung behind the stalled EventLog writer"
        assert elapsed and elapsed[0] < 3.0, f"unwound in {elapsed}s; the bound is about 1s"
    finally:
        release.set()
        runner.join(5)


# ------------------------------------------------------------------ L2, L3, L6
CAP_VERDICT = RouteVerdict(
    "cc/r1", "cc", EligibilityStage.TASK_ELIGIBLE, None, PROBE_BUDGET_EXHAUSTED
)


class _FixedSelector(RerouteSelector):
    """Answers every reroute selection with ``considered`` and no route."""

    confirmation_cap: int

    def __init__(self, considered: tuple[Any, ...], batch: Any, cap: int | None = None) -> None:
        super().__init__(["cc/x"], batch=batch)
        self.considered = considered
        self.stop: str | None = None
        if cap is not None:
            self.confirmation_cap = cap

    def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
        if self.stop is not None:
            reroute.stop_reason = self.stop  # what a real selection leaves behind
        return None, self.considered

    def select(self, requirements: Any, *, now: Any) -> Any:
        return None, self.considered


def _real_batch(repo: Path, **kwargs: Any) -> RerouteConfirmations:
    run_dir = repo.parent / "run-guards"
    run_dir.mkdir(exist_ok=True)
    kwargs.setdefault("remaining_seconds", lambda: 30.0)
    kwargs.setdefault("cancelled", lambda: False)
    from verdict.orchestration.receipt import EventLog

    return RerouteConfirmations(run_dir, "a", EventLog(run_dir / "events.jsonl").emit, **kwargs)


def _failure(events: Events) -> dict[str, Any]:
    return events.of("failure", "a")[-1]


def test_l2_a_deadline_that_ends_the_batch_is_named_not_pool_exhausted(repo: Path) -> None:
    batch = _real_batch(repo, remaining_seconds=lambda: 0.0)
    outcome, events = _drive(repo, _FixedSelector((), batch))
    assert outcome is RunOutcome.BLOCKED
    failure = _failure(events)
    assert failure["category"] == "deadline"
    assert "deadline" in failure["evidence"] and "pool_exhausted" not in failure["evidence"]


def test_l2_a_cancelled_batch_is_named_not_pool_exhausted(repo: Path) -> None:
    batch = _real_batch(repo, cancelled=lambda: True)
    outcome, events = _drive(repo, _FixedSelector((), batch))
    assert outcome is RunOutcome.BLOCKED
    failure = _failure(events)
    assert failure["category"] == "cancelled"
    assert "cancelled" in failure["evidence"]


def test_l2_an_active_batch_with_an_empty_pool_stays_pool_exhausted(repo: Path) -> None:
    outcome, events = _drive(repo, _FixedSelector((), _real_batch(repo)))
    assert outcome is RunOutcome.BLOCKED
    assert _failure(events)["category"] == "pool_exhausted"


def test_l3_a_batch_that_never_reserved_is_said_to_be_unreserved(repo: Path) -> None:
    batch = _real_batch(repo)
    _, events = _drive(repo, _FixedSelector((CAP_VERDICT,), batch))
    failure = _failure(events)
    assert failure["category"] == "probe_budget_exhausted"
    assert "(not_reserved)" in failure["evidence"], failure["evidence"]
    assert "()" not in failure["evidence"]


def test_l3_a_reason_left_by_an_earlier_round_is_not_reported(repo: Path) -> None:
    """The batch outlives its round; this round never used it."""
    batch = _real_batch(repo)
    batch.stop_reason = "request_limit"  # what the previous round left behind
    selector = _FixedSelector((CAP_VERDICT,), batch)
    import asyncio

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    events = Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-guards",
        graph=WorkGraph("g", (node,)),
        selector=selector,
        executor=RefusingExecutor("unused"),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: n.objective,
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False),
        now=lambda: NOW,
    )
    runtime.nodes["a"].reroute_batch = batch  # no REROUTE failure on record: not a reroute round
    asyncio.run(runtime.run())
    evidence = _failure(events)["evidence"]
    assert "request_limit" not in evidence, evidence
    assert "not_authorized" in evidence


def test_l3_a_reason_the_batch_set_this_round_is_reported(repo: Path) -> None:
    batch = _real_batch(repo)
    selector = _FixedSelector((CAP_VERDICT,), batch)
    selector.stop = "request_limit"
    _, events = _drive(repo, selector)
    assert "(request_limit)" in _failure(events)["evidence"]


def test_l6_a_disabled_confirmation_cap_is_not_reported_as_a_spent_budget(repo: Path) -> None:
    selector = _FixedSelector((CAP_VERDICT,), None, cap=0)
    outcome, events = _drive(repo, selector, reroute=False)
    assert outcome is RunOutcome.BLOCKED
    failure = _failure(events)
    assert failure["category"] == "pool_exhausted"
    assert "probe_budget_exhausted" not in failure["evidence"]
    assert "not_authorized" not in failure["evidence"]
    assert "--no-confirm" in failure["evidence"]


def test_l6_a_spent_cap_above_zero_is_still_reported(repo: Path) -> None:
    selector = _FixedSelector((CAP_VERDICT,), None, cap=1)
    _, events = _drive(repo, selector, reroute=False)
    failure = _failure(events)
    assert failure["category"] == "probe_budget_exhausted"
    assert "(not_authorized)" in failure["evidence"]


def test_l6_the_ladder_exposes_its_confirmation_cap(tmp_path: Path) -> None:
    assert _ladder(tmp_path, ROUTES, max_probes=0).confirmation_cap == 0
    assert _ladder(tmp_path / "b", ROUTES, max_probes=3).confirmation_cap == 3


# ------------------------------------------------------------------------- L4
async def _probe_error(status: int, body: str, route: str = "cc/wanted") -> Any:
    import httpx

    from verdict.orchestration.reroute_confirmation import openai_reroute_probe

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield body.encode()

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status,
                headers={"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"},
                stream=Stream(),
            )

    out = await openai_reroute_probe("http://127.0.0.1:20128/v1", transport=Transport())(
        route, 5.0, 8192, lambda: False
    )
    assert out.result is not None, out.stop_reason
    assert not out.result.healthy
    return out.result


async def test_l4_a_catalog_stale_body_becomes_the_fixed_flag_only() -> None:
    result = await _probe_error(
        400, "model SECRET-MODEL-7 is not available in the active live catalog; token=SECRET-TOKEN"
    )
    assert result.error_message == "not available in the active live catalog"
    assert "SECRET" not in result.error_message


async def test_l4_a_key_limit_body_becomes_the_fixed_flag_only() -> None:
    result = await _probe_error(403, "[x] [403]: Key limit exceeded (total limit). org=SECRET-ORG")
    assert result.error_message == "key limit exceeded"
    assert "SECRET" not in result.error_message


async def test_l4_an_unrecognised_body_publishes_nothing() -> None:
    result = await _probe_error(500, "internal error: SECRET-STACK-TRACE")
    assert result.error_message == ""


def test_l4_the_flags_keep_catalog_stale_scoping_working(tmp_path: Path) -> None:
    from tests.test_bod418_gaps import _conn, _row
    from verdict.orchestration.eligibility import EligibilityLadder

    ladder = EligibilityLadder(
        [_row("cc/wanted", owned_by="cc")],
        [_conn("cc", "oauth")],
        lambda _r: None,
        tmp_path / "state.json",
    )
    flagged = HealthResult(
        False, "bad_request", 400, error_message="not available in the active live catalog"
    )
    ladder._record_health("cc/wanted", flagged, NOW)
    entry = ladder._state["health"]["cc/wanted"]
    assert entry["category"] == "catalog_stale"


def test_l4_the_flags_keep_key_limit_scoping_route_only(tmp_path: Path) -> None:
    from tests.test_bod418_gaps import FREE_A, FREE_B, PAID, _conn, _free_set, _row
    from verdict.orchestration.eligibility import EligibilityLadder

    def cooldowns(message: str) -> dict[str, Any]:
        ladder = EligibilityLadder(
            [_row(PAID), _row(FREE_A), _row(FREE_B)],
            [_conn()],
            lambda _r: None,
            tmp_path / f"state-{bool(message)}.json",
            openrouter_free_set=_free_set(),
        )
        ladder._record_health(
            PAID,
            HealthResult(False, "permission", 403, error_message=message),
            NOW,
            provider="openrouter",
        )
        return dict(ladder._state.get("cooldowns", {}))

    flagged = cooldowns("key limit exceeded")
    assert "provider:openrouter" not in flagged and "pool:openrouter" not in flagged, flagged
    unflagged = cooldowns("")  # what a probe that drops the text used to hand over
    assert "provider:openrouter" in unflagged or "pool:openrouter" in unflagged, unflagged


# ------------------------------------------------------------------ N1, N2, N6
def _spent_batch(repo: Path) -> RerouteConfirmations:
    """A batch an earlier round reserved and finished, whose 120 s window is gone."""
    import time

    batch = _real_batch(repo)
    assert batch.reserve(8, 1)
    batch.finish("selected")
    batch._deadline = time.monotonic() - 1
    return batch


def test_n1_a_spent_confirmation_window_does_not_relabel_an_empty_pool(repo: Path) -> None:
    """A replacement worker may run past the window; the next round still found no pool."""
    batch = _spent_batch(repo)
    assert batch.inactive_reason() == ""
    _, events = _drive(repo, _FixedSelector((), batch))
    failure = _failure(events)
    assert failure["category"] == "pool_exhausted"
    assert "deadline" not in failure["evidence"]


def test_n1_an_inactive_stop_is_appended_to_the_reason_not_substituted(repo: Path) -> None:
    batch = _real_batch(repo, cancelled=lambda: True)
    _, events = _drive(repo, _FixedSelector((CAP_VERDICT,), batch, cap=0))
    failure = _failure(events)
    assert failure["category"] == "pool_exhausted"  # cap 0 wins, the reason is kept
    inactive = _real_batch(repo, cancelled=lambda: True)
    _, events = _drive(repo, _FixedSelector((), inactive))
    evidence = _failure(events)["evidence"]
    assert "; reroute selection stopped (cancelled)" in evidence, evidence


def test_n2_a_stop_reason_from_an_earlier_round_is_not_quoted_on_a_reroute_round(
    repo: Path,
) -> None:
    """The batch outlives its round; a reroute round that sends nothing set no reason."""
    batch = _real_batch(repo)
    assert batch.reserve(8, 1)
    batch.finish("selected")  # stop_reason is now "selected" from the earlier round
    assert batch.stop_reason
    _, events = _drive(repo, _FixedSelector((CAP_VERDICT,), batch))
    evidence = _failure(events)["evidence"]
    assert f"({batch.stop_reason})" not in evidence, evidence
    assert "(no_stop_this_round)" in evidence


def test_n6_a_cleanup_write_after_run_finished_is_dropped(repo: Path) -> None:
    """An abandoned cleanup thread must not append after ``run_finished``."""
    import asyncio

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    events = Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-n6",
        graph=WorkGraph("g", (node,)),
        selector=RerouteSelector(["cc/x"], batch=None),  # type: ignore[arg-type]
        executor=RefusingExecutor("unused"),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: n.objective,
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False),
        now=lambda: NOW,
    )

    async def scenario() -> None:
        await runtime.run()
        # A cleanup write that was abandoned earlier and only now gets to run.
        await runtime._emit_cleanup("a", state="CLEANUP_UNKNOWN", audit_drained=False)
        await asyncio.sleep(0.2)

    asyncio.run(scenario())
    kinds = [row["type"] for row in events.rows]
    assert "run_finished" in kinds
    assert "controller" not in kinds[kinds.index("run_finished") + 1 :], kinds


def test_n6_a_cleanup_write_before_run_finished_is_kept(repo: Path) -> None:
    import asyncio

    events = Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-n6b",
        graph=WorkGraph(
            "g",
            (
                WorkNode(
                    "a",
                    "write a",
                    owned_files=("a.txt",),
                    verification_command=("sh", "-c", "test -f a.txt"),
                ),
            ),
        ),
        selector=RerouteSelector(["cc/x"], batch=None),  # type: ignore[arg-type]
        executor=RefusingExecutor("unused"),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: n.objective,
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False),
        now=lambda: NOW,
    )
    asyncio.run(runtime._emit_cleanup("a", state="CLEANUP_UNKNOWN", audit_drained=False))
    assert [r["state"] for r in events.of("controller", "a")] == ["CLEANUP_UNKNOWN"]


# ------------------------------------------------------------------------- N3
def test_n3_a_reservation_is_refused_when_the_event_log_already_holds_a_batch(
    tmp_path: Path,
) -> None:
    """The claim file is gone (a resumed run), but ``events.jsonl`` remembers the batch."""
    first = _batch(tmp_path)
    assert first.reserve(8, 2)
    (tmp_path / "reroute-confirmations.claim").unlink()
    second = _batch(tmp_path)
    assert not second.reserve(8, 2)
    assert second.stop_reason == "reservation_spent"


def test_n3_a_reservation_needs_a_first_pass_probe_and_a_deferred_route(tmp_path: Path) -> None:
    for name in "abc":
        (tmp_path / name).mkdir()
    assert not _batch(tmp_path / "a").reserve(0, 3), "no first-pass probe: not a spent budget"
    assert not _batch(tmp_path / "b").reserve(3, 0), "nothing deferred: nothing to confirm"
    assert _batch(tmp_path / "c").reserve(1, 1)


def test_n3_a_response_that_overruns_the_byte_budget_stops_the_batch(tmp_path: Path) -> None:
    from verdict.orchestration import reroute_confirmation as rc

    async def probe(route: str, *_a: Any) -> ProbeObservation:
        return ProbeObservation(HealthResult(True, "healthy"), rc._MAX_BYTES + 1)

    batch = _batch(tmp_path, probe=probe)
    assert batch.reserve(1, 2)
    assert batch.confirm("cc/r1", "cc") is None, "an overrun healthy answer is not trusted"
    assert batch.stop_reason == "response_byte_limit"


def test_n3_an_active_escalation_ceiling_takes_the_reroute_authority_away(repo: Path) -> None:
    """Escalation found nothing under its ceiling; the fallback is not a reroute round."""

    class NoEscalationRoute(RerouteSelector):
        def select(self, requirements: Any, *, now: Any) -> Any:
            if getattr(requirements, "escalation_max_tier", None) is not None:
                return None, ()
            return super().select(requirements, now=now)

    plain = NoEscalationRoute(["cc/x"], batch=None)  # type: ignore[arg-type]
    _drive(repo, plain)
    assert plain.factories == 1, "control: the same round does build a batch"
    escalating = NoEscalationRoute(["cc/x"], batch=None)  # type: ignore[arg-type]
    _drive(repo, escalating, ceiling=1)
    assert escalating.factories == 0


def test_n3_the_run_deadline_waits_for_node_tasks_before_run_finished(repo: Path) -> None:
    """Node tasks unwind (and write their cleanup events) before the run is finished."""
    import asyncio

    events = Events()

    class SlowExecutor(RefusingExecutor):
        async def run(self, prompt: str, **kwargs: Any) -> Any:
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0.05)  # a cleanup that takes a moment
                events.emit("controller", "a", state="WORKER_UNWOUND")

    node = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-deadline",
        graph=WorkGraph("g", (node,)),
        selector=RerouteSelector(["cc/x"], batch=None),  # type: ignore[arg-type]
        executor=SlowExecutor("unused"),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: n.objective,
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False, run_deadline_seconds=0.5),
        now=lambda: NOW,
    )
    result = asyncio.run(runtime.run())
    assert result.outcome is RunOutcome.BLOCKED
    states = [(r["type"], r.get("state")) for r in events.rows]
    assert ("controller", "WORKER_UNWOUND") in states, states
    assert states.index(("controller", "WORKER_UNWOUND")) < [t for t, _ in states].index(
        "run_finished"
    )


def test_n3_select_does_not_assess_when_the_selection_is_already_inactive(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    batch = _batch(
        tmp_path, probe=_recording_batch(tmp_path / "unused", sent)._probe, cancelled=lambda: True
    )
    reassessed = _count_reassessments(ladder)
    original = ladder._assess_all
    assessed: list[int] = []
    ladder._assess_all = lambda *a, **k: assessed.append(1) or original(*a, **k)
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert (chosen, verdicts) == (None, ())
    assert assessed == [] and reassessed == [] and sent == []


def test_n3_select_does_not_refresh_when_cancelled_before_the_refresh(tmp_path: Path) -> None:
    sent: list[str] = []
    ladder = _capped_ladder(tmp_path, ROUTES, _first_pass_fails)
    state = {"cancelled": False}
    batch = _batch(
        tmp_path,
        probe=_recording_batch(tmp_path / "unused", sent)._probe,
        cancelled=lambda: state["cancelled"],
    )
    refreshed: list[Any] = []
    ladder._refresh_hook = lambda ids, now: refreshed.append(ids) or {}
    original = ladder._assess_all

    def assess_then_cancel(*args: Any, **kwargs: Any) -> Any:
        out = original(*args, **kwargs)
        state["cancelled"] = True  # cancelled between assessing and refreshing
        return out

    ladder._assess_all = assess_then_cancel
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert refreshed == []
    assert sent == []


def test_n3_select_stops_probing_when_cancelled_mid_pass(tmp_path: Path) -> None:
    """The first route's probe cancels the selection; the second must not be probed."""
    probed: list[str] = []
    state = {"cancelled": False}

    def first_pass(route: str) -> HealthResult:
        probed.append(route)
        state["cancelled"] = True
        return HealthResult(False, "rate_limited")

    ladder = _ladder(tmp_path, ["cc/r0", "cc/r1", "cc/r2"], first_pass=first_pass, max_probes=3)
    batch = _batch(tmp_path, cancelled=lambda: state["cancelled"])
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert probed == ["cc/r0"], probed
