"""Offline causal operation/ownership regressions. No provider/model calls."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import controller_operations as operations
from verdict.orchestration.supervisor import ControllerSupervisor


def lease(owner: dict[str, Any], deadline: float = 600.0) -> dict[str, Any]:
    return {
        "id": "op",
        "token": "token",
        "owner": owner,
        "phase": "planner",
        "attempt_id": "plan-1",
        "started": 0.0,
        "deadline": deadline,
        "status": "active",
    }


def test_fake_clock_planner_600_survives_stall_240(tmp_path: Path) -> None:
    async def main() -> None:
        ticks = [0.0]
        owner = operations.process_identity(os.getpid())
        assert owner is not None
        operations.activate_generation(tmp_path, "token", 1200.0)
        with operations._locked_state(tmp_path) as state:
            state["operations"]["op"] = lease(owner)

        async def advance(delay: float) -> None:
            ticks[0] += delay
            if ticks[0] >= 500:
                (tmp_path / "events.jsonl").write_text(
                    json.dumps({"seq": 1, "type": "run_finished", "data": {"outcome": "COMPLETE"}})
                    + "\n"
                )

        supervisor = ControllerSupervisor(
            lambda gen: [],
            tmp_path,
            stall_seconds=240,
            poll_seconds=10,
            clock=lambda: ticks[0],
            sleep=advance,
        )
        supervisor._token = "token"
        waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        record: dict[str, Any] = {"identity": owner}
        result = await supervisor._watch(record, tmp_path / "log", waiter, 1200)
        assert result.kind == "FINISHED"
        assert ticks[0] == 500
        assert record["wait_state"] == "WAITING_BOUNDED"
        assert not (tmp_path / "progress.json").exists()

    asyncio.run(main())


@pytest.mark.parametrize(
    "deadline, expected, at",
    [
        (600.0, "EXPIRED", 600),
        (601.0, "NONE", 240),
        (float("inf"), "NONE", 240),
        (-1.0, "NONE", 240),
    ],
)
def test_lease_expiry_and_untrusted_first_read(deadline: float, expected: str, at: float) -> None:
    owner = operations.process_identity(os.getpid())
    assert owner is not None
    state = {"token": "token", "active": True, "operations": {"op": lease(owner, deadline)}}
    result, _ = operations.OperationLeaseGuard().inspect(
        state, token="token", owner=owner, now=at, overall_deadline=1200
    )
    assert result == expected


def test_lease_cannot_extend_or_reopen() -> None:
    owner = operations.process_identity(os.getpid())
    assert owner is not None
    operation = lease(owner)
    state = {"token": "token", "active": True, "operations": {"op": operation}}
    guard = operations.OperationLeaseGuard()

    def inspect() -> str:
        return guard.inspect(state, token="token", owner=owner, now=240, overall_deadline=1200)[0]

    assert inspect() == "WAITING_BOUNDED"
    operation["deadline"] = 601
    assert inspect() == "NONE"
    operation["deadline"] = 600
    assert inspect() == "NONE"
    operation["status"] = "ended"
    assert inspect() == "NONE"
    operation["status"] = "active"
    assert inspect() == "NONE"


def test_scope_closes_exact_lease_on_error(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv(operations.RUN_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(operations.TOKEN_ENV, "token")
    operations.activate_generation(tmp_path, "token", 1200)
    with (
        pytest.raises(RuntimeError, match="body failed"),
        operations.operation_scope(
            tmp_path, phase="planner", attempt_id="plan-1", timeout_seconds=600, clock=lambda: 0
        ) as op_id,
    ):
        snapshot = operations.read_state(tmp_path)
        assert snapshot["operations"][op_id]["deadline"] == 600
        raise RuntimeError("body failed")
    assert operations.read_state(tmp_path)["operations"][op_id]["status"] == "ended"


def test_deadline_wins_over_late_completion(tmp_path: Path) -> None:
    async def main() -> None:
        (tmp_path / "events.jsonl").write_text(
            json.dumps({"seq": 1, "type": "run_finished", "data": {"outcome": "COMPLETE"}}) + "\n"
        )
        supervisor = ControllerSupervisor(lambda gen: [], tmp_path, clock=lambda: 601)
        waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        result = await supervisor._watch({}, tmp_path / "log", waiter, 600)
        assert result.kind == "DEADLINE"

    asyncio.run(main())


def test_no_lease_stalls_with_fake_clock(tmp_path: Path) -> None:
    async def main() -> None:
        ticks = [0.0]

        async def advance(delay: float) -> None:
            ticks[0] += delay

        supervisor = ControllerSupervisor(
            lambda gen: [],
            tmp_path,
            clock=lambda: ticks[0],
            sleep=advance,
            poll_seconds=10,
            stall_seconds=240,
        )
        waiter: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        result = await supervisor._watch({}, tmp_path / "log", waiter, 1200)
        assert result.kind == "STALLED" and ticks[0] == 240

    asyncio.run(main())


def test_revoked_generation_prevents_payload_exec(tmp_path: Path, monkeypatch: Any) -> None:
    async def fake_kill(record: dict[str, Any], token: str, timeout: float) -> None:
        return None

    monkeypatch.setattr(operations, "kill_containment", fake_kill)

    async def main() -> None:
        operations.activate_generation(tmp_path, "token", operations.time.monotonic() + 10)
        env = {**os.environ, operations.RUN_DIR_ENV: str(tmp_path), operations.TOKEN_ENV: "token"}
        marker = tmp_path / "payload"
        with operations._locked_state(tmp_path) as state:
            state["containment"] = {"fixture": True}
        command = operations.owned_worker_command(
            [sys.executable, "-c", f"from pathlib import Path;Path({str(marker)!r}).touch()"], env
        )
        operations.revoke_generation(tmp_path, "token")
        process = await asyncio.create_subprocess_exec(
            *command,
            env=env,
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await process.communicate()
        assert process.returncode == 125
        assert not marker.exists()
        with pytest.raises(operations.OwnershipError, match="pending"):
            await operations.cleanup_workers(tmp_path)

    asyncio.run(main())


def test_pid_identity_mismatch_never_signals_unrelated(tmp_path: Path, monkeypatch: Any) -> None:
    owner = operations.process_identity(os.getpid())
    assert owner is not None
    # A stale PID record for this test process must not kill the test process.
    stale = {**owner, "start": owner["start"] - 1, "pgid": os.getpid(), "sid": os.getpid()}
    operations.activate_generation(tmp_path, "token", 1200)
    operations.revoke_generation(tmp_path, "token")
    with operations._locked_state(tmp_path) as state:
        state["workers"] = [{"token": "token", "identity": stale}]
    signalled: list[Any] = []
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: signalled.append(args))
    with pytest.raises(operations.OwnershipError, match="identity changed"):
        asyncio.run(operations.cleanup_workers(tmp_path))
    assert signalled == []


def test_detached_known_process_without_containment_is_killed_but_blocks(tmp_path: Path) -> None:
    async def main() -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time;time.sleep(60)", start_new_session=True
        )
        try:
            identity = operations.process_identity(process.pid)
            assert identity is not None
            operations.activate_generation(tmp_path, "token", 1200)
            operations.revoke_generation(tmp_path, "token")
            with operations._locked_state(tmp_path) as state:
                state["workers"] = [{"token": "token", "identity": identity}]
            with pytest.raises(operations.OwnershipError, match="containment absence unverified"):
                await operations.cleanup_workers(tmp_path)
            await asyncio.wait_for(process.wait(), 1)
            assert operations.read_state(tmp_path)["workers"]
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    asyncio.run(main())


def test_unresolved_launch_blocks_replacement(tmp_path: Path) -> None:
    async def main() -> None:
        operations.activate_generation(tmp_path, "token", 1200)
        with operations._locked_state(tmp_path) as state:
            state["pending"].append("spawn-registration-race")
        operations.revoke_generation(tmp_path, "token")
        with pytest.raises(operations.OwnershipError, match="pending"):
            await operations.cleanup_workers(tmp_path)
        with pytest.raises(operations.OwnershipError, match="cleaned"):
            operations.activate_generation(tmp_path, "next", 1200)

    asyncio.run(main())


@pytest.mark.parametrize("locked", [False, True])
def test_contained_cleanup_precedes_pending_or_lock_error(
    tmp_path: Path, monkeypatch: Any, locked: bool
) -> None:
    operations.activate_generation(tmp_path, "token", 1200)
    with operations._locked_state(tmp_path) as state:
        state["containment"] = {"fixture": True}
        state["pending"].append("unresolved")
    snapshot = operations.read_state(tmp_path)
    killed: list[str] = []

    async def fake_kill(record: dict[str, Any], token: str, timeout: float) -> None:
        killed.append(token)

    monkeypatch.setattr(operations, "kill_containment", fake_kill)
    if locked:
        import fcntl

        with (tmp_path / ".controller-operations.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with pytest.raises(operations.OwnershipError, match="lock unavailable"):
                operations.revoke_generation(tmp_path, "token")
            with pytest.raises(operations.OwnershipError, match="revocation unverified"):
                asyncio.run(
                    operations.cleanup_workers(
                        tmp_path, snapshot=snapshot, revocation_verified=False
                    )
                )
    else:
        operations.revoke_generation(tmp_path, "token")
        with pytest.raises(operations.OwnershipError, match="pending"):
            asyncio.run(operations.cleanup_workers(tmp_path))
    assert killed == ["token"]


def test_before_send_runs_after_worker_contract_guard(tmp_path: Path, monkeypatch: Any) -> None:
    from verdict.orchestration import model_preflight
    from verdict.orchestration.contracts import WorkerTerminal

    class SpyExecutor:
        calls = 0

        async def run(self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float):
            self.calls += 1
            return WorkerTerminal(ok=True, model=route_id)

    monkeypatch.setattr(model_preflight, "contract_for_executor", lambda *args, **kwargs: object())
    monkeypatch.setattr(
        model_preflight, "contract_already_qualified", lambda *args, **kwargs: False
    )
    before_send_calls: list[str] = []
    terminal = asyncio.run(
        operations.bounded_executor_call(
            SpyExecutor(),
            "test",
            route_id="fake",
            cwd=tmp_path,
            timeout_seconds=1,
            run_dir=None,
            phase="worker",
            attempt_id="worker-1",
            before_send=lambda: before_send_calls.append("called") or None,
        )
    )
    assert terminal.error == "preflight_refused"
    assert before_send_calls == []


def test_before_send_waits_for_scheduled_executor(tmp_path: Path, monkeypatch: Any) -> None:
    from verdict.orchestration import model_preflight
    from verdict.orchestration.contracts import WorkerTerminal

    order = []

    class SpyExecutor:
        async def run(self, *args: Any, **kwargs: Any) -> WorkerTerminal:
            order.append("run")
            return WorkerTerminal(ok=True)

    async def schedule(coro: Any, timeout: float) -> WorkerTerminal:
        order.append("scheduled")
        return await coro

    monkeypatch.setattr(model_preflight, "contract_for_executor", lambda *args, **kwargs: object())
    monkeypatch.setattr(model_preflight, "contract_already_qualified", lambda *args, **kwargs: True)
    monkeypatch.setattr(asyncio, "wait_for", schedule)
    asyncio.run(
        operations.bounded_executor_call(
            SpyExecutor(),
            "test",
            route_id="fake",
            cwd=tmp_path,
            timeout_seconds=1,
            run_dir=None,
            phase="worker",
            attempt_id="worker-1",
            before_send=lambda: order.append("expose"),
        )
    )
    assert order == ["scheduled", "expose", "run"]


def test_before_send_exception_is_preserved(tmp_path: Path, monkeypatch: Any) -> None:
    from verdict.orchestration import model_preflight

    class SpyExecutor:
        async def run(self, *args: Any, **kwargs: Any):
            raise AssertionError("executor must not be called")

    monkeypatch.setattr(model_preflight, "contract_for_executor", lambda *args, **kwargs: object())
    monkeypatch.setattr(model_preflight, "contract_already_qualified", lambda *args, **kwargs: True)

    def fail() -> None:
        raise operations.ExposureCheckError("append uncertain")

    with pytest.raises(operations.ExposureCheckError, match="append uncertain"):
        asyncio.run(
            operations.bounded_executor_call(
                SpyExecutor(),
                "test",
                route_id="fake",
                cwd=tmp_path,
                timeout_seconds=1,
                run_dir=None,
                phase="worker",
                attempt_id="worker-1",
                before_send=fail,
            )
        )


def test_bounded_executor_call_times_out_whole_call(tmp_path: Path) -> None:
    from verdict.orchestration.contracts import WorkerTerminal

    class SlowExecutor:
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            await asyncio.sleep(60)
            return WorkerTerminal(ok=True)

    terminal = asyncio.run(
        operations.bounded_executor_call(
            SlowExecutor(),
            "test",
            route_id="fake",
            cwd=tmp_path,
            timeout_seconds=0.01,
            run_dir=None,
            phase="planner",
            attempt_id="plan-1",
        )
    )
    assert not terminal.ok and terminal.error == "timeout"


def test_bounded_executor_call_checks_before_send_when_scheduled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.contracts import WorkerTerminal

    invoked: list[bool] = []
    allowed = [True]

    class FakeExecutor:
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            invoked.append(True)
            return WorkerTerminal(ok=True)

    def before_send() -> None:
        if not allowed[0]:
            raise operations.DispatchCheckError("dispatch revoked")

    async def delayed_wait_for(awaitable: Any, timeout: float) -> WorkerTerminal:
        allowed[0] = False
        return await awaitable

    monkeypatch.setattr(asyncio, "wait_for", delayed_wait_for)

    async def main() -> None:
        with pytest.raises(operations.DispatchCheckError, match="dispatch revoked"):
            await operations.bounded_executor_call(
                FakeExecutor(),
                "test",
                route_id="fake",
                cwd=tmp_path,
                timeout_seconds=1,
                run_dir=None,
                phase="planner",
                attempt_id="plan-1",
                before_send=before_send,
            )

    asyncio.run(main())
    assert invoked == []


def test_bounded_planner_timeout_keeps_attested_terminal_for_session_feedback(
    tmp_path: Path,
) -> None:
    """A cooperating adapter's own timeout must win the race with the outer bound.

    Self-host run bod308-salvage-safe-20261011 lost a live 600 s planner timeout:
    the outer bound fired first, replaced Prime's ``executor_kind="live"`` terminal
    with an unattested one, and session feedback refused to learn from it.

    BOD-383: this used to race a real ``PrimeHeadlessExecutor`` subprocess kill
    (SIGTERM, wait, maybe SIGKILL, wait) against the outer bound. That OS-level
    cleanup work takes real wall-clock time that depends on process-scheduling
    jitter, and the test's small ``timeout_seconds=2.0`` (chosen for speed) only
    gives ``bounded_executor_call`` a 0.2 s reserve, so a loaded CI runner could
    delay the subprocess reap past the outer deadline and flake. The property
    under test is ``bounded_executor_call``'s margin ordering, not subprocess
    kill mechanics (covered separately by
    ``test_orch_executors.test_timeout_kills_process_group``), so a cooperating
    in-process executor exercises it deterministically: both the inner and outer
    bounds are ``asyncio.wait_for`` timers on the same event loop clock, and
    asyncio always runs the earlier-deadline timer's callback first, with no
    OS cleanup racing the deadline.
    """
    import time
    from datetime import datetime, timezone

    from verdict.orchestration.contracts import WorkerTerminal
    from verdict.orchestration.health_cache import HealthCache
    from verdict.orchestration.recovery import FailureIntelligence
    from verdict.orchestration.session_feedback import record_worker_failure

    class CooperatingExecutor:
        """Honors its own timeout and returns its own attested terminal."""

        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=timeout_seconds)
            except asyncio.TimeoutError:
                return WorkerTerminal(
                    ok=False, error="timeout", model=route_id, executor_kind="live"
                )
            raise AssertionError("executor should have hit its own timeout")

    route = "antigravity/gemini-fixture"
    started = time.monotonic()
    terminal = asyncio.run(
        operations.bounded_executor_call(
            CooperatingExecutor(),
            "plan",
            route_id=route,
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="planner",
            attempt_id="plan-1",
        )
    )
    assert time.monotonic() - started < 2.5  # the whole-call bound still holds
    assert not terminal.ok and terminal.error == "timeout"
    assert terminal.executor_kind == "live"
    now = datetime.now(timezone.utc)
    failure = FailureIntelligence().classify(terminal, now=now)
    assert (failure.category, failure.scope) == ("timeout", "route")
    recorded = record_worker_failure(
        HealthCache(tmp_path / "health.json"),
        failure=failure,
        terminal=terminal,
        route_id=route,
        provider_id="antigravity",
        pool="antigravity",
        now=now,
        provenance="run:plan:a1",
    )
    assert recorded.recorded, recorded.reason


def test_executor_timeout_reserve_is_bounded() -> None:
    assert operations.executor_timeout_within(600) == 585
    assert operations.executor_timeout_within(2.0) == pytest.approx(1.8)
    assert 0 < operations.executor_timeout_within(0.01) < 0.01


def test_same_logical_attempt_cannot_rekey() -> None:
    owner = operations.process_identity(os.getpid())
    assert owner is not None
    original = lease(owner)
    state = {"token": "token", "active": True, "operations": {"op": original}}
    guard = operations.OperationLeaseGuard()
    assert (
        guard.inspect(state, token="token", owner=owner, now=10, overall_deadline=1200)[0]
        == "WAITING_BOUNDED"
    )
    original["status"] = "ended"
    guard.inspect(state, token="token", owner=owner, now=10, overall_deadline=1200)
    state["operations"] = {
        "replacement": {
            **original,
            "id": "replacement",
            "status": "active",
            "started": 10,
            "deadline": 610,
        }
    }
    assert (
        guard.inspect(state, token="token", owner=owner, now=10, overall_deadline=1200)[0] == "NONE"
    )


def test_supervised_prime_missing_explicit_delegation_fails_closed(tmp_path: Path) -> None:
    operations.activate_generation(tmp_path, "token", operations.time.monotonic() + 10)
    env = {operations.RUN_DIR_ENV: str(tmp_path), operations.TOKEN_ENV: "token"}
    with pytest.raises(operations.OwnershipError, match="explicit"):
        operations.owned_worker_command(["must-not-execute"], env)
    assert not operations.read_state(tmp_path)["pending"]


def test_regular_directory_cannot_spoof_cgroup(tmp_path: Path) -> None:
    for name in ("cgroup.type", "cgroup.kill", "cgroup.procs", "cgroup.events"):
        (tmp_path / name).touch()
    with pytest.raises(operations.OwnershipError, match="cgroup2 mount"):
        operations.prepare_containment(tmp_path, "a" * 32)
    assert not (tmp_path / ("verdict-" + "a" * 32)).exists()


def test_fixture_cgroup_kill_waits_for_populated_zero(tmp_path: Path, monkeypatch: Any) -> None:
    # Fake filesystem contract; this is NOT live cgroup evidence.
    (tmp_path / "cgroup.kill").touch()
    (tmp_path / "cgroup.events").write_text("populated 1\n")
    monkeypatch.setattr(operations, "_containment_path", lambda record, token: tmp_path)
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        assert (tmp_path / "cgroup.kill").read_text() == "1"
        (tmp_path / "cgroup.events").write_text("populated 0\n")
        await real_sleep(0)

    monkeypatch.setattr(operations.asyncio, "sleep", fake_sleep)
    asyncio.run(operations.kill_containment({}, "fixture", 0.1))
    assert (tmp_path / "cgroup.events").read_text() == "populated 0\n"


def test_fixture_cgroup_never_empty_fails_closed(tmp_path: Path, monkeypatch: Any) -> None:
    (tmp_path / "cgroup.kill").touch()
    (tmp_path / "cgroup.events").write_text("populated 1\n")
    monkeypatch.setattr(operations, "_containment_path", lambda record, token: tmp_path)
    with pytest.raises(operations.OwnershipError, match="absence"):
        asyncio.run(operations.kill_containment({}, "fixture", 0.01))


def test_cancel_during_spawn_revokes_and_terminates(tmp_path: Path) -> None:
    async def main() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        class FakeProcess:
            pid = None
            returncode: int | None = None

            def __init__(self) -> None:
                self.done: asyncio.Future[int] = asyncio.get_running_loop().create_future()

            async def wait(self) -> int:
                return await self.done

            def terminate(self) -> None:
                self.returncode = -15
                self.done.set_result(-15)

        child = FakeProcess()

        async def spawn(argv: list[str], **kwargs: Any) -> FakeProcess:
            entered.set()
            await release.wait()
            return child

        supervisor = ControllerSupervisor(
            lambda gen: ["fake"], tmp_path, spawner=spawn, kill_grace_seconds=0.1
        )
        task = asyncio.create_task(supervisor.run())
        await entered.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert child.returncode == -15
        assert operations.read_state(tmp_path)["active"] is False

    asyncio.run(main())


@pytest.mark.parametrize("cause", ["pending_spawn", "live_owner", "revoke_error"])
def test_startup_uncertainty_still_kills_known_containment(
    tmp_path: Path, monkeypatch: Any, cause: str
) -> None:
    operations.activate_generation(tmp_path, "token", 1200)
    with operations._locked_state(tmp_path) as state:
        state["containment"] = {"fixture": True}
        if cause == "live_owner":
            state["controller_spawn_pending"] = False
            state["controller"] = operations.process_identity(os.getpid())
    killed: list[str] = []

    async def fake_kill(record: dict[str, Any], token: str, timeout: float) -> None:
        killed.append(token)

    monkeypatch.setattr(operations, "kill_containment", fake_kill)
    if cause == "revoke_error":
        from verdict.orchestration import supervisor as module

        def failed_revoke(run_dir: Path, token: str) -> None:
            raise operations.OwnershipError("fixture lock unavailable")

        monkeypatch.setattr(module, "revoke_generation", failed_revoke)
    outcome = asyncio.run(ControllerSupervisor(lambda gen: ["must-not-start"], tmp_path).run())
    assert outcome.state == "BLOCKED" and outcome.restarts == 0
    assert killed == ["token"]
    assert not outcome.generations


def test_launcher_joins_before_exec_gate_lock(tmp_path: Path, monkeypatch: Any) -> None:
    import fcntl

    operations.activate_generation(tmp_path, "token", operations.time.monotonic() + 10)
    with operations._locked_state(tmp_path) as state:
        state["containment"] = {"fixture": True}
        state["pending"] = ["launch"]
    joined: list[str] = []
    monkeypatch.setattr(operations, "join_containment", lambda record, token: joined.append(token))
    actual = operations.process_identity(os.getpid())
    assert actual is not None
    monkeypatch.setattr(
        operations, "process_identity", lambda pid: {**actual, "pgid": pid, "sid": pid}
    )
    with (tmp_path / ".controller-operations.lock").open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(operations.OwnershipError, match="lock unavailable"):
            operations.register_worker(tmp_path, "token", "", "launch")
    assert joined == ["token"]
    assert operations.read_state(tmp_path)["pending"] == ["launch"]


@pytest.mark.parametrize("first_ended", [False, True])
def test_rekey_owner_state_and_extra_keys_do_not_renew(first_ended: bool) -> None:
    owner = operations.process_identity(os.getpid())
    assert owner is not None
    operation = lease(owner)
    if first_ended:
        operation["status"] = "ended"
    state = {"token": "token", "active": True, "operations": {"op": operation}}
    guard = operations.OperationLeaseGuard()
    guard.inspect(state, token="token", owner=owner, now=20, overall_deadline=1200)
    replacement = {
        **operation,
        "id": "new",
        "status": "active",
        "started": 20,
        "deadline": 620,
        "owner": {**owner, "state": "S", "extra": "not identity"},
    }
    state["operations"] = {"new": replacement}
    assert (
        guard.inspect(state, token="token", owner=owner, now=20, overall_deadline=1200)[0] == "NONE"
    )


def test_startup_verified_revoke_reads_revoked_state_before_cleanup(
    tmp_path: Path, monkeypatch: Any
) -> None:
    operations.activate_generation(tmp_path, "token", 1200)
    operations.bind_controller(tmp_path, "token", None)
    with operations._locked_state(tmp_path) as state:
        state["containment"] = {"fixture": True}
    killed: list[str] = []

    async def fake_kill(record: dict[str, Any], token: str, timeout: float) -> None:
        killed.append(token)
        raise operations.OwnershipError("fixture verification stops here")

    monkeypatch.setattr(operations, "kill_containment", fake_kill)
    outcome = asyncio.run(ControllerSupervisor(lambda gen: ["must-not-start"], tmp_path).run())
    assert killed == ["token"]
    assert "fixture verification" in outcome.reason
    assert outcome.state == "BLOCKED"


def test_a_lease_at_exactly_the_cap_is_valid_despite_float_rounding() -> None:
    """CI (Python 3.10, PR #811): started + 900 - started rounded above 900 and a
    valid review lease was rejected. Found a start time where that happens."""
    import itertools

    started = next(
        s for s in (100_000.0 + i * 0.137 for i in itertools.count()) if (s + 900.0) - s > 900.0
    )
    owner = {"pid": 1, "boot": "b", "start": 1, "pgid": 1, "sid": 1}
    state = {
        "active": True,
        "token": "t",
        "operations": {
            "op": {
                "id": "op",
                "status": "active",
                "token": "t",
                "phase": "review",
                "attempt_id": "review-round-1",
                "owner": owner,
                "started": started,
                "deadline": started + 900.0,
            }
        },
    }
    guard = operations.OperationLeaseGuard()
    result, _ = guard.inspect(
        state, token="t", owner=owner, now=started + 240, overall_deadline=started + 1200
    )
    assert result == "WAITING_BOUNDED"
