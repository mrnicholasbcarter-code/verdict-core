"""The asyncio ACP client against a scripted fake agent (#1425).

No real agent, no model, no network. Every test asserts that the fake agent and the
helper it started in its process group are gone when the call returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.acp_client import AcpTurn, FailureKind, Usage, run_turn

FAKE = Path(__file__).parent / "helpers" / "acp_fake_agent.py"
Records = list[dict[str, Any]]
Drive = Callable[..., Awaitable[tuple[AcpTurn, Records]]]


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"  # a zombie is gone


@pytest.fixture
def drive(tmp_path: Path) -> Iterator[Drive]:
    pidfile, work = tmp_path / "pids", tmp_path / "work"
    work.mkdir()

    async def _drive(mode: str, **kwargs: Any) -> tuple[AcpTurn, Records]:
        records: Records = []
        hook: Callable[[dict[str, Any]], None] = kwargs.pop("on_record", lambda record: None)

        def sink(record: dict[str, Any]) -> None:
            records.append(record)
            hook(record)

        env = {"PATH": os.environ["PATH"], "FAKE_ACP_MODE": mode, "FAKE_ACP_PIDS": str(pidfile)}
        env.update(kwargs.pop("env", {}))
        options: dict[str, Any] = {"turn_timeout": 10.0, "cancel_grace": 0.3, "setup_timeout": 5.0}
        options.update(kwargs)
        prompt = options.pop("prompt_text", "do it")
        turn = await run_turn(
            [sys.executable, str(FAKE)], cwd=str(work), env=env, prompt=prompt, sink=sink, **options
        )
        return turn, records

    yield _drive
    pids = [int(p) for p in pidfile.read_text(encoding="utf-8").split()] if pidfile.exists() else []
    deadline = time.monotonic() + 3
    while any(_alive(p) for p in pids) and time.monotonic() < deadline:
        time.sleep(0.05)
    left = [p for p in pids if _alive(p)]
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, f"processes left behind: {left}"


_GROUP_LEFT = "may still be in its group and were not signalled"


async def _end_orphaned_helper(tmp_path: Path) -> None:
    """The agent left abruptly before shutdown, so the client did not signal its group
    (#1443: never after the agent is reaped). Its helper survives; end it here."""
    leader, helper = (int(p) for p in (tmp_path / "pids").read_text(encoding="utf-8").split())
    assert not _alive(leader)
    assert _alive(helper), "the helper was signalled after the agent was reaped"
    os.kill(helper, signal.SIGKILL)

    async def gone() -> None:
        while _alive(helper):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(gone(), timeout=5)


def _when(cancel: asyncio.Event, direction: str, method: str) -> Callable[[dict[str, Any]], None]:
    """A sink hook that sets ``cancel`` the moment a message of ``method`` is recorded."""

    def hook(record: dict[str, Any]) -> None:
        if record["direction"] == direction and record["message"].get("method") == method:
            cancel.set()

    return hook


def _sent(records: Records) -> list[str]:
    return [r["message"].get("method", "") for r in records if r["direction"] == "client->agent"]


async def test_turn_returns_agent_info_session_cwd_ordered_updates_and_usage(
    drive: Drive, tmp_path: Path
) -> None:
    turn, records = await drive("normal")
    assert turn.failure is None and turn.ok
    assert turn.agent is not None
    assert (turn.agent.name, turn.agent.version, turn.agent.protocol_version) == (
        "FakeAgent",
        "9.9.9",
        1,
    )
    assert turn.session_id == "ses_fake"
    assert turn.text == f"cwd={tmp_path / 'work'};done"  # the agent saw the session cwd we gave
    assert [(c.event, c.status, c.paths) for c in turn.tool_calls] == [
        ("tool_call", "pending", ()),
        ("tool_call_update", "completed", ("/work/out.txt",)),
    ]
    assert (turn.stop_reason, turn.usage, turn.cancel_sent) == ("end_turn", Usage(11, 7, 18), False)
    assert _sent(records) == ["initialize", "session/new", "session/prompt"]
    init = next(r["message"] for r in records if r["message"].get("method") == "initialize")
    assert init["params"]["protocolVersion"] == 1 and init["params"]["clientCapabilities"] == {}
    assert not turn.empty
    new = next(r["message"] for r in records if r["message"].get("method") == "session/new")
    assert new["params"]["cwd"] == str(tmp_path / "work")
    # An extension the client does not understand stays available, unread.
    assert [u["_meta"] for u in turn.updates if "_meta" in u] == [{"x-fake/retry": {"attempt": 2}}]
    assert any("x-fake/retry" in json.dumps(r["message"]) for r in records)


async def _async_allow(request: Mapping[str, Any]) -> bool:
    await asyncio.sleep(0)
    return True


@pytest.mark.parametrize(
    ("rule", "option_id"),
    [
        (lambda req: True, "once"),
        (_async_allow, "once"),
        (lambda req: False, "reject"),
        (None, "reject"),
    ],
    ids=["allowed", "allowed-by-coroutine", "refused", "default-refuses"],
)
async def test_permission_is_answered_by_the_rule_and_recorded(
    drive: Drive, rule: Callable[[Mapping[str, Any]], Any] | None, option_id: str
) -> None:
    seen: list[Mapping[str, Any]] = []

    def recording_rule(request: Mapping[str, Any]) -> Any:
        seen.append(request)
        return rule(request) if rule else False

    kwargs = {"permission_rule": recording_rule} if rule else {}
    turn, records = await drive("permission", **kwargs)
    assert turn.ok and turn.usage is None  # no usage in the response: None, not zero
    if rule:
        assert seen[0]["toolCall"]["locations"] == [{"path": "/work/a.txt"}]
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [
        (option_id == "once", option_id, option_id == "once")
    ]
    assert turn.text.endswith(f'outcome={{"optionId": "{option_id}", "outcome": "selected"}}')
    answers = [
        r["message"]
        for r in records
        if r["direction"] == "client->agent" and "result" in r["message"]
    ]
    assert answers[0]["result"] == {"outcome": {"outcome": "selected", "optionId": option_id}}


@pytest.mark.parametrize("perm_id", ["0", "3"])  # 3 is the in-flight prompt request's own id
async def test_agent_request_ids_never_pass_for_our_response(drive: Drive, perm_id: str) -> None:
    turn, _ = await drive("permission", env={"FAKE_ACP_PERM_ID": perm_id})
    assert turn.ok and turn.stop_reason == "end_turn" and len(turn.permissions) == 1


async def test_unknown_agent_request_gets_method_not_found(drive: Drive) -> None:
    turn, _ = await drive("unknown-request")
    assert turn.ok and turn.text.endswith("err=-32601")


async def test_caller_cancel_ends_the_turn_with_the_cancelled_stop_reason(drive: Drive) -> None:
    cancel = asyncio.Event()
    hook = _when(cancel, "client->agent", "session/prompt")  # once the turn is under way
    turn, records = await drive("cancel", cancel=cancel, on_record=hook)
    assert turn.ok and turn.stop_reason == "cancelled" and turn.cancel_sent
    assert _sent(records)[-1] == "session/cancel"


async def test_permission_asked_after_cancel_is_answered_cancelled_without_the_rule(
    drive: Drive,
) -> None:
    cancel, asked = asyncio.Event(), []
    turn, _ = await drive(
        "cancel-permission",
        cancel=cancel,
        on_record=_when(cancel, "client->agent", "session/prompt"),
        permission_rule=lambda req: asked.append(req) or True,
    )
    assert asked == [] and turn.ok and turn.stop_reason == "cancelled"
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [(False, None, None)]


async def test_cancelling_the_awaiting_task_is_the_hard_stop_and_leaves_nothing(
    drive: Drive,
) -> None:
    task = asyncio.ensure_future(drive("deaf", turn_timeout=60))
    await asyncio.sleep(1.0)  # the agent is up and silent
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_repeated_cancellation_cannot_cut_the_hard_stop_short(
    drive: Drive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1443: the hard stop runs in a shielded task the client owns. Once the
    shutdown has started, cancelling the caller again and again cannot interrupt
    it: the shutdown runs to its end, every process the agent recorded in the pid
    file is gone, and no task of the turn is left when the cancellation propagates."""
    from verdict.orchestration import acp_client

    entered, finished = asyncio.Event(), asyncio.Event()
    real_shutdown = acp_client._Run.shutdown

    async def watched_shutdown(self: Any, *, polite: bool) -> None:
        entered.set()
        await real_shutdown(self, polite=polite)
        finished.set()

    monkeypatch.setattr(acp_client._Run, "shutdown", watched_shutdown)
    prompted = asyncio.Event()
    task = asyncio.create_task(
        drive("deaf", turn_timeout=60, on_record=_when(prompted, "client->agent", "session/prompt"))
    )
    await asyncio.wait_for(prompted.wait(), timeout=10)
    task.cancel()
    await asyncio.wait_for(entered.wait(), timeout=10)
    cancels_during_shutdown = 0
    deadline = time.monotonic() + 10
    while not task.done():
        assert time.monotonic() < deadline, "the hard stop did not end within its bound"
        cancels_during_shutdown += not finished.is_set()
        task.cancel()
        await asyncio.sleep(0)
    assert cancels_during_shutdown > 0  # the cancels did land while it was shutting down
    assert finished.is_set()  # ... and the shutdown still ran to its end
    with pytest.raises(asyncio.CancelledError):
        await task
    pids = [int(p) for p in (tmp_path / "pids").read_text(encoding="utf-8").split()]
    assert len(pids) == 2  # the agent and its helper, one process group
    assert [p for p in pids if _alive(p)] == []  # gone now, not eventually
    current = asyncio.current_task()
    assert [t for t in asyncio.all_tasks() if t is not current and not t.done()] == []


async def test_no_group_signal_after_the_agent_was_reaped(
    drive: Drive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#1443: the group id is the agent's PID. Once the agent has exited and been
    reaped, that id can name an unrelated group as soon as this one empties, so a
    cancellation that arrives afterwards sends no group signal at all. The helper
    that outlived its agent is not killed; it is reported, found without a signal.
    (This replaces the earlier promise that such a helper is gone on return.)"""
    from verdict.orchestration import acp_client

    # Hold the client at an explicit gate: its exit watcher waits here, so the
    # client cannot handle the agent's exit before the cancellation reaches it.
    # asyncio's own child watcher still reaps the agent and keeps its real status.
    gate = asyncio.Event()
    procs: list[asyncio.subprocess.Process] = []
    watch_exit = acp_client._Run._watch_exit

    async def gated_watch_exit(run: acp_client._Run) -> int:
        procs.append(run.proc)
        await gate.wait()
        return await watch_exit(run)

    real_killpg = os.killpg
    signalled: list[tuple[int, int]] = []

    def recording_killpg(pgid: int, sig: int) -> None:
        signalled.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(acp_client._Run, "_watch_exit", gated_watch_exit)
    monkeypatch.setattr(os, "killpg", recording_killpg)
    prompted = asyncio.Event()
    task = asyncio.create_task(
        drive("deaf", turn_timeout=60, on_record=_when(prompted, "client->agent", "session/prompt"))
    )
    await asyncio.wait_for(prompted.wait(), timeout=10)
    leader, helper = (int(p) for p in (tmp_path / "pids").read_text(encoding="utf-8").split())
    (proc,) = procs
    assert proc.pid == leader
    os.kill(leader, signal.SIGKILL)

    async def reaped() -> None:
        while proc.returncode is None:
            await asyncio.sleep(0.001)

    # Bounded: asyncio's own child watcher reaps the agent. (wait_for, not
    # asyncio.timeout: the project still supports Python 3.10.)
    await asyncio.wait_for(reaped(), timeout=5)
    assert proc.returncode == -signal.SIGKILL  # asyncio read the real exit status
    assert _alive(helper)  # the case under test: agent reaped, helper running
    assert not task.done()  # the client is still held at the gate
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    assert not gate.is_set()
    assert signalled == []  # never a signal to an id that may no longer be the agent's
    assert _GROUP_LEFT in caplog.text
    await _end_orphaned_helper(tmp_path)


async def test_a_rule_stopped_long_before_shutdown_is_joined_only_for_its_remaining_budget(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1443: the half-second join of a stopped rule is measured from the moment it
    was told to stop. Here the caller cancels while the rule runs, the rule ignores
    the stop, and the agent ignores ``session/cancel`` for the whole 1 s grace. By
    shutdown the rule's budget is spent, so the client must not start a fresh wait
    for it after the exit and stderr waits."""
    from verdict.orchestration import acp_client

    cancel, release = asyncio.Event(), asyncio.Event()
    rule_tasks: list[asyncio.Task[Any]] = []
    told_to_stop: list[float] = []

    async def stubborn(request: Mapping[str, Any]) -> bool:
        rule_tasks.append(asyncio.current_task())  # type: ignore[arg-type]
        cancel.set()  # the caller cancels while this rule is running
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            told_to_stop.append(time.monotonic())
            await release.wait()  # ignores the stop until the test releases it
            raise
        return True

    real_wait = asyncio.wait
    joins: list[float | None] = []

    async def recording_wait(aws: Any, *args: Any, **kwargs: Any) -> Any:
        aws = set(aws)
        if told_to_stop and rule_tasks and rule_tasks[0] in aws:
            joins.append(kwargs.get("timeout"))
        return await real_wait(aws, *args, **kwargs)

    monkeypatch.setattr(acp_client.asyncio, "wait", recording_wait)
    turn, _records = await drive(
        "deaf-permission", cancel=cancel, permission_rule=stubborn, cancel_grace=1.0
    )
    monkeypatch.undo()
    assert turn.cancel_sent is True and turn.cancel_reason == "caller"
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert told_to_stop, "the rule was never told to stop"
    assert joins == [], f"a spent join budget was waited for again: {joins}"
    (rule_task,) = rule_tasks
    assert not rule_task.done()  # left behind, not joined past its budget
    release.set()
    await asyncio.wait({rule_task}, timeout=5)
    assert rule_task.cancelled()


async def test_one_group_signal_per_shutdown_however_many_cancellations_arrive(
    drive: Drive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1443: the shutdown task alone signals the group, once, while the agent is
    unreaped. Here the turn ended, the agent ignores EOF during the polite wait, and
    the caller cancels three times: each cancellation only asks the shutdown task to
    escalate, and exactly one group ``SIGKILL`` is sent, while the agent is alive."""
    from verdict.orchestration import acp_client

    leader_pid: list[int] = []
    real_killpg = os.killpg
    signalled: list[tuple[int, int, bool]] = []

    def recording_killpg(pgid: int, sig: int) -> None:
        signalled.append((pgid, sig, _alive(leader_pid[0])))
        real_killpg(pgid, sig)

    shutting_down = asyncio.Event()
    shutdown = acp_client._Run.shutdown

    async def noted_shutdown(run: acp_client._Run, *, polite: bool) -> None:
        leader_pid.append(run.proc.pid)
        assert polite  # the turn ended: the polite path, which a cancel escalates
        shutting_down.set()
        await shutdown(run, polite=polite)

    monkeypatch.setattr(acp_client._Run, "shutdown", noted_shutdown)
    monkeypatch.setattr(os, "killpg", recording_killpg)
    # exit_grace=30: without the escalation the polite wait would outlast wait_for.
    task = asyncio.create_task(drive("linger", exit_grace=30.0))
    await asyncio.wait_for(shutting_down.wait(), timeout=10)
    await asyncio.sleep(0)  # the shutdown reaches its polite wait
    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0)  # deliver this cancellation before the next
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    monkeypatch.undo()
    (leader,) = leader_pid
    assert signalled == [(leader, signal.SIGKILL, True)]
    helper = int((tmp_path / "pids").read_text(encoding="utf-8").split()[1])
    assert not _alive(leader) and not _alive(helper)


async def test_a_refused_group_kill_is_reported_as_unverified_cleanup(
    drive: Drive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#1443: only ``ProcessLookupError`` means the group is gone. A ``PermissionError``
    from the group kill is reported as unverified cleanup, never read as "gone"."""

    def refusing_killpg(pgid: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", refusing_killpg)
    turn, _ = await drive("deaf", turn_timeout=0.3, cancel_grace=0.2)
    monkeypatch.undo()
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert "cleanup unverified" in caplog.text
    for pid in (int(p) for p in (tmp_path / "pids").read_text(encoding="utf-8").split()):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)  # the refused kill left both running


async def test_a_rule_that_returned_with_the_caller_cancel_keeps_its_decision(drive: Drive) -> None:
    """#1443: the rule returns and the caller cancels in the same step, so the cancel
    waiter and the finished rule are ready together. The caller cancel still wins on
    the wire (the request is answered ``cancelled``), but the record keeps what the
    rule decided instead of reporting that it never decided."""
    cancel = asyncio.Event()

    async def decides_as_the_caller_cancels(request: Mapping[str, Any]) -> bool:
        cancel.set()
        return False

    turn, _ = await drive(
        "deaf-permission",
        cancel=cancel,
        permission_rule=decides_as_the_caller_cancels,
        cancel_grace=0.2,
    )
    assert turn.cancel_sent is True and turn.cancel_reason == "caller"
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [
        (False, None, False)
    ]


async def test_the_hard_stop_joins_a_rule_that_stops_within_the_bound(drive: Drive) -> None:
    """#1443: a permission rule told to stop is joined within a bound, so a rule that
    takes a moment to stop has ended before the cancellation propagates and no task
    of the turn is left."""
    asked = asyncio.Event()
    stopped: list[bool] = []

    async def slow_to_stop(request: Mapping[str, Any]) -> bool:
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # cleans up for a moment, then stops
            stopped.append(True)
            raise
        return True

    task = asyncio.create_task(
        drive(
            "permission",
            permission_rule=slow_to_stop,
            turn_timeout=60,
            on_record=_when(asked, "agent->client", "session/request_permission"),
        )
    )
    await asyncio.wait_for(asked.wait(), timeout=10)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=15)
    assert task in done
    with pytest.raises(asyncio.CancelledError):
        task.result()
    assert stopped == [True]
    current = asyncio.current_task()
    assert [t for t in asyncio.all_tasks() if t is not current and not t.done()] == []


async def test_an_agent_that_ignores_the_idle_cancel_ends_within_a_fixed_bound(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1443: the cancel grace starts once. An agent that ignores ``session/cancel``
    after the idle bound cannot restart it, so the turn ends near idle + grace, far
    inside the turn timeout, with one cancel sent. Each step is timed from the
    record: prompt to cancel is the idle bound, cancel to result is the grace plus
    the bounded shutdown."""
    from verdict.orchestration import acp_client

    idle, grace = 0.3, 0.3
    gap = 2 * idle  # setup reply to prompt: longer than the idle bound itself
    sent_at: dict[str, float] = {}
    gap_ended: list[float] = []
    request = acp_client._Run._request

    async def prompt_after_a_gap(
        run: acp_client._Run, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        result = await request(run, method, *args, **kwargs)
        if method == "session/new":
            # A controlled gap after the agent's last setup reply. Nothing is awaited
            # between its end and the prompt being sent.
            await asyncio.sleep(gap)
            gap_ended.append(time.monotonic())
        return result

    def mark(record: dict[str, Any]) -> None:
        if record["direction"] == "client->agent":
            sent_at.setdefault(record["message"].get("method", ""), time.monotonic())

    monkeypatch.setattr(acp_client._Run, "_request", prompt_after_a_gap)
    turn, records = await asyncio.wait_for(
        drive(
            "deaf", turn_timeout=60, idle_output_seconds=idle, cancel_grace=grace, on_record=mark
        ),
        timeout=15,
    )
    returned_at = time.monotonic()
    (prompt_at,) = gap_ended
    assert prompt_at <= sent_at["session/prompt"]
    # Lower bound, exact (#1443 review): the idle clock starts when the prompt is
    # sent, at or after ``prompt_at``, not at the last setup reply ``gap`` earlier.
    # Measured from that reply, the cancel would come ``gap - idle`` before it.
    assert sent_at["session/cancel"] - prompt_at >= idle
    # One second of slack on each step for a loaded machine; a restarted grace or
    # a turn timeout (60 s) cannot fit in it.
    assert sent_at["session/cancel"] - sent_at["session/prompt"] < idle + 1.0
    assert returned_at - sent_at["session/cancel"] < grace + 1.0 + 2.0  # + shutdown bound
    assert turn.cancel_sent and turn.cancel_reason == "idle"
    assert _sent(records).count("session/cancel") == 1
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert "session/cancel" in turn.failure.message


async def test_the_idle_bound_does_not_run_during_setup(drive: Drive, tmp_path: Path) -> None:
    """#1443: a ``session/new`` slower than the idle bound is bounded by the setup
    timeout only; no ``session/cancel`` is sent before the turn starts. The agent
    holds its ``session/new`` answer behind a gate, opened only once three idle
    bounds have passed with no message from the agent."""
    idle = 0.2
    gate = tmp_path / "gate"
    last_from_agent: list[float] = []
    new_sent = asyncio.Event()

    def mark(record: dict[str, Any]) -> None:
        if record["direction"] == "agent->client":
            last_from_agent.append(time.monotonic())
        elif record["message"].get("method") == "session/new":
            new_sent.set()

    async def open_gate() -> None:
        await new_sent.wait()
        await asyncio.sleep(max(0.0, last_from_agent[-1] + 3 * idle - time.monotonic()))
        gate.touch()

    opener = asyncio.create_task(open_gate())
    turn, records = await drive(
        "slow-new", idle_output_seconds=idle, env={"FAKE_ACP_GATE": str(gate)}, on_record=mark
    )
    await asyncio.wait_for(opener, timeout=5)
    assert "session/cancel" not in _sent(records)
    assert turn.failure is None
    assert turn.stop_reason == "end_turn"
    assert not turn.cancel_sent


async def test_turn_timeout_cancels_then_kills_and_keeps_partial_state(drive: Drive) -> None:
    started = time.monotonic()
    turn, records = await drive("deaf", turn_timeout=0.5)
    assert time.monotonic() - started < 5
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.failure.stage == "session/prompt" and turn.cancel_sent
    assert _sent(records)[-1] == "session/cancel"
    assert turn.text.startswith("cwd=")  # what arrived before the timeout is kept


async def test_timeout_stays_a_timeout_when_the_agent_honours_the_cancel(drive: Drive) -> None:
    turn, _ = await drive("cancel", turn_timeout=0.3)
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.stop_reason == "cancelled" and turn.cancel_sent


async def test_an_agent_that_never_answers_setup_is_a_typed_timeout(drive: Drive) -> None:
    turn, records = await drive("silent", setup_timeout=0.4)
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.failure.stage == "initialize" and "session/cancel" not in _sent(records)


async def test_an_agent_that_stops_reading_cannot_block_the_deadline(drive: Drive) -> None:
    started = time.monotonic()
    turn, _ = await drive("deaf-reader", prompt_text="x" * 1_000_000, turn_timeout=0.5)
    assert time.monotonic() - started < 5
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT


async def test_a_permission_rule_that_never_answers_ends_in_cancel_then_timeout(
    drive: Drive,
) -> None:
    async def hangs(request: Mapping[str, Any]) -> bool:
        await asyncio.sleep(300)
        return True

    started = time.monotonic()
    turn, records = await drive("permission", permission_rule=hangs, turn_timeout=0.5)
    assert time.monotonic() - started < 5
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.cancel_sent and "session/cancel" in _sent(records)
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [(False, None, None)]
    assert turn.text.endswith('outcome={"outcome": "cancelled"}')  # the pending request, answered


async def test_a_rule_that_resists_cancellation_cannot_hold_the_turn(drive: Drive) -> None:
    async def stubborn(request: Mapping[str, Any]) -> bool:
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            await asyncio.sleep(3)  # carries on for a while after it was told to stop
        return True

    asked_at: list[float] = []

    def note(record: dict[str, Any]) -> None:
        if record["message"].get("method") == "session/request_permission":
            asked_at.append(time.monotonic())

    turn, _ = await drive("permission", permission_rule=stubborn, turn_timeout=0.5, on_record=note)
    assert time.monotonic() - asked_at[0] < 2.5  # not waiting for the rule to finish
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT


async def test_a_slow_rule_does_not_delay_the_callers_cancel(drive: Drive) -> None:
    async def hangs(request: Mapping[str, Any]) -> bool:
        await asyncio.sleep(300)
        return True

    cancel = asyncio.Event()
    started = time.monotonic()
    turn, _ = await drive(
        "permission",
        permission_rule=hangs,
        cancel=cancel,
        on_record=_when(cancel, "agent->client", "session/request_permission"),
        turn_timeout=60,
    )
    assert time.monotonic() - started < 5 and turn.ok and turn.cancel_sent
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [(False, None, None)]


async def test_json_rpc_error_is_typed_scrubbed_and_keeps_partial_text(drive: Drive) -> None:
    turn, _ = await drive("rpc-error")
    failure = turn.failure
    assert failure is not None and failure.kind is FailureKind.RPC_ERROR and failure.code == -32603
    assert failure.stage == "session/prompt" and failure.data == {"errorName": "provider.internal"}
    assert "abcdefgh12345678" not in failure.message and "[REDACTED]" in failure.message
    assert turn.text.startswith("cwd=") and turn.stop_reason is None


@pytest.mark.parametrize("mode", ["malformed", "not-object", "huge-line"])
async def test_malformed_line_is_typed(drive: Drive, mode: str) -> None:
    turn, records = await drive(mode)
    assert turn.failure is not None and turn.failure.kind is FailureKind.MALFORMED
    assert any(r["direction"] == "agent-stdout-malformed" for r in records)


async def test_a_line_over_the_64k_default_but_under_our_limit_is_read(drive: Drive) -> None:
    turn, _ = await drive("big-line")
    assert turn.ok and len(turn.text) > 300_000


@pytest.mark.parametrize("child_pipes", ["1", "0"], ids=["helper-holds-pipes", "pipes-close"])
async def test_agent_that_exits_early_is_typed_and_the_prompt_is_never_resent(
    drive: Drive, child_pipes: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    turn, records = await drive("exit-early", env={"FAKE_ACP_CHILD_PIPES": child_pipes})
    assert _GROUP_LEFT in caplog.text  # the survivor is reported, found without a signal
    await _end_orphaned_helper(tmp_path)
    assert turn.failure is not None and turn.failure.kind is FailureKind.EARLY_EXIT
    assert "status 3" in turn.failure.message and turn.failure.stage == "session/prompt"
    assert _sent(records).count("session/prompt") == 1
    assert any(
        r["direction"] == "agent-stderr" and r["message"] == "agent crashed" for r in records
    )  # the last words are kept


@pytest.mark.parametrize("version", ["2", "true", '"1"', "1.0"])  # only the integer 1 is accepted
async def test_any_protocol_version_but_the_integer_one_is_typed(
    drive: Drive, version: str
) -> None:
    turn, _ = await drive("bad-version", env={"FAKE_ACP_VERSION": version})
    assert turn.failure is not None and turn.failure.kind is FailureKind.PROTOCOL
    assert turn.failure.stage == "initialize" and turn.agent is not None


async def test_a_turn_that_ends_with_nothing_is_reported_empty(drive: Drive) -> None:
    turn, _ = await drive("empty")
    assert turn.ok and turn.stop_reason == "end_turn" and turn.empty


async def test_usage_is_read_under_either_spelling(drive: Drive) -> None:
    turn, _ = await drive("snake-usage")
    assert turn.usage == Usage(4, 2, None)


async def test_the_agent_gets_only_the_environment_we_give_it(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACP_TEST_PARENT_ONLY", "1")
    turn, _ = await drive("env-echo")
    keys = json.loads(turn.text.split("env=", 1)[1])
    assert "FAKE_ACP_MODE" in keys and "ACP_TEST_PARENT_ONLY" not in keys


async def test_a_session_option_is_set_only_to_an_advertised_value(drive: Drive) -> None:
    turn, records = await drive("normal", config={"model": "verdict/m-b"})  # in a group
    assert turn.ok
    assert _sent(records) == [
        "initialize",
        "session/new",
        "session/set_config_option",
        "session/prompt",
    ]
    switch = next(r["message"] for r in records if "set_config" in r["message"].get("method", ""))
    assert switch["params"] == {
        "sessionId": "ses_fake",
        "configId": "model",
        "value": "verdict/m-b",
    }


@pytest.mark.parametrize(
    ("config", "how", "kind", "stage"),
    [
        ({"model": "m-zzz"}, "apply", FailureKind.PROTOCOL, "session/new"),  # never advertised
        ({"effort": "high"}, "apply", FailureKind.PROTOCOL, "session/new"),  # no such option
        ({"model": "verdict/m-b"}, "error", FailureKind.RPC_ERROR, "session/set_config_option"),
        ({"model": "verdict/m-b"}, "ignore", FailureKind.PROTOCOL, "session/set_config_option"),
    ],
    ids=["unadvertised-value", "unadvertised-option", "agent-refuses", "agent-does-not-apply"],
)
async def test_a_session_option_that_cannot_be_set_is_fatal_before_the_prompt(
    drive: Drive, config: dict[str, str], how: str, kind: FailureKind, stage: str
) -> None:
    turn, records = await drive("normal", config=config, env={"FAKE_ACP_CONFIG": how})
    assert turn.failure is not None and (turn.failure.kind, turn.failure.stage) == (kind, stage)
    assert "session/prompt" not in _sent(records)


async def test_recording_has_every_message_in_both_directions_with_secrets_removed(
    drive: Drive,
) -> None:
    turn, records = await drive(
        "secrets",
        secrets=["vwa1.literal-secret-value"],
        prompt_text="use vwa1.literal-secret-value",
    )
    assert turn.ok
    flat = json.dumps(records)
    for secret in ("sk-abcdefgh12345678", "vwa1.literal-secret-value"):
        assert secret not in flat  # the pattern scrubber and the named literal, each once
    assert "[REDACTED]" in flat and "vwa1" not in flat
    assert any(r["direction"] == "agent-stderr" for r in records)  # cut after scrubbing, not before
    kinds = [
        (r["direction"], r["message"].get("method") or "result")
        for r in records
        if r["direction"] != "agent-stderr"
    ]
    assert kinds == [
        ("client->agent", "initialize"),
        ("agent->client", "result"),
        ("client->agent", "session/new"),
        ("agent->client", "result"),
        ("client->agent", "session/prompt"),
        ("agent->client", "session/update"),
        ("agent->client", "session/update"),
        ("agent->client", "result"),
    ]
    assert [r["seq"] for r in records] == list(range(1, len(records) + 1))
    assert all(r["ts"].endswith("+00:00") for r in records)


async def test_a_malformed_line_is_scrubbed_before_it_is_cut(drive: Drive) -> None:
    turn, records = await drive("malformed-secret", secrets=["vwa1.literal-secret-value"])
    assert turn.failure is not None and turn.failure.kind is FailureKind.MALFORMED
    assert "vwa1" not in json.dumps(records)


async def test_failure_messages_never_carry_a_named_secret(drive: Drive) -> None:
    secret = "vwa1.literal-secret-value"
    turn, _ = await drive("normal", config={"model": secret}, secrets=[secret])
    assert turn.failure is not None and turn.failure.kind is FailureKind.PROTOCOL
    assert secret not in turn.failure.message and "[REDACTED]" in turn.failure.message


async def test_hostile_nesting_is_recorded_with_a_marker_not_raised(drive: Drive) -> None:
    turn, records = await drive("deep")
    assert turn.ok and turn.text.endswith("after")
    assert "[nested too deeply to record]" in json.dumps(records)


async def test_a_stream_of_notifications_cannot_starve_the_callers_cancel(drive: Drive) -> None:
    cancel, seen = asyncio.Event(), []

    def hook(record: dict[str, Any]) -> None:
        seen.append(record)
        if len(seen) == 50:  # the flood is on, and a ready line is always waiting
            cancel.set()

    turn, _ = await drive("flood", cancel=cancel, on_record=hook, turn_timeout=5)
    assert turn.ok and turn.stop_reason == "cancelled" and turn.cancel_sent


async def test_a_sink_that_fails_only_on_stderr_still_ends_in_callback_error(drive: Drive) -> None:
    def hook(record: dict[str, Any]) -> None:
        if record["direction"] == "agent-stderr":
            raise RuntimeError("disk full")

    turn, _ = await drive("secrets", on_record=hook)  # the agent writes a stderr line
    assert turn.failure is not None and turn.failure.kind is FailureKind.CALLBACK_ERROR


async def test_an_abandoned_rule_that_fails_later_is_never_logged_as_unretrieved(
    drive: Drive,
) -> None:
    async def fails_when_stopped(request: Mapping[str, Any]) -> bool:
        try:
            await asyncio.sleep(300)
        except asyncio.CancelledError:
            raise RuntimeError("late failure") from None
        return True

    loop = asyncio.get_running_loop()
    logged: list[str] = []
    loop.set_exception_handler(lambda _loop, context: logged.append(str(context.get("message"))))
    turn, _ = await drive("permission", permission_rule=fails_when_stopped, turn_timeout=0.5)
    await asyncio.sleep(0.1)
    gc.collect()
    loop.set_exception_handler(None)
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert not [m for m in logged if "never retrieved" in m]


@pytest.mark.parametrize("broken", ["sink", "rule", "async-rule"])
async def test_a_raising_callback_is_a_typed_failure_and_leaves_nothing(
    drive: Drive, tmp_path: Path, broken: str
) -> None:
    def boom(*_args: object) -> Any:
        raise RuntimeError("callback bug")

    async def async_boom(*_args: object) -> bool:
        raise RuntimeError("callback bug")

    if broken == "sink":
        env = {"PATH": os.environ["PATH"], "FAKE_ACP_MODE": "normal"}
        env["FAKE_ACP_PIDS"] = str(tmp_path / "pids")  # the fixture checks this file
        turn = await run_turn(
            [sys.executable, str(FAKE)],
            cwd=str(tmp_path / "work"),
            env=env,
            prompt="x",
            turn_timeout=5,
            sink=boom,
        )
    else:
        turn, _ = await drive(
            "permission", permission_rule=boom if broken == "rule" else async_boom
        )
    assert turn.failure is not None and turn.failure.kind is FailureKind.CALLBACK_ERROR


async def test_spawn_failure_and_bad_arguments_never_start_a_process(tmp_path: Path) -> None:
    common: dict[str, Any] = {"env": {}, "prompt": "x", "turn_timeout": 1, "sink": lambda r: None}
    turn = await run_turn([str(tmp_path / "no-such-agent")], cwd=str(tmp_path), **common)
    assert turn.failure is not None and turn.failure.kind is FailureKind.SPAWN
    with pytest.raises(ValueError, match="absolute"):
        await run_turn(["agent"], cwd="relative/dir", **common)
    with pytest.raises(ValueError, match="argv"):
        await run_turn([], cwd=str(tmp_path), **common)


@pytest.mark.parametrize("mode", ["cancel-eof", "cancel-malformed"])
async def test_timeout_cause_survives_cancel_teardown(
    drive: Drive, mode: str, tmp_path: Path
) -> None:
    turn, _ = await drive(mode, turn_timeout=0.2)
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.cancel_sent
    if mode == "cancel-eof":  # the agent left abruptly (os._exit) before shutdown
        await _end_orphaned_helper(tmp_path)


@pytest.mark.parametrize("mode", ["bad-jsonrpc", "bad-method"])
async def test_invalid_response_envelope_never_completes_the_prompt(
    drive: Drive, mode: str
) -> None:
    turn, _ = await drive(mode)
    assert turn.failure is not None and turn.failure.kind is FailureKind.PROTOCOL


async def test_prompt_result_cancels_outstanding_permission_before_returning(drive: Drive) -> None:
    async def hangs(request: Mapping[str, Any]) -> bool:
        await asyncio.Event().wait()
        return True

    turn, records = await drive("pending-permission", permission_rule=hangs)
    # The wire outcome is "cancelled", but the rule never decided (#1443): the
    # executor must not read this record as the rule's refusal.
    assert turn.cancel_sent is False
    assert [(p.allowed, p.option_id, p.decision) for p in turn.permissions] == [(False, None, None)]
    assert any(
        r["direction"] == "client->agent"
        and r["message"].get("result") == {"outcome": {"outcome": "cancelled"}}
        for r in records
    )


@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("open_pipes", [False, True])
async def test_cancellation_during_spawn_reaps_the_new_process_group(
    drive: Drive, monkeypatch: pytest.MonkeyPatch, repeat_cancel: bool, open_pipes: bool
) -> None:
    original = asyncio.create_subprocess_exec
    original_communicate = asyncio.subprocess.Process.communicate
    spawned = asyncio.Event()
    release = asyncio.Event()
    pipe_eof = asyncio.Event()
    processes: list[asyncio.subprocess.Process] = []

    async def held_pipe(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
        # Model a pipe inherited by a process outside the group: EOF never arrives.
        await pipe_eof.wait()
        return await original_communicate(proc)

    if open_pipes:
        monkeypatch.setattr(asyncio.subprocess.Process, "communicate", held_pipe)

    async def delayed(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await original(*args, **kwargs)
        processes.append(proc)
        spawned.set()
        await release.wait()
        return proc

    async def checkpoint() -> None:
        # Let an already queued cancellation run, without relying on elapsed time.
        ready = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(ready.set_result, None)
        await ready

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    task = asyncio.create_task(drive("silent"))
    try:
        await asyncio.wait_for(spawned.wait(), 5)
        task.cancel()
        await checkpoint()
        assert not task.done(), "cancellation returned before the spawn handle was recovered"
        if repeat_cancel:
            task.cancel()
            await checkpoint()
            assert not task.done(), "a second cancellation abandoned spawn cleanup"
        release.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done, "spawn cleanup waited indefinitely for pipe EOF"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].returncode is not None
        assert not _alive(processes[0].pid)
        with pytest.raises(ProcessLookupError):
            os.killpg(processes[0].pid, 0)
    finally:
        release.set()
        pipe_eof.set()
        await asyncio.gather(task, return_exceptions=True)
        for proc in processes:
            if _alive(proc.pid):
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.communicate()
