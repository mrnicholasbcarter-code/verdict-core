"""The runtime's reaction to a ``verdict serve`` route denial (GitHub issue #1366, part 2).

A denial is classified ``route_denied``. A permanent code removes the route for every
node of the run; ``provider_unhealthy`` cools the id prefix; any other code cools the
route. Nothing is persisted: no cooldown event and no ``record_failure`` call.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.test_orch_runtime import NOW, Events, Executor, Selector
from verdict.orchestration import receipt
from verdict.orchestration.contracts import RunOutcome, WorkerTerminal, WorkGraph, WorkNode
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.reroute_confirmation import RerouteConfirmations
from verdict.orchestration.runtime import DagRuntime, RuntimePolicy

REFUSED = "claude/x"
TWIN = "cc/x"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


class HookSelector(Selector):
    """The test selector plus the two run-scoped hooks the real ladder has."""

    def __init__(self, routes: list[str]) -> None:
        super().__init__(routes)
        self.excluded: list[tuple[str, str]] = []
        self.cooled: list[tuple[str, float]] = []
        self.failures: list[str] = []

    def exclude_for_run(self, route_id: str, reason: str) -> None:
        self.excluded.append((route_id, reason))
        self.routes = [r for r in self.routes if r != route_id]

    def cool_for_run(self, key: str, seconds: float, *, now: datetime) -> None:
        self.cooled.append((key, seconds))

    def record_failure(self, route_id: str, failure: Any, *, now: datetime) -> None:
        self.failures.append(route_id)
        super().record_failure(route_id, failure, now=now)


class RefusingExecutor(Executor):
    """Returns ``error`` with status 503 for the refused route, else does the work."""

    def __init__(self, error: str) -> None:
        super().__init__({})
        self.error = error
        self.attempts: list[tuple[str, str]] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        self.attempts.append((prompt.split(":", 1)[0], route_id))
        if route_id == REFUSED:
            return WorkerTerminal(
                ok=False, model=route_id, harness="opencode", status_code=503, error=self.error
            )
        return await super().run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )


def _denial(code: str) -> str:
    return f"assigned route {REFUSED!r} denied: {code} (detail)"


class RerouteSelector(HookSelector):
    """HookSelector plus the ladder's reroute batch factory and continuation."""

    def __init__(self, routes: list[str], batch: Any) -> None:
        super().__init__(routes)
        self.batch = batch
        self.factories = 0
        self.continuation_calls = 0

    def new_reroute_confirmation(self, run_dir: Path, node_id: str, emit: Any, **_) -> Any:
        self.factories += 1
        return self.batch

    def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
        self.continuation_calls += 1
        # Drive the batch: reserve then confirm the first route not excluded.
        candidates = [r for r in self.routes if r not in requirements.exclude_routes]
        if candidates and reroute is not None:
            route = candidates[0]
            if reroute.reserve(1, 1):
                result = reroute.confirm(route, route.split("/")[0])
                if result is not None and result.healthy:
                    from verdict.orchestration.contracts import (
                        CapacityClass,
                        EligibilityStage,
                        RouteVerdict,
                    )

                    v = RouteVerdict(
                        route_id=route,
                        provider=route.split("/")[0],
                        reached=EligibilityStage.SELECTED,
                        failed_stage=None,
                        reason="selected",
                        capacity_class=CapacityClass.SUBSCRIPTION,
                        plan_label="",
                        cooldown_until=None,
                        rank=0,
                    )
                    return v, (v,)
        return self.select(requirements, now=now)


def _run(
    repo: Path, error: str, selector: Selector, *, allow_reroute: bool = False
) -> tuple[RunOutcome, Events, RefusingExecutor]:
    class DurableEvents(Events):
        def emit(self, type: str, node_id: str = "", **data: Any) -> None:
            writer.emit(type, node_id, **data)
            super().emit(type, node_id, **data)

    writer = receipt.EventLog(repo.parent / "run-denial" / "events.jsonl")
    events, executor = DurableEvents(), RefusingExecutor(error)
    node_a = WorkNode(
        "a", "write a", owned_files=("a.txt",), verification_command=("sh", "-c", "test -f a.txt")
    )
    node_b = WorkNode(
        "b",
        "write b",
        depends_on=("a",),
        owned_files=("b.txt",),
        verification_command=("sh", "-c", "test -f b.txt"),
    )
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-denial",
        graph=WorkGraph("g", (node_a, node_b)),
        selector=selector,
        executor=executor,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=None,
        policy=RuntimePolicy(
            require_review=False, run_repo_gates=False, allow_reroute_confirmations=allow_reroute
        ),
        now=lambda: NOW,
    )
    result = asyncio.run(runtime.run())
    return result.outcome, events, executor


def test_opt_in_reroute_uses_the_single_batch_and_keeps_default_off(repo: Path) -> None:
    from verdict.orchestration.reroute_confirmation import ProbeObservation
    from verdict.subagent_selection import HealthResult

    calls: list[str] = []

    async def probe(route: str, timeout: float, max_bytes: int, cancelled: Any) -> ProbeObservation:
        calls.append(route)
        return ProbeObservation(HealthResult(True, "healthy"), 32)

    denied = _denial("provider_unhealthy")
    off_batch = RerouteSelector([REFUSED], batch=None)  # type: ignore[arg-type]
    _run(repo, denied, off_batch)
    assert off_batch.factories == 0, "default off means no batch is ever built"

    class ProbingSelector(RerouteSelector):
        def new_reroute_confirmation(
            self, run_dir: Path, node_id: str, emit: Any, **kwargs: Any
        ) -> RerouteConfirmations:
            self.factories += 1
            self.batch = RerouteConfirmations(run_dir, node_id, emit, probe=probe, **kwargs)
            return self.batch

    selector = ProbingSelector([REFUSED, TWIN], batch=None)
    outcome, _, _ = _run(repo, denied, selector, allow_reroute=True)

    # The batch was built and the continuation path was exercised.
    assert selector.factories >= 1, "batch built for the reroute"
    assert selector.continuation_calls >= 1, "select_with_reroute was called"
    assert calls, "the batch probe was actually invoked"
    assert outcome is RunOutcome.COMPLETE, f"reroute resolved the node: {outcome}"


def test_default_reroute_reports_cap_exhaustion_without_sending(repo: Path) -> None:
    from verdict.orchestration.contracts import EligibilityStage, RouteVerdict

    class CappedSelector(RerouteSelector):
        def select(self, requirements: Any, *, now: datetime) -> Any:
            if REFUSED not in requirements.exclude_routes:
                return super().select(requirements, now=now)
            return None, (
                RouteVerdict(
                    TWIN, "cc", EligibilityStage.TASK_ELIGIBLE, None, "probe_budget_exhausted"
                ),
            )

    selector = CappedSelector([REFUSED, TWIN], batch=None)
    outcome, events, executor = _run(repo, _denial("provider_unhealthy"), selector)
    assert outcome is RunOutcome.BLOCKED
    assert executor.attempts == [("a", REFUSED)]
    assert selector.factories == 0
    failures = events.of("failure", "a")
    assert failures[-1]["category"] == "probe_budget_exhausted"
    assert "not_authorized" in failures[-1]["evidence"]


def test_cancel_node_drains_reroute_probe_and_records_debit(repo: Path) -> None:
    from verdict.orchestration.controls import request_control
    from verdict.orchestration.reroute_confirmation import ProbeObservation

    run_dir = repo.parent / "run-denial"

    class CancellingSelector(RerouteSelector):
        def new_reroute_confirmation(
            self, run_dir: Path, node_id: str, emit: Any, **kwargs: Any
        ) -> RerouteConfirmations:
            async def probe(
                _route: str, _timeout: float, _max_bytes: int, cancelled: Any
            ) -> ProbeObservation:
                request_control(run_dir, "cancel_node", node_id=node_id)
                for _ in range(100):
                    if cancelled():
                        return ProbeObservation(None, 1, "cancelled")
                    await asyncio.sleep(0.01)
                return ProbeObservation(None, 1, "fixture_cancellation_not_observed")

            return RerouteConfirmations(run_dir, node_id, emit, probe=probe, **kwargs)

        def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
            try:
                return super().select_with_reroute(requirements, now=now, reroute=reroute)
            finally:
                reroute.finish("exhausted")

    selector = CancellingSelector([REFUSED, TWIN], batch=None)
    outcome, events, executor = _run(
        repo, _denial("provider_unhealthy"), selector, allow_reroute=True
    )
    assert outcome is RunOutcome.BLOCKED
    assert executor.attempts == [("a", REFUSED)]
    assert (run_dir / "reroute-confirmations.claim").exists()
    finished = [e for e in events.of("controller", "a") if e.get("state") == "FINISHED"]
    assert len(finished) == 1
    assert finished[0]["stop_reason"] == "cancelled"
    assert finished[0]["extra_probes"] == 1 and finished[0]["response_bytes"] == 1


def test_cancel_run_fences_a_stalled_reroute_audit(repo: Path) -> None:
    from verdict.orchestration.controls import request_control

    release = threading.Event()
    finished = threading.Event()

    class StalledSelector(RerouteSelector):
        def new_reroute_confirmation(
            self, run_dir: Path, node_id: str, emit: Any, **kwargs: Any
        ) -> RerouteConfirmations:
            return RerouteConfirmations(run_dir, node_id, emit, **kwargs)

        def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
            assert reroute.reserve(1, 1)
            request_control(repo.parent / "run-denial", "cancel_run")
            try:
                release.wait(3)
                reroute.finish("exhausted")
                raise RuntimeError("late selector error")
            finally:
                finished.set()

    selector = StalledSelector([REFUSED, TWIN], batch=None)
    try:
        outcome, events, executor = _run(
            repo, _denial("provider_unhealthy"), selector, allow_reroute=True
        )
        assert outcome is RunOutcome.CANCELLED
        assert not finished.is_set()
        assert executor.attempts == [("a", REFUSED)]
        assert (repo.parent / "run-denial" / "reroute-confirmations.claim").exists()
    finally:
        release.set()
        assert finished.wait(1)
    states = [e.get("state") for e in events.of("controller", "a")]
    assert "CLEANUP_UNKNOWN" in states
    assert "FINISHED" not in states


def _denial_events(events: Events) -> list[dict[str, Any]]:
    return [e for e in events.of("controller") if e.get("phase") == "serve_denial"]


def test_permanent_denial_excludes_the_route_for_every_node(repo: Path) -> None:
    selector = HookSelector([REFUSED, TWIN])

    outcome, events, executor = _run(repo, _denial("opaque_route_disallowed"), selector)

    assert outcome is RunOutcome.COMPLETE
    assert executor.attempts == [("a", REFUSED), ("a", TWIN), ("b", TWIN)]
    assert [e["category"] for e in events.of("failure")] == ["route_denied"]
    assert selector.excluded == [(REFUSED, "serve_denied:opaque_route_disallowed")]
    assert selector.cooled == []
    assert _denial_events(events) == [
        {
            **_denial_events(events)[0],
            "route_id": REFUSED,
            "code": "opaque_route_disallowed",
            "action": "excluded",
        }
    ]


def test_a_retry_infra_round_does_not_reuse_an_unspent_batch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch built for one REROUTE round is not spendable by a later RETRY_INFRA round."""
    real_sleep = asyncio.sleep

    async def instant(_seconds: float, *args: Any) -> None:
        await real_sleep(0, *args)

    monkeypatch.setattr(asyncio, "sleep", instant)  # RETRY_INFRA backs off up to 60s

    class UnspendingSelector(RerouteSelector):
        """Builds the batch but never reserves it, as a first reroute that needed no probe."""

        def select_with_reroute(self, requirements: Any, *, now: Any, reroute: Any) -> Any:
            self.continuation_calls += 1
            return self.select(requirements, now=now)

    seen: list[int] = []

    class BusyThenWorking(RefusingExecutor):
        busy_left = 1

        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            if route_id == TWIN and prompt.startswith("a:"):
                seen.append(selector.continuation_calls)
            if route_id == TWIN and self.busy_left:
                BusyThenWorking.busy_left -= 1
                self.attempts.append((prompt.split(":", 1)[0], route_id))
                return WorkerTerminal(
                    ok=False,
                    model=route_id,
                    harness="opencode",
                    status_code=503,
                    error="chat_admission_busy: gateway admission queue is full",
                )
            return await super().run(
                prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
            )

    monkeypatch.setattr(sys.modules[__name__], "RefusingExecutor", BusyThenWorking)
    selector = UnspendingSelector([REFUSED, TWIN], batch=None)  # type: ignore[arg-type]
    selector.new_reroute_confirmation = (  # type: ignore[method-assign]
        lambda run_dir, node_id, emit, **kw: RerouteConfirmations(run_dir, node_id, emit, **kw)
    )
    outcome, events, _ = _run(repo, _denial("provider_unhealthy"), selector, allow_reroute=True)
    busy = [e for e in events.of("failure", "a") if e.get("action") == "RETRY_INFRA"]
    assert busy, f"the harness must produce a RETRY_INFRA round: {events.of('failure', 'a')}"
    assert len(seen) == 2, f"node a must be sent to the twin twice: {seen}"
    assert seen[1] == seen[0], "the RETRY_INFRA round must not use the batch"
    assert outcome is RunOutcome.COMPLETE


def test_a_denial_persists_no_cooldown(repo: Path) -> None:
    selector = HookSelector([REFUSED, TWIN])

    _, events, _ = _run(repo, _denial("opaque_route_disallowed"), selector)

    assert events.of("cooldown") == []
    assert selector.failures == []


def test_provider_unhealthy_cools_the_id_prefix_and_removes_nothing(repo: Path) -> None:
    selector = HookSelector([REFUSED, TWIN])

    outcome, events, _ = _run(repo, _denial("provider_unhealthy"), selector)

    assert outcome is RunOutcome.COMPLETE
    assert selector.excluded == []
    assert selector.cooled and set(selector.cooled) == {("prefix:claude", 300.0)}
    assert {e["action"] for e in _denial_events(events)} == {"prefix_cooled"}


def test_unknown_code_cools_only_the_refused_route(repo: Path) -> None:
    selector = HookSelector([REFUSED, TWIN])

    _, events, _ = _run(repo, _denial("some_new_reason"), selector)

    assert selector.excluded == []
    assert selector.cooled and set(selector.cooled) == {(f"route:{REFUSED}", 60.0)}
    assert {e["code"] for e in _denial_events(events)} == {"some_new_reason"}
    assert {e["action"] for e in _denial_events(events)} == {"route_cooled"}


@pytest.mark.parametrize(
    "code", ["opaque_route_disallowed", "provider_unhealthy", "some_new_reason"]
)
def test_the_twin_route_is_never_named_in_an_exclusion_or_cooldown(repo: Path, code: str) -> None:
    selector = HookSelector([REFUSED, TWIN])

    _run(repo, _denial(code), selector)

    named = [route for route, _ in selector.excluded] + [key for key, _ in selector.cooled]
    assert named
    assert all(TWIN not in key and key != "prefix:cc" for key in named)


def test_a_selector_without_the_hooks_still_classifies_and_records(repo: Path) -> None:
    outcome, events, _ = _run(repo, _denial("opaque_route_disallowed"), Selector([REFUSED, TWIN]))

    assert outcome is RunOutcome.COMPLETE
    assert next(e["category"] for e in events.of("failure")) == "route_denied"
    assert next(e["action"] for e in _denial_events(events)) == "none"


def test_a_real_503_keeps_todays_behaviour(repo: Path) -> None:
    selector = HookSelector([REFUSED, TWIN])

    _, events, _ = _run(repo, "upstream exploded", selector)

    assert next(e["category"] for e in events.of("failure")) == "upstream_temporary"
    assert events.of("cooldown")
    assert selector.failures and selector.failures[0] == REFUSED
    assert _denial_events(events) == []
    assert selector.excluded == [] and selector.cooled == []


def test_route_denied_is_not_counted_as_a_provider_fault_in_the_ledger() -> None:
    """Left out of the fixed class map on purpose, so its ledger class is ``other``."""
    assert receipt._CATEGORY_CLASS.get("route_denied", "other") == "other"
    assert receipt._CATEGORY_CLASS["upstream_temporary"] == "provider_5xx"
