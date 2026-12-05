"""An asyncio Agent Client Protocol (ACP) client over stdio (#1425, epic #1421).

``await run_turn(...)`` starts an agent process from the caller's argv, environment and
working directory, runs initialize, session/new and one session/prompt turn, and returns a
typed ``AcpTurn``. It knows nothing about any particular agent. Standard library only.

* Every message in both directions goes to the caller's ``sink`` after
  ``scrub_secrets`` and the caller's named literals. Fields and notifications the client
  does not understand stay in that recording (and in ``AcpTurn.updates``) and are
  otherwise ignored. Only the recording and failure messages are scrubbed: the fields of
  ``AcpTurn`` hold the agent's own output.
* A permission request is answered by the caller's rule (a function or a coroutine
  function) running as its own task: the deadline and a cancel never wait for it, and the
  default refuses. A synchronous rule or sink runs on the event loop and must return
  promptly.
* ``turn_timeout`` is the caller's. On timeout (or when the caller sets the ``cancel``
  event) the client sends ``session/cancel`` and waits ``cancel_grace`` for the stop
  reason. Cancelling the task that awaits ``run_turn`` is the hard stop: nothing is sent.
  On every path the agent's whole process group is killed before the call returns.
* Failures are typed values, never a hang. A bug in a caller callback is a typed failure
  too. ``asyncio.CancelledError`` and other ``BaseException`` pass through, after cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import signal
import subprocess  # only for the PIPE constants: asyncio starts the process
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from verdict import __version__
from verdict.orchestration.receipt import REDACTED, scrub_secrets

_log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
_RAW_LIMIT = 2000  # characters of a malformed line or stderr line kept in the recording
_MAX_DEPTH = 64  # nesting kept in the recording
_EXIT_POLL = 0.05  # seconds between looks at whether the agent process has exited
_RAW_DIRECTIONS = ("agent-stderr", "agent-stdout-malformed")
_STREAM_LIMIT = 8 * 1024 * 1024  # bytes per line; asyncio's default of 64 KiB is too small
_STOP_JOIN = 0.5  # seconds a cancelled rule or reader gets to end, from when it was told to

Sink = Callable[[dict[str, Any]], None]
PermissionRule = Callable[[Mapping[str, Any]], bool | Awaitable[bool]]


def refuse_all(request: Mapping[str, Any]) -> bool:
    """The default permission rule: every request is refused."""
    return False


class FailureKind(str, Enum):
    SPAWN = "spawn"  # the agent process could not be started
    RPC_ERROR = "rpc_error"  # a JSON-RPC error answered a request
    MALFORMED = "malformed"  # a line that is not a JSON object, or is over the line limit
    PROTOCOL = "protocol"  # valid JSON the protocol does not allow here
    EARLY_EXIT = "early_exit"  # the agent went away before answering
    TIMEOUT = "timeout"  # no answer within the caller's time
    CANCELLED = "cancelled"  # the caller cancelled before a turn existed
    CALLBACK_ERROR = "callback_error"  # the caller's sink or permission rule raised


@dataclass(frozen=True)
class Failure:
    kind: FailureKind
    stage: str  # the request in flight: initialize, session/new, session/prompt, or spawn
    message: str
    code: int | None = None  # the JSON-RPC error code, when there was one
    data: Any = None  # the JSON-RPC error data, scrubbed


@dataclass(frozen=True)
class AgentInfo:
    name: str | None
    version: str | None
    protocol_version: int | None


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class ToolCall:
    event: str  # tool_call or tool_call_update
    tool_call_id: str | None
    status: str | None
    kind: str | None
    title: str | None
    paths: tuple[str, ...]  # from locations
    raw: Mapping[str, Any]


@dataclass(frozen=True)
class PermissionRecord:
    """One answered permission request.

    ``allowed`` and ``option_id`` are the wire outcome. ``decision`` is the rule's own
    answer, kept apart from it (#1443): ``True`` or ``False`` when the rule decided,
    ``None`` when the client answered ``cancelled`` without asking it or before it
    finished (after ``session/cancel``, or because the prompt result arrived first).
    Only ``decision is False`` is a refusal by the rule.
    """

    request: Mapping[str, Any]
    allowed: bool
    option_id: str | None  # None: answered "cancelled" (nothing suitable offered, or after cancel)
    decision: bool | None = None


@dataclass(frozen=True)
class AcpTurn:
    """What happened, success or not. Partial state is kept when ``failure`` is set."""

    failure: Failure | None = None
    agent: AgentInfo | None = None
    session_id: str | None = None
    stop_reason: str | None = None
    usage: Usage | None = None  # None when the agent sent no (or unreadable) usage
    text: str = ""  # agent_message_chunk text, in order
    tool_calls: tuple[ToolCall, ...] = ()
    permissions: tuple[PermissionRecord, ...] = ()
    updates: tuple[Mapping[str, Any], ...] = ()  # every session/update body, raw, in order
    cancel_sent: bool = False  # a rejected permission can also end a turn "cancelled"
    cancel_reason: str = ""  # "timeout", "caller", or "idle" when cancel_sent is True

    @property
    def ok(self) -> bool:
        return self.failure is None

    @property
    def empty(self) -> bool:
        """An ``end_turn`` with no message text and no tool call: nothing was done."""
        return (
            self.ok
            and self.stop_reason == "end_turn"
            and not self.text.strip()
            and not self.tool_calls
        )


def _scrub(value: Any, secrets: Sequence[str], depth: int = 0) -> Any:
    """``value`` with the caller's literals and credential patterns removed from every string.

    Nesting past ``_MAX_DEPTH`` is replaced by a marker, so hostile depth cannot raise."""
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, REDACTED)
        return scrub_secrets(value)
    if isinstance(value, list | dict) and depth >= _MAX_DEPTH:
        return "[nested too deeply to record]"
    if isinstance(value, list):
        return [_scrub(item, secrets, depth + 1) for item in value]
    if isinstance(value, dict):
        return {
            _scrub(k, secrets, depth + 1): _scrub(v, secrets, depth + 1) for k, v in value.items()
        }
    return value


def _clip(value: Any) -> Any:
    """Cap a recorded raw line, after it was scrubbed whole (a cut must not split a secret)."""
    if isinstance(value, str):
        return value[:_RAW_LIMIT]
    if isinstance(value, dict) and isinstance(value.get("raw"), str):
        return {**value, "raw": value["raw"][:_RAW_LIMIT]}
    return value


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _count(value: Any) -> int | None:
    return value if type(value) is int else None


def _usage(raw: Any) -> Usage | None:
    """Token counts, read under either spelling; None when the agent sent none we can read."""
    if not isinstance(raw, dict):
        return None

    def count(*names: str) -> int | None:
        return next((c for c in (_count(raw.get(n)) for n in names) if c is not None), None)

    usage = Usage(
        count("inputTokens", "input_tokens"),
        count("outputTokens", "output_tokens"),
        count("totalTokens", "total_tokens"),
    )
    return usage if usage != Usage(None, None, None) else None


def _option(options: Any, config_id: str) -> Mapping[str, Any]:
    found = (
        [o for o in options if isinstance(o, dict) and o.get("id") == config_id]
        if isinstance(options, list)
        else []
    )
    return found[0] if found else {}


def _offered(options: Any, config_id: str) -> set[Any]:
    """The values a select option offers, groups flattened; empty if it is not a select."""
    option = _option(options, config_id)
    items = option.get("options") if option.get("type") == "select" else None
    values: set[Any] = set()
    for item in items if isinstance(items, list) else []:
        nested = item.get("options") if isinstance(item, dict) else None
        for entry in nested if isinstance(nested, list) else [item]:
            if isinstance(entry, dict) and isinstance(entry.get("value"), str):
                values.add(entry["value"])
    return values


def _current(options: Any, config_id: str) -> Any:
    return _option(options, config_id).get("currentValue")


def _consume(task: asyncio.Future[Any]) -> None:
    """Retrieve a finished task's exception, so asyncio does not log it as never retrieved."""
    if not task.cancelled():
        task.exception()


class _TurnError(Exception):
    def __init__(self, failure: Failure) -> None:
        super().__init__(failure.message)
        self.failure = failure


def _fail(kind: FailureKind, stage: str, message: str) -> _TurnError:
    return _TurnError(Failure(kind, stage, message))


def _group_members(pgid: int) -> list[int]:
    """PIDs whose process group is ``pgid``, read from ``/proc`` without any signal.

    Best effort and Linux only: without ``/proc`` nothing is found. A diagnostic,
    never proof: once the agent is reaped the id may also name an unrelated group.
    """
    members: list[int] = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return members
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                stat = handle.read()
        except OSError:
            continue  # the process ended while we looked
        # "pid (comm) state ppid pgrp ...": comm may hold spaces or ")".
        fields = stat.rpartition(")")[2].split()
        if len(fields) > 2 and fields[2] == str(pgid):
            members.append(int(name))
    return members


class _Run:
    """One agent process and the state of one turn. Everything runs on the event loop."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        sink: Sink,
        rule: PermissionRule,
        cancel: asyncio.Event | None,
        secrets: Sequence[str],
        cancel_grace: float,
        exit_grace: float,
        idle_output_seconds: float | None = None,
    ) -> None:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        self.proc, self.stdin, self.stdout, self.stderr = proc, proc.stdin, proc.stdout, proc.stderr
        self.sink, self.rule, self.cancel_event = sink, rule, cancel
        self.secrets, self.cancel_grace, self.exit_grace = tuple(secrets), cancel_grace, exit_grace
        self.idle_output_seconds = idle_output_seconds
        self.stage, self.seq, self.next_id = "spawn", 0, 1
        self.cancel_sent, self.cancel_reason = False, ""
        self.cancel_deadline: float | None = None
        self.agent: AgentInfo | None = None
        self.session_id: str | None = None
        self.stop_reason: str | None = None
        self.usage: Usage | None = None
        self.text: list[str] = []
        self.tool_calls: list[ToolCall] = []
        self.permissions: list[PermissionRecord] = []
        self.updates: list[Mapping[str, Any]] = []
        self.tasks: list[asyncio.Future[Any]] = []
        self.pending: dict[asyncio.Future[bool], tuple[Any, Mapping[str, Any], list[Any]]] = {}
        self.stderr_task: asyncio.Future[None] | None = None
        self.sink_failure: str | None = None
        self.read_task: asyncio.Future[bytes] | None = None
        self.exit_task: asyncio.Future[int] | None = None
        self.cancel_task: asyncio.Future[Any] | None = None

    def start(self) -> None:
        self.exit_task = asyncio.ensure_future(self._watch_exit())
        self.stderr_task = asyncio.ensure_future(self._drain_stderr())
        if self.cancel_event is not None:
            self.cancel_task = asyncio.ensure_future(self.cancel_event.wait())
        self.tasks.extend(t for t in (self.exit_task, self.stderr_task, self.cancel_task) if t)
        # True once our own cancel (timeout or caller) is in its grace period: any failure
        # that arrives during it is the teardown of that cancel, not a new origin.
        self.timeout_originated = False
        # Last time we got any inbound message from the agent; None until we hear something.
        self.last_message_at: float | None = None
        # The idle bound covers the turn only: setup has its own timeout, and a
        # session/cancel before session/prompt has no session to cancel.
        self.turn_started = False
        # Tasks told to stop (permission rules, readers), with the time each was first
        # told: shutdown joins each only for what remains of its own bound (#1443).
        self.stopped: dict[asyncio.Future[Any], float] = {}
        # The process group is signalled at most once per turn, by shutdown only
        # (#1443). A further cancellation only sets ``hard_stop``, which ends a
        # polite wait early; shutdown then makes its one group kill.
        self.group_signalled = False
        self.group_left_unsignalled = False
        self.hard_stop = asyncio.Event()

    async def _watch_exit(self) -> int:
        # Not Process.wait(): on Python 3.11 and 3.12 that does not return while a helper
        # the agent started still holds its pipes open, and returncode is set at once.
        while self.proc.returncode is None:
            await asyncio.sleep(_EXIT_POLL)
        return self.proc.returncode

    async def _drain_stderr(self) -> None:
        # Always drained: an agent that fills its stderr pipe would block.
        while True:
            try:
                line = await self.stderr.readline()
            except ValueError:  # over the line limit: asyncio discarded it, keep reading
                continue
            except OSError:
                return
            if not line:
                return
            self._record("agent-stderr", line.decode("utf-8", "replace").rstrip(), strict=False)

    # --- recording and sending ---------------------------------------------------------
    def _record(self, direction: str, message: Any, *, strict: bool = True) -> None:
        self.seq += 1
        scrubbed = _scrub(message, self.secrets)
        record = {
            "seq": self.seq,
            "ts": datetime.now(timezone.utc).isoformat(),
            "direction": direction,
            "message": _clip(scrubbed) if direction in _RAW_DIRECTIONS else scrubbed,
        }
        try:
            self.sink(record)
        except Exception as exc:
            # Remembered, so a failure met off the main path (the stderr reader) still ends
            # the turn as callback_error: an incomplete recording is never a quiet success.
            self.sink_failure = self.sink_failure or f"sink raised {type(exc).__name__}"
            if strict:
                raise _fail(FailureKind.CALLBACK_ERROR, self.stage, self.sink_failure) from exc

    def _send(self, message: dict[str, Any]) -> None:
        self._record("client->agent", message)
        # The transport buffers the bytes, so a large prompt to an agent that has stopped
        # reading cannot block the loop; a dead agent is noticed through its exit.
        with contextlib.suppress(OSError, RuntimeError):
            self.stdin.write((json.dumps(message) + "\n").encode("utf-8"))

    def _reply(self, request_id: Any, result: Any = None, error: Any = None) -> None:
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        body.update({"error": error} if error else {"result": result})
        self._send(body)

    def _begin_cancel(self, reason: str) -> None:
        # Cancel once. A second call must not move the deadline: an agent that
        # ignores session/cancel would otherwise hold the turn open for ever.
        if self.cancel_sent:
            return
        self.cancel_sent, self.cancel_reason = True, reason
        self.cancel_deadline = time.monotonic() + self.cancel_grace
        self.timeout_originated = reason == "timeout"
        params = {"sessionId": self.session_id}
        self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": params})
        # The protocol requires every pending permission request to be answered cancelled.
        # The rule is told to stop here and joined only, bounded, at shutdown.
        self._stop_pending_rules()

    def _stop_pending_rules(self) -> None:
        """Answer every pending permission request ``cancelled`` and stop its rule.

        The wire answer is ``cancelled`` even when the rule has already returned (a
        caller cancel revokes a decided allow), but a rule that returned keeps its
        decision in the record (#1443): stopping it does not erase what it decided.
        Only a rule still running is cancelled and joined, bounded, at shutdown.
        """
        for task, (request_id, request, offered) in list(self.pending.items()):
            decision: bool | None = None
            if task.done() and not task.cancelled() and task.exception() is None:
                decision = bool(task.result())
            else:
                task.cancel()
                self.stopped.setdefault(task, time.monotonic())
            self._answer(request_id, request, offered, None, decision=decision)
        self.pending.clear()

    def _cancel_pending_permissions(self) -> None:
        """Answer every still-pending permission request cancelled, so we never return success
        with an unanswered request (ADR-054 decision 6: Verdict's own record wins).
        Also cancel the rule tasks: leaving them running can answer after we have already
        stopped caring. A rule that already returned keeps its decision in the record."""
        self._stop_pending_rules()

    def _teardown_is_timeout(self) -> bool:
        """True while our own cancel (timeout origin) is in its grace period: any failure now is
        the teardown of that cancel, so the real origin stays TIMEOUT."""
        return self.cancel_deadline is not None and self.timeout_originated

    async def _next(self, limit: float) -> tuple[str, bytes]:
        """The next event before ``limit`` (a monotonic time): line, eof, toolong, rule,
        cancel, exit or idle. A leader that exited is noticed even if a helper holds the pipes."""
        assert self.exit_task is not None
        if self.read_task is None:
            self.read_task = asyncio.ensure_future(self.stdout.readline())
        waiting: set[asyncio.Future[Any]] = {self.read_task, self.exit_task, *self.pending}
        if self.cancel_task is not None:
            waiting.add(self.cancel_task)
        # The wait is bounded by the turn/cancel deadline, and by the idle bound once
        # we have heard from the agent: silence past idle_output_seconds ends as stalled.
        if (
            self.idle_output_seconds is not None
            and self.turn_started
            and self.last_message_at is not None
            and not self.cancel_sent
        ):
            idle_deadline = self.last_message_at + self.idle_output_seconds
            limit = min(limit, idle_deadline)
        done, _ = await asyncio.wait(
            waiting, timeout=max(0.0, limit - time.monotonic()), return_when=asyncio.FIRST_COMPLETED
        )
        if done == {self.exit_task}:  # give the pipe a moment: what it wrote before dying
            await asyncio.wait({self.read_task}, timeout=0.2)
            done = {self.read_task} if self.read_task.done() else done
        # A finished rule and a cancel come before a ready line, so a stream of notifications
        # cannot starve them. A caller cancel always wins: an allow_once answered just before
        # the cancel is processed is still revoked by the cancel below.
        if self.cancel_task is not None and self.cancel_task in done:
            self.cancel_task = None
            return "cancel", b""
        if done & set(self.pending):
            self.last_message_at = time.monotonic()
            return "rule", b""
        if self.read_task in done:
            task, self.read_task = self.read_task, None
            try:
                line = task.result()
            except ValueError:
                return "toolong", b""
            except OSError:
                return "eof", b""
            if line:
                self.last_message_at = time.monotonic()
            return ("line", line) if line else ("eof", b"")
        return ("exit", b"") if self.exit_task in done else ("idle", b"")

    async def _early_exit(self, what: str) -> _TurnError:
        assert self.exit_task is not None
        await asyncio.wait({self.exit_task}, timeout=1)
        if self.exit_task.done():
            status = f"with status {self.proc.returncode}"
        else:
            status = "(its pipe closed, the process kept running)"
        message = f"agent {what} {status} before answering {self.stage}"
        return _fail(FailureKind.EARLY_EXIT, self.stage, message)

    def _parse(self, raw: bytes) -> dict[str, Any]:
        line = raw.decode("utf-8", "replace")
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            message = None
        if not isinstance(message, dict):
            self._record("agent-stdout-malformed", {"raw": line.rstrip()})
            raise _fail(
                FailureKind.MALFORMED, self.stage, "agent wrote a line that is not a JSON object"
            )
        self._record("agent->client", message)
        return message

    async def _request(
        self, method: str, params: dict[str, Any], timeout: float, *, turn: bool = False
    ) -> Mapping[str, Any]:
        """Send a request and pump agent messages until its response; deadline-bound."""
        self.stage = method
        request_id, self.next_id = self.next_id, self.next_id + 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            if self.sink_failure:
                raise _fail(FailureKind.CALLBACK_ERROR, method, self.sink_failure)
            limit = deadline if self.cancel_deadline is None else self.cancel_deadline
            if time.monotonic() >= limit:
                if self.cancel_deadline is not None:
                    message = f"no answer to session/cancel within {self.cancel_grace:g}s"
                    raise _fail(FailureKind.TIMEOUT, method, message)
                if not turn:
                    raise _fail(
                        FailureKind.TIMEOUT, method, f"no answer to {method} within {timeout:g}s"
                    )
                self._begin_cancel("timeout")
                continue
            kind, raw = await self._next(limit)
            if kind == "cancel":
                if not turn:
                    raise _fail(FailureKind.CANCELLED, method, "cancelled before the turn started")
                if self.cancel_deadline is None:
                    self._begin_cancel("caller")
            elif kind == "rule":
                for task in [t for t in self.pending if t.done()]:
                    self._finish_rule(task)
            elif kind == "line":
                if raw.strip():
                    try:
                        result = self._dispatch(self._parse(raw), request_id)
                    except _TurnError as err:
                        if (
                            self._teardown_is_timeout()
                            and err.failure.kind is FailureKind.MALFORMED
                        ):
                            raise _fail(
                                FailureKind.TIMEOUT,
                                method,
                                f"no answer within {timeout:g}s (cancelled)",
                            ) from None
                        raise
                    if result is not None:
                        self._cancel_pending_permissions()
                        return result
            elif kind == "toolong":
                self._record("agent-stdout-malformed", {"raw": f"line over {_STREAM_LIMIT} bytes"})
                if self._teardown_is_timeout():
                    raise _fail(
                        FailureKind.TIMEOUT, method, f"no answer within {timeout:g}s (cancelled)"
                    )
                raise _fail(
                    FailureKind.MALFORMED, method, f"agent wrote a line over {_STREAM_LIMIT} bytes"
                )
            elif kind in ("eof", "exit"):
                if self._teardown_is_timeout():
                    raise _fail(
                        FailureKind.TIMEOUT, method, f"no answer within {timeout:g}s (cancelled)"
                    )
                raise await self._early_exit("closed its output" if kind == "eof" else "exited")
            elif (
                kind == "idle"
                and turn
                and not self.cancel_sent
                and self.idle_output_seconds is not None
                and self.last_message_at is not None
                and time.monotonic() - self.last_message_at >= self.idle_output_seconds
            ):
                self._begin_cancel("idle")
                continue

    def _dispatch(self, message: dict[str, Any], request_id: int) -> Mapping[str, Any] | None:
        if message.get("jsonrpc") != "2.0":
            raise _fail(
                FailureKind.PROTOCOL,
                self.stage,
                f"agent answered without a jsonrpc 2.0 envelope: {message.get('jsonrpc')!r}",
            )
        method = message.get("method")
        if "method" in message:  # carries a method key: a request, never a response
            self.last_message_at = time.monotonic()
            if isinstance(method, str):
                if "id" in message:
                    self._on_request(method, message["id"], message.get("params"))
                elif method == "session/update":
                    self._on_update(message.get("params"))
                return None  # unknown notifications stay in the recording only
            raise _fail(
                FailureKind.PROTOCOL, self.stage, "agent sent a request without a valid method"
            )
        # no method key: a response to one of our requests
        if type(message.get("id")) is not int or message["id"] != request_id:
            return None  # a response to nothing we asked: recorded, ignored
        if message.get("error") is not None:
            raise _TurnError(self._rpc_failure(message["error"]))
        result = message.get("result")
        if not isinstance(result, dict):
            raise _fail(
                FailureKind.PROTOCOL, self.stage, f"{self.stage} answered without a result object"
            )
        return result

    def _rpc_failure(self, error: Any) -> Failure:
        body = error if isinstance(error, dict) else {"message": error}
        message, code = str(body.get("message")), _count(body.get("code"))
        return Failure(FailureKind.RPC_ERROR, self.stage, message, code, body.get("data"))

    def _on_update(self, params: Any) -> None:
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            return
        self.updates.append(update)
        kind = update.get("sessionUpdate")
        content = update.get("content")
        if (
            kind == "agent_message_chunk"
            and isinstance(content, dict)
            and content.get("type") == "text"
        ):
            self.text.append(_text(content.get("text")) or "")
        elif kind in ("tool_call", "tool_call_update"):
            locations = update.get("locations")
            places = locations if isinstance(locations, list) else []
            paths = tuple(
                p["path"] for p in places if isinstance(p, dict) and isinstance(p.get("path"), str)
            )
            self.tool_calls.append(
                ToolCall(
                    event=str(kind),
                    tool_call_id=_text(update.get("toolCallId")),
                    status=_text(update.get("status")),
                    kind=_text(update.get("kind")),
                    title=_text(update.get("title")),
                    paths=paths,
                    raw=update,
                )
            )

    async def _decide(self, request: Mapping[str, Any]) -> bool:
        verdict: Any = self.rule(request)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        return bool(verdict)

    def _on_request(self, method: str, request_id: Any, params: Any) -> None:
        if method != "session/request_permission":  # fs/* and terminal/* are not advertised
            self._reply(request_id, error={"code": -32601, "message": "Method not found"})
            return
        request = params if isinstance(params, dict) else {}
        options = request.get("options")
        offered = [o for o in options if isinstance(o, dict)] if isinstance(options, list) else []
        if self.cancel_sent:  # after session/cancel every request is answered cancelled, unasked
            self._answer(request_id, request, offered, None)
        else:  # its own task: the pump keeps reading, and still sees the deadline and a cancel
            task = asyncio.ensure_future(self._decide(request))
            task.add_done_callback(_consume)
            self.pending[task] = (request_id, request, offered)

    def _finish_rule(self, task: asyncio.Future[bool]) -> None:
        request_id, request, offered = self.pending.pop(task)
        try:
            allowed = task.result()
        except Exception as exc:
            message = f"permission rule raised {type(exc).__name__}"
            raise _fail(FailureKind.CALLBACK_ERROR, self.stage, message) from exc
        self._answer(request_id, request, offered, allowed, decision=allowed)

    def _answer(
        self,
        request_id: Any,
        request: Mapping[str, Any],
        offered: list[Any],
        allowed: bool | None,
        *,
        decision: bool | None = None,
    ) -> None:
        """Answer a permission request: allow_once or reject_once by kind; None is cancelled.

        ``decision`` is what the rule decided, recorded apart from the wire answer.
        """
        kind = None if allowed is None else "allow_once" if allowed else "reject_once"
        chosen = next(
            (_text(o.get("optionId")) for o in offered if kind and o.get("kind") == kind), None
        )
        outcome = (
            {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
        )
        record = PermissionRecord(request, bool(allowed and chosen), chosen, decision=decision)
        self.permissions.append(record)
        self._reply(request_id, {"outcome": outcome})

    # --- the turn ----------------------------------------------------------------------
    async def _set_config(
        self, session: Mapping[str, Any], config_id: str, value: str, timeout: float
    ) -> None:
        """Switch one session option (a model, a mode), only to a value the agent advertised."""
        stage = "session/set_config_option"
        if value not in _offered(session.get("configOptions"), config_id):
            message = f"the agent did not advertise {config_id}={value!r} in its session"
            raise _fail(FailureKind.PROTOCOL, "session/new", message)
        params = {"sessionId": self.session_id, "configId": config_id, "value": value}
        answer = await self._request(stage, params, timeout)
        if _current(answer.get("configOptions"), config_id) != value:
            raise _fail(
                FailureKind.PROTOCOL, stage, f"the agent did not apply {config_id}={value!r}"
            )

    async def drive(
        self,
        cwd: str,
        prompt: str,
        config: Mapping[str, str],
        setup_timeout: float,
        turn_timeout: float,
    ) -> None:
        client = {"name": "verdict", "version": __version__}
        init = await self._request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {}, "clientInfo": client},
            setup_timeout,
        )
        info = init.get("agentInfo")
        info = info if isinstance(info, dict) else {}
        version = _count(init.get("protocolVersion"))
        self.agent = AgentInfo(_text(info.get("name")), _text(info.get("version")), version)
        if version != PROTOCOL_VERSION:
            message = f"agent answered protocol version {init.get('protocolVersion')!r}, this client speaks {PROTOCOL_VERSION}"
            raise _fail(FailureKind.PROTOCOL, "initialize", message)
        new = await self._request("session/new", {"cwd": cwd, "mcpServers": []}, setup_timeout)
        session_id = _text(new.get("sessionId"))
        if not session_id:
            raise _fail(
                FailureKind.PROTOCOL, "session/new", "session/new answered without a sessionId"
            )
        self.session_id = session_id
        for config_id, value in config.items():
            await self._set_config(new, config_id, value, setup_timeout)
        params = {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]}
        # Seed idle tracking from the moment the prompt is sent: a silent agent
        # that never speaks again must be cut at the idle bound, not the turn timeout.
        self.turn_started = True
        if self.idle_output_seconds is not None:
            self.last_message_at = time.monotonic()
        result = await self._request("session/prompt", params, turn_timeout, turn=True)
        for task in [t for t in self.pending if t.done()]:  # a rule that failed before the response
            self._finish_rule(task)
        stop = _text(result.get("stopReason"))
        if stop is None:
            raise _fail(
                FailureKind.PROTOCOL,
                "session/prompt",
                "session/prompt answered without a stopReason",
            )
        self.stop_reason = stop
        self.usage = _usage(result.get("usage"))
        if self.cancel_reason == "timeout":
            message = f"no stop reason within {turn_timeout:g}s; cancelled, and the agent answered {stop!r}"
            raise _fail(FailureKind.TIMEOUT, "session/prompt", message)

    async def shutdown(self, *, polite: bool) -> None:
        """End the process and its whole group on every path, cancellation included."""
        try:
            if polite and self.exit_task is not None and not self.hard_stop.is_set():
                # A finished turn: EOF on stdin lets a well-behaved agent leave by itself.
                with contextlib.suppress(OSError, RuntimeError):
                    self.stdin.close()
                hard_stop: asyncio.Future[Any] = asyncio.ensure_future(self.hard_stop.wait())
                waiters: set[asyncio.Future[Any]] = {self.exit_task, hard_stop}
                try:
                    await asyncio.wait(
                        waiters, timeout=self.exit_grace, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    hard_stop.cancel()
        finally:
            self._signal_group_once()  # the one group kill, helpers the agent started included
            with contextlib.suppress(OSError, RuntimeError, AttributeError):
                self.stdin.transport.abort()
            # Rules and readers are told to stop, and joined below within a bound.
            for task in (*self.pending, self.read_task, self.cancel_task):
                if task is not None:
                    task.cancel()
                    self.stopped.setdefault(task, time.monotonic())
        # Bounded: reap the agent, and let the stderr reader take what the pipe still holds.
        ending = {t for t in (self.exit_task, self.stderr_task) if t is not None}
        if ending:
            await asyncio.wait(ending, timeout=1)
            for task in ending:
                task.cancel()
            await asyncio.wait(ending, timeout=1)
        if self.group_left_unsignalled:
            survivors = await asyncio.to_thread(_group_members, self.proc.pid)
            if survivors:
                _log.warning(
                    "acp agent %d was reaped before the group kill; %d process(es) may still "
                    "be in its group and were not signalled (the id is no longer provably "
                    "the agent's)",
                    self.proc.pid,
                    len(survivors),
                )
        # A rule or reader that stops within the bound has ended when the turn
        # returns; one that ignores cancellation for longer is left behind, never
        # waited for beyond the bound, so it cannot hold the turn open. The bound
        # runs from when each task was told to stop, not from here (#1443): one
        # told long ago (at session/cancel) has spent it and gets no fresh wait.
        for task, told_at in sorted(self.stopped.items(), key=lambda item: item[1]):
            remaining = told_at + _STOP_JOIN - time.monotonic()
            if remaining > 0 and not task.done():
                await asyncio.wait({task}, timeout=remaining)

    def _leader_unreaped(self) -> bool:
        """True while the agent itself has not been reaped, checked without reaping it."""
        if self.proc.returncode is not None:
            return False
        try:
            # WNOWAIT looks without reaping. ChildProcessError means it is already
            # reaped: a watcher thread can reap it before asyncio sets returncode.
            os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return False
        return True

    def _signal_group_once(self) -> None:
        """Send the turn's one ``SIGKILL`` to the agent's process group, if the id is ours.

        ``start_new_session`` made the agent's PID the group id and the session id,
        and a session leader cannot leave its group. So while the agent is unreaped
        its PID cannot be given to another process, the group exists, and only the
        agent's own session can be in it: the id names this agent's group. Once
        the agent is reaped and its group empties, the id can be reused by an
        unrelated group, so the client never signals it after the reap (#1443).
        Helpers that outlive an agent that already left are then not killed;
        shutdown reports any process still in the group, found without a signal.
        """
        if self.group_signalled:
            return
        self.group_signalled = True
        if not self._leader_unreaped():
            self.group_left_unsignalled = True
            return
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # no member left
        except PermissionError as exc:
            # Only ProcessLookupError means the group is gone; a refusal leaves the
            # cleanup unverified, so it is reported, never read as "gone" (#1443).
            _log.warning(
                "acp agent process group %d: SIGKILL refused (%s); cleanup unverified",
                self.proc.pid,
                exc,
            )

    def snapshot(self, failure: Failure | None) -> AcpTurn:
        return AcpTurn(
            failure,
            self.agent,
            self.session_id,
            self.stop_reason,
            self.usage,
            "".join(self.text),
            tuple(self.tool_calls),
            tuple(self.permissions),
            tuple(self.updates),
            self.cancel_sent,
            self.cancel_reason,
        )


async def _shut_down_owned(run: _Run, *, polite: bool) -> None:
    """Run ``run.shutdown`` in a task this call owns, shielded from cancellation.

    The spawn cleanup's pattern: a caller cancelled again while the group is
    being reaped must not cut the shutdown short, or the group and its readers
    outlive the turn. A cancellation during a polite shutdown makes it the hard
    stop: it asks the shutdown task to escalate, which ends the polite wait and
    makes that task's one group kill at once; the bounded reaping still
    completes, and only then does the cancellation propagate. This call never
    signals the group itself, however many cancellations arrive (#1443).
    """
    shutdown = asyncio.create_task(run.shutdown(polite=polite))
    cancelled = False
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError:
            cancelled = True
            run.hard_stop.set()  # escalate: the shutdown task alone signals the group
    shutdown.result()
    if cancelled:
        raise asyncio.CancelledError


async def run_turn(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    prompt: str,
    turn_timeout: float,
    sink: Sink,
    permission_rule: PermissionRule = refuse_all,
    config: Mapping[str, str] | None = None,
    cancel: asyncio.Event | None = None,
    secrets: Sequence[str] = (),
    setup_timeout: float = 30.0,
    cancel_grace: float = 2.0,
    exit_grace: float = 2.0,
    idle_output_seconds: float | None = None,
) -> AcpTurn:
    """Run one ACP turn on a fresh agent process and return what happened.

    ``cwd`` is the agent's working directory and the session's (ACP wants it absolute);
    ``env`` is the agent's whole environment, never inherited. ``cancel``, once set during
    the turn, makes the client send ``session/cancel``. ``config`` is applied after
    ``session/new`` (for example ``{"model": "<id>"}``), each only to a value the agent
    advertised in its session result; a refused or unapplied switch ends the turn before
    the prompt. ``secrets`` are literals removed from the recording on top of
    ``scrub_secrets``.
    """
    if not argv:
        raise ValueError("argv must name the agent command")
    if not os.path.isabs(cwd):
        raise ValueError("cwd must be an absolute path (ACP session/new)")
    proc = None
    run = None
    failure: Failure | None = None
    finished = False
    try:
        # Keep ownership of spawn even if the caller cancels before its handle arrives.
        spawn_task = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # one killpg takes the agent and its helpers
                limit=_STREAM_LIMIT,
            )
        )
        try:
            proc = await asyncio.shield(spawn_task)
        except asyncio.CancelledError:

            async def reap_spawn() -> None:
                try:
                    spawned = await spawn_task
                except OSError:
                    return  # spawn failed: there is no process to reap
                cleanup = _Run(
                    spawned, sink, permission_rule, cancel, secrets, cancel_grace, exit_grace
                )
                cleanup.start()
                # Reuse bounded pipe draining and group reaping, not communicate():
                # an inherited pipe can stay open after the group has been killed.
                await cleanup.shutdown(polite=False)

            cleanup_task = asyncio.create_task(reap_spawn())
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    continue  # another cancel must not abandon the owned process
            cleanup_task.result()
            raise
        run = _Run(
            proc,
            sink,
            permission_rule,
            cancel,
            secrets,
            cancel_grace,
            exit_grace,
            idle_output_seconds=idle_output_seconds,
        )
        run.start()
        await run.drive(cwd, prompt, config or {}, setup_timeout, turn_timeout)
        finished = True
    except OSError as exc:
        message = str(_scrub(f"could not start the agent: {exc}", secrets))
        return AcpTurn(failure=Failure(FailureKind.SPAWN, "spawn", message))
    except asyncio.CancelledError:
        # Cancelled mid-turn: the hard stop. The finally below runs the shutdown
        # with polite=False in a shielded task this call owns; that task alone
        # signals the group, once, and only while the agent is unreaped (#1443).
        raise
    except _TurnError as error:
        assert run is not None
        failure = error.failure
        if run.cancel_reason == "timeout" and failure.kind is FailureKind.RPC_ERROR:
            # Our own cancel caused it: the real origin is the timeout.
            message = (
                f"turn timed out and was cancelled; the agent then answered: {failure.message}"
            )
            failure = replace(failure, kind=FailureKind.TIMEOUT, message=message)
    finally:
        if run is not None:
            await _shut_down_owned(run, polite=finished)
    if (
        failure is None and run is not None and run.sink_failure
    ):  # failed while the stderr reader was draining
        failure = Failure(FailureKind.CALLBACK_ERROR, run.stage, run.sink_failure)
    if failure is not None:  # one place, so no failure message or data can skip the scrubber
        message = str(_scrub(failure.message, secrets))[:_RAW_LIMIT]
        failure = replace(failure, message=message, data=_scrub(failure.data, secrets))
    assert run is not None
    return run.snapshot(failure)
