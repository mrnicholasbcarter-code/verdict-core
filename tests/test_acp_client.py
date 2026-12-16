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
    try:
        turn, records = await drive(
            "slow-new", idle_output_seconds=idle, env={"FAKE_ACP_GATE": str(gate)}, on_record=mark
        )
        await asyncio.wait_for(opener, timeout=5)
    finally:
        # Never leave the opener pending, even when drive() raises (#1443 review).
        opener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await opener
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
    drive: Drive, child_pipes: str
) -> None:
    turn, records = await drive("exit-early", env={"FAKE_ACP_CHILD_PIPES": child_pipes})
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


@pytest.mark.xfail(
    strict=True,
    reason="#1452 merge 2: needs the systemd-scope containment (acp_containment.py, ADR-056)",
)
async def test_a_helper_that_left_the_agent_group_is_gone_when_the_turn_returns(
    drive: Drive, tmp_path: Path
) -> None:
    """Issue #1452: the group id does not reach a helper that called setsid. On main the
    client signals the group by number only, so the helper survives run_turn."""
    turn, _ = await drive("normal", env={"FAKE_ACP_CHILD_SETSID": "1"})
    assert turn.failure is None
    agent_pid, helper_pid = (int(p) for p in (tmp_path / "pids").read_text().split())
    assert not _alive(agent_pid)
    assert not _alive(helper_pid), "helper outlived the attempt it was started by"


@pytest.mark.parametrize("mode", ["cancel-eof", "cancel-malformed", "cancel-bad-result"])
async def test_timeout_cause_survives_cancel_teardown(drive: Drive, mode: str) -> None:
    turn, _ = await drive(mode, turn_timeout=0.2)
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    assert turn.cancel_sent


async def test_a_rule_finishing_does_not_restart_the_idle_bound(drive: Drive) -> None:
    """#1443 review: the idle bound measures the agent's silence. A permission rule of ours
    that finishes is not a message from the agent, so it must not restart the bound: the
    agent asks once and then says nothing, and the idle cancel comes one idle bound after
    that request, not one idle bound after the rule answered."""
    idle, rule_takes = 1.0, 0.8
    marks: dict[str, float] = {}

    async def slow_allow(request: Mapping[str, Any]) -> bool:
        marks["rule"] = time.monotonic()  # the request has just arrived
        await asyncio.sleep(rule_takes)
        return True

    def stamp(record: dict[str, Any]) -> None:
        if record["direction"] == "client->agent" and record["message"].get("method") == (
            "session/cancel"
        ):
            marks.setdefault("cancel", time.monotonic())

    turn, _ = await drive(
        "deaf-permission", permission_rule=slow_allow, idle_output_seconds=idle, on_record=stamp
    )
    assert turn.cancel_sent and turn.cancel_reason == "idle"
    assert [p.decision for p in turn.permissions] == [True]
    # One idle bound after the request (about 1.0s); restarting it at the rule's answer
    # would put the cancel at about 1.8s. The margin is 0.4s either side.
    assert marks["cancel"] - marks["rule"] < idle + rule_takes / 2


@pytest.mark.parametrize("result", ["{}", "null", "3", '"text"', "[]"])
async def test_the_deadline_survives_any_result_shape_after_its_cancel(
    drive: Drive, result: str
) -> None:
    """#1443 review: once Verdict's deadline sent session/cancel, the agent's prompt reply
    is the deadline's, whatever its result is: an object without a stopReason, null, a
    scalar or an array. None of them turns the timeout into a protocol failure."""
    turn, records = await drive(
        "cancel-bad-result", turn_timeout=0.2, env={"FAKE_ACP_RESULT": result}
    )
    assert turn.cancel_sent and turn.cancel_reason == "timeout"
    assert turn.failure is not None and turn.failure.kind is FailureKind.TIMEOUT
    # The agent's reply after the cancel was read, so the deadline did not win by grace.
    cancel_seq = next(
        r["seq"]
        for r in records
        if r["direction"] == "client->agent" and r["message"].get("method") == "session/cancel"
    )
    assert [
        r["message"]["result"]
        for r in records
        if r["direction"] == "agent->client" and r["seq"] > cancel_seq and "result" in r["message"]
    ] == [json.loads(result)]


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


async def test_a_reap_that_fails_during_cancel_keeps_the_cancellation_and_kills_the_group(
    drive: Drive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spawn succeeds after the caller cancelled, but reaping it fails (#1443 review).

    The failed reap must not replace the cancellation the caller asked for, the new process
    group is still killed and its leader reaped, and no task the reaper started is left running
    before ``CancelledError`` propagates.
    """
    original = asyncio.create_subprocess_exec
    spawned = asyncio.Event()
    release = asyncio.Event()
    processes: list[asyncio.subprocess.Process] = []

    async def delayed(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await original(*args, **kwargs)
        processes.append(proc)
        spawned.set()
        await release.wait()
        return proc

    reapers: list[Any] = []

    async def failing_shutdown(self: Any, *, polite: bool) -> None:
        reapers.append(self)
        raise RuntimeError("the reap failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    monkeypatch.setattr("verdict.orchestration.acp_client._Run.shutdown", failing_shutdown)
    # A caller's cancel event gives the reaper a task that only that event would end.
    task = asyncio.create_task(drive("silent", cancel=asyncio.Event()))
    try:
        await asyncio.wait_for(spawned.wait(), 5)
        task.cancel()
        release.set()
        done, _ = await asyncio.wait({task}, timeout=10)
        assert task in done, "the failed reap held the cancellation"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].returncode is not None, "the leader was not reaped"
        assert not _alive(processes[0].pid)
        with pytest.raises(ProcessLookupError):
            os.killpg(processes[0].pid, 0)
        assert len(reapers) == 1 and reapers[0].cancel_task is not None
        assert all(started.done() for started in reapers[0].tasks), "the reaper left tasks running"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        for proc in processes:
            if _alive(proc.pid):
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()


async def test_a_non_oserror_from_spawn_during_cancel_keeps_the_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spawn that raises a non-OSError after the caller cancelled still ends CancelledError.

    The spawn's own exception must not replace the cancellation the caller asked for
    (#1443 review finding 13).
    """
    started = asyncio.Event()
    release = asyncio.Event()

    async def failing_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        started.set()
        await release.wait()
        raise RuntimeError("spawn failed after the caller cancelled")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_spawn)
    task = asyncio.create_task(
        run_turn(
            [sys.executable, str(FAKE)],
            cwd=str(tmp_path),
            env={},
            prompt="do it",
            sink=lambda record: None,
            turn_timeout=10.0,
        )
    )
    await started.wait()
    task.cancel()
    release.set()
    done, _ = await asyncio.wait({task}, timeout=5)
    assert task in done, "spawn cleanup waited indefinitely"
    with pytest.raises(asyncio.CancelledError):
        await task
