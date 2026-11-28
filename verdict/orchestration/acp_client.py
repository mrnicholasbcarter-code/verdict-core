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
  function); the default refuses. A synchronous rule or sink runs on the event loop and
  must return promptly.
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
import os
import signal
import subprocess  # nosec B404 - for the PIPE constants; the process is started by asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from verdict import __version__
from verdict.orchestration.receipt import REDACTED, scrub_secrets

PROTOCOL_VERSION = 1
_RAW_LIMIT = 2000  # characters of a malformed line or stderr line kept in the recording
_STREAM_LIMIT = 8 * 1024 * 1024  # bytes per line; asyncio's default of 64 KiB is too small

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
    request: Mapping[str, Any]
    allowed: bool
    option_id: str | None  # None: answered "cancelled" (nothing suitable offered, or after cancel)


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


def _scrub(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, REDACTED)
        return scrub_secrets(value)
    if isinstance(value, list):
        return [_scrub(item, secrets) for item in value]
    if isinstance(value, dict):
        return {_scrub(key, secrets): _scrub(item, secrets) for key, item in value.items()}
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


class _TurnError(Exception):
    def __init__(self, failure: Failure) -> None:
        super().__init__(failure.message)
        self.failure = failure


def _fail(kind: FailureKind, stage: str, message: str) -> _TurnError:
    return _TurnError(Failure(kind, stage, message))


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
    ) -> None:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        self.proc, self.stdin, self.stdout, self.stderr = proc, proc.stdin, proc.stdout, proc.stderr
        self.sink, self.rule, self.cancel_event = sink, rule, cancel
        self.secrets, self.cancel_grace, self.exit_grace = tuple(secrets), cancel_grace, exit_grace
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
        self.read_task: asyncio.Future[bytes] | None = None
        self.exit_task: asyncio.Future[int] | None = None
        self.cancel_task: asyncio.Future[Any] | None = None

    def start(self) -> None:
        self.exit_task = asyncio.ensure_future(self.proc.wait())
        self.tasks.append(asyncio.ensure_future(self._drain_stderr()))
        if self.cancel_event is not None:
            self.cancel_task = asyncio.ensure_future(self.cancel_event.wait())
        self.tasks.extend(t for t in (self.exit_task, self.cancel_task) if t is not None)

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
            text = line.decode("utf-8", "replace").rstrip()[:_RAW_LIMIT]
            self._record("agent-stderr", text, strict=False)

    # --- recording and sending ---------------------------------------------------------
    def _record(self, direction: str, message: Any, *, strict: bool = True) -> None:
        self.seq += 1
        record = {
            "seq": self.seq,
            "ts": datetime.now(timezone.utc).isoformat(),
            "direction": direction,
            "message": _scrub(message, self.secrets),
        }
        try:
            self.sink(record)
        except Exception as exc:
            if strict:
                message = f"sink raised {type(exc).__name__}"
                raise _fail(FailureKind.CALLBACK_ERROR, self.stage, message) from exc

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
        self.cancel_sent, self.cancel_reason = True, reason
        self.cancel_deadline = time.monotonic() + self.cancel_grace
        params = {"sessionId": self.session_id}
        self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": params})

    # --- reading -----------------------------------------------------------------------
    async def _next(self, limit: float) -> tuple[str, bytes]:
        """The next event before ``limit`` (a monotonic time): line, eof, toolong, exit,
        cancel or idle. A leader that exited is noticed even if a helper holds the pipes."""
        assert self.exit_task is not None
        if self.read_task is None:
            self.read_task = asyncio.ensure_future(self.stdout.readline())
        waiting: set[asyncio.Future[Any]] = {self.read_task, self.exit_task}
        if self.cancel_task is not None:
            waiting.add(self.cancel_task)
        done, _ = await asyncio.wait(
            waiting, timeout=max(0.0, limit - time.monotonic()), return_when=asyncio.FIRST_COMPLETED
        )
        if self.exit_task in done and self.read_task not in done:
            await asyncio.wait({self.read_task}, timeout=0.2)  # what it wrote before dying
            done = {self.read_task} if self.read_task.done() else {self.exit_task}
        if self.read_task in done:
            task, self.read_task = self.read_task, None
            try:
                line = task.result()
            except ValueError:
                return "toolong", b""
            except OSError:
                return "eof", b""
            return ("line", line) if line else ("eof", b"")
        if self.cancel_task is not None and self.cancel_task in done:
            self.cancel_task = None
            return "cancel", b""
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
            self._record("agent-stdout-malformed", {"raw": line.rstrip()[:_RAW_LIMIT]})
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
            elif kind == "line":
                if raw.strip():
                    result = await self._dispatch(self._parse(raw), request_id, limit)
                    if result is not None:
                        return result
            elif kind == "toolong":
                self._record("agent-stdout-malformed", {"raw": f"line over {_STREAM_LIMIT} bytes"})
                raise _fail(
                    FailureKind.MALFORMED, method, f"agent wrote a line over {_STREAM_LIMIT} bytes"
                )
            elif kind in ("eof", "exit"):
                raise await self._early_exit("closed its output" if kind == "eof" else "exited")

    async def _dispatch(
        self, message: dict[str, Any], request_id: int, limit: float
    ) -> Mapping[str, Any] | None:
        method = message.get("method")
        if isinstance(method, str):  # a request or notification: classify by method, never by id
            if "id" in message:
                await self._on_request(method, message["id"], message.get("params"), limit)
            elif method == "session/update":
                self._on_update(message.get("params"))
            return None  # unknown notifications stay in the recording only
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
        message = str(_scrub(str(body.get("message")), self.secrets))[:_RAW_LIMIT]
        code, data = _count(body.get("code")), _scrub(body.get("data"), self.secrets)
        return Failure(FailureKind.RPC_ERROR, self.stage, message, code, data)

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

    async def _ask_rule(self, request: Mapping[str, Any], limit: float) -> bool:
        try:
            verdict: Any = self.rule(request)
            if inspect.isawaitable(verdict):
                verdict = await asyncio.wait_for(verdict, max(0.0, limit - time.monotonic()))
            return bool(verdict)
        except asyncio.TimeoutError:
            message = "the permission rule had not answered when the time ran out"
            raise _fail(FailureKind.TIMEOUT, self.stage, message) from None
        except Exception as exc:
            message = f"permission rule raised {type(exc).__name__}"
            raise _fail(FailureKind.CALLBACK_ERROR, self.stage, message) from exc

    async def _on_request(self, method: str, request_id: Any, params: Any, limit: float) -> None:
        if method != "session/request_permission":  # fs/* and terminal/* are not advertised
            self._reply(request_id, error={"code": -32601, "message": "Method not found"})
            return
        request = params if isinstance(params, dict) else {}
        options = request.get("options")
        offered = [o for o in options if isinstance(o, dict)] if isinstance(options, list) else []
        # After session/cancel every pending request is answered cancelled, unasked.
        allowed = False if self.cancel_sent else await self._ask_rule(request, limit)
        wanted = ("allow_once",) if allowed else ("reject_once", "reject_always")
        chosen = next(
            (
                _text(o.get("optionId"))
                for kind in wanted
                for o in offered
                if o.get("kind") == kind and _text(o.get("optionId"))
            ),
            None,
        )
        outcome = (
            {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
        )
        self.permissions.append(PermissionRecord(request, allowed and chosen is not None, chosen))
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
        result = await self._request("session/prompt", params, turn_timeout, turn=True)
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
            if polite and self.exit_task is not None:
                # A finished turn: EOF on stdin lets a well-behaved agent leave by itself.
                with contextlib.suppress(OSError, RuntimeError):
                    self.stdin.close()
                await asyncio.wait({self.exit_task}, timeout=self.exit_grace)
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)  # helpers the agent started included
            with contextlib.suppress(OSError, RuntimeError, AttributeError):
                self.stdin.transport.abort()
            for task in (*self.tasks, self.read_task):
                if task is not None and task is not self.exit_task:
                    task.cancel()
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=5)  # bounded: reaps the agent, ends the readers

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
        )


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
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own group: one killpg takes the agent and its helpers
            limit=_STREAM_LIMIT,
        )
    except OSError as exc:
        message = str(_scrub(f"could not start the agent: {exc}", secrets))
        return AcpTurn(failure=Failure(FailureKind.SPAWN, "spawn", message))
    run = _Run(proc, sink, permission_rule, cancel, secrets, cancel_grace, exit_grace)
    failure: Failure | None = None
    finished = False
    try:
        run.start()
        await run.drive(cwd, prompt, config or {}, setup_timeout, turn_timeout)
        finished = True
    except _TurnError as error:
        failure = error.failure
        if run.cancel_reason == "timeout" and failure.kind is FailureKind.RPC_ERROR:
            # Our own cancel caused it: the real origin is the timeout.
            message = (
                f"turn timed out and was cancelled; the agent then answered: {failure.message}"
            )
            failure = replace(failure, kind=FailureKind.TIMEOUT, message=message)
    finally:
        await run.shutdown(polite=finished)
    return run.snapshot(failure)
