"""WorkerExecutor adapters: Prime headless harness, fault injection, scripting.

``PrimeHeadlessExecutor`` runs one prompt on one exact OmniRoute route via the
``prime-agent`` headless CLI and converts every outcome — success, provider
error, timeout, malformed output — into a :class:`WorkerTerminal`. It never
raises for child failures.

``FaultInjectingExecutor`` wraps any executor and pops queued synthetic
failures per route for chaos proofs. ``ScriptedExecutor`` delegates to a
callable for deterministic tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import posixpath
import re
import secrets
import signal
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from verdict.http_safety import omniroute_evidence_headers
from verdict.orchestration.contracts import (
    EFFORT_OMITTED,
    AttemptUsage,
    WorkerExecutor,
    WorkerTerminal,
    _accepts_keyword,
    executor_gateway_origin,
    gateway_origin_matches,
    normalize_gateway_origin,
    release_executor_origin_pin,
    run_executor,
)
from verdict.orchestration.controller_operations import OwnershipError, owned_worker_command
from verdict.orchestration.prime_settings import (
    PRIME_AGENT_DIR_ENV,
    PROJECT_SETTINGS_RELPATH,
    default_prime_agent_dir,
    effective_prime_settings,
    prepare_launch_agent_dir,
    prime_retry_policy_problems,
)
from verdict.orchestration.research_metrics import extract_prime_research_fetches
from verdict.served_identity import check_served, served_identity_from_headers

__all__ = [
    "DirectGatewayExecutor",
    "FaultInjectingExecutor",
    "FaultInjectionState",
    "MixedExecutor",
    "PrimeHeadlessExecutor",
    "ScriptedExecutor",
]

_STATUS_RE = re.compile(r"\b([45]\d{2})\b")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_STDERR_TAIL_CHARS = 400
_TERM_GRACE_SECONDS = 5.0
#: BOD-312: a worker with no stdout/stderr for this long is killed as ``stalled``.
IDLE_OUTPUT_ENV = "VERDICT_WORKER_IDLE_SECONDS"
DEFAULT_IDLE_OUTPUT_SECONDS = 300.0


def idle_output_seconds_from_env(env: Mapping[str, str] | None = None) -> float:
    """The idle-output bound from ``VERDICT_WORKER_IDLE_SECONDS``, else the default.

    Only a positive finite number is accepted; anything else keeps the default,
    so a typo can never switch the stall kill off.
    """
    raw = (os.environ if env is None else env).get(IDLE_OUTPUT_ENV, "").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_IDLE_OUTPUT_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_IDLE_OUTPUT_SECONDS


def _sanitize(text: str, limit: int = _STDERR_TAIL_CHARS) -> str:
    clean = _CONTROL_RE.sub("", text).strip()
    return clean[-limit:]


def _parse_status_code(message: str) -> int | None:
    match = _STATUS_RE.search(message)
    return int(match.group(1)) if match else None


def _iter_json_values(stdout: str) -> tuple[list[Any], bool]:
    """Parse stdout as one JSON document or JSON-lines.

    Returns ``(values, parsed_any)``.
    """
    text = stdout.strip()
    if not text:
        return [], False
    try:
        return [json.loads(text)], True
    except ValueError:
        pass
    values: list[Any] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            values.append(json.loads(line))
        except ValueError:
            continue
    return values, bool(values)


_STREAMING_TYPES = frozenset({"message_start", "message_update"})


def _message_turn_key(message: Mapping[str, Any]) -> str | None:
    """Identify a completed turn, never by a provider response id alone."""
    timestamp = message.get("timestamp")
    role = message.get("role")
    if timestamp is not None and role is not None:
        return json.dumps([timestamp, role], sort_keys=True)
    if message.get("responseId") is not None:
        # Older output lacks timestamps. Only identical final copies can match;
        # a reused responseId with different content/stopReason is a new turn.
        return json.dumps(
            {key: value for key, value in message.items() if key != "usage"}, sort_keys=True
        )
    return None


def _merge_message_usage(final: dict[str, Any], earlier: Mapping[str, Any]) -> dict[str, Any]:
    """Latest final fields win, but missing usage can come from an earlier copy."""
    result = dict(final)
    if result.get("usage") is None and earlier.get("usage") is not None:
        result["usage"] = earlier["usage"]
    return result


def _collect_messages(values: list[Any]) -> list[dict[str, Any]]:
    """Collect final turns in transcript order, without trusting responseId uniqueness.

    The last ``agent_end.messages`` list is the authoritative ordered transcript.
    Its entries are never deduplicated. Earlier final events only supply missing
    usage for matching turns. Streaming starts/updates never supply final fields.

    Without that transcript, timestamp/role identify final copies. For older
    output without timestamps, only a matching ``turn_end`` (or transcript copy)
    can merge with a prior final event; separate ``message_end`` events remain
    separate turns even with identical response ids and text.
    """
    completed: list[dict[str, Any]] = []
    by_turn: dict[str, list[int]] = {}
    transcript: list[dict[str, Any]] | None = None

    def add(message: dict[str, Any], *, copy_event: bool) -> None:
        key = _message_turn_key(message)
        indices = by_turn.get(key, []) if key is not None else []
        if indices and (copy_event or message.get("timestamp") is not None):
            index = indices[-1]
            completed[index] = _merge_message_usage(message, completed[index])
            return
        if key is not None:
            by_turn.setdefault(key, []).append(len(completed))
        completed.append(dict(message))

    for value in values:
        if isinstance(value, dict):
            event_type = value.get("type")
            if event_type in _STREAMING_TYPES:
                continue
            inner = value.get("messages")
            if isinstance(inner, list):
                messages = [m for m in inner if isinstance(m, dict) and "role" in m]
                if event_type == "agent_end":
                    transcript = messages
                else:
                    for message in messages:
                        add(message, copy_event=True)
            else:
                wrapped_message = value.get("message")
                if isinstance(wrapped_message, dict) and "role" in wrapped_message:
                    add(wrapped_message, copy_event=event_type == "turn_end")
                elif "role" in value and event_type is None:
                    add(value, copy_event=False)
        elif isinstance(value, list):
            for message in value:
                if isinstance(message, dict) and "role" in message:
                    add(message, copy_event=False)

    if transcript is None:
        return completed

    # Match occurrences in order, not by responseId. Even repeated identical
    # entries in the authoritative transcript remain separate turns.
    occurrences: dict[str, int] = {}
    result: list[dict[str, Any]] = []
    for message in transcript:
        key = _message_turn_key(message)
        index = occurrences.get(key, 0) if key is not None else 0
        donors = by_turn.get(key, []) if key is not None else []
        if index < len(donors):
            result.append(_merge_message_usage(message, completed[donors[index]]))
        else:
            result.append(dict(message))
        if key is not None:
            occurrences[key] = index + 1
    return result


def _text_of(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


def _as_int(value: Any) -> int | None:
    """Best-effort int for a reported token count; never raises."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _as_float(value: Any) -> float | None:
    """Best-effort float for a reported cost; never raises, rejects NaN/inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


class PrimeHeadlessExecutor:
    """Run one prompt on one exact route through the Prime headless CLI."""

    def __init__(
        self,
        prime_bin: str = "prime-agent",
        provider: str = "omniroute",
        extra_args: tuple[str, ...] = ("-nc", "-ns"),
        thinking: str | None = None,
        env: Mapping[str, str] | None = None,
        idle_output_seconds: float | None = None,
    ) -> None:
        self.prime_bin = prime_bin
        self.provider = provider
        self.extra_args = tuple(extra_args)
        self.thinking = thinking
        self.env = dict(env) if env is not None else None
        self.idle_output_seconds = (
            idle_output_seconds
            if idle_output_seconds is not None
            else idle_output_seconds_from_env(self._child_env())
        )
        # Launch dirs pinned by an origin check, keyed by what ``run`` receives.
        self._pinned: dict[tuple[str, str], tuple[tempfile.TemporaryDirectory[str], str]] = {}
        # Every origin this executor reported to a dispatch check.
        self._checked_origins: set[str] = set()

    def _child_env(self) -> dict[str, str]:
        return {**os.environ, **self.env} if self.env is not None else dict(os.environ)

    def _prepare_launch(self) -> tempfile.TemporaryDirectory[str]:
        # PRIME_AGENT_CODING_AGENT_DIR replaces the WHOLE agent dir, so the
        # launch dir mirrors auth.json, models.json, skills and the rest.
        # Without that, a real launch would lose its credentials and registry.
        launch = tempfile.TemporaryDirectory(prefix="verdict-prime-")
        prepare_launch_agent_dir(
            Path(launch.name), source=default_prime_agent_dir(self._child_env())
        )
        return launch

    def _launch_origin(self, launch_dir: Path) -> str | None:
        """This provider's ``baseUrl`` in ``launch_dir``'s private ``models.json`` copy.

        None when the copy, the provider or its URL is missing, or the URL is not
        a gateway origin (so a ``baseUrl`` cannot claim ``LOCAL_EXECUTOR_ORIGIN``).
        """
        try:
            data = json.loads((launch_dir / "models.json").read_text())
            url = data["providers"][self.provider]["baseUrl"]
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if not isinstance(url, str) or normalize_gateway_origin(url) is None:
            return None
        return url

    def preflight_mechanism(self) -> Any:
        return _PrimePreflight(self)

    def gateway_origin_for(self, node_id: str, *, route_id: str, cwd: Path) -> str | None:
        """Pin the launch dir for the send on ``route_id`` in ``cwd``; report its origin.

        The origin is read from that dir's private ``models.json`` copy, the
        exact file the launch's Prime reads, and ``run`` launches with that dir.
        """
        launch = self._prepare_launch()
        origin = self._launch_origin(Path(launch.name))
        if origin is None:
            launch.cleanup()
            return None
        self.release_origin_pin(node_id, route_id=route_id, cwd=cwd)
        self._pinned[(route_id, str(cwd))] = (launch, origin)
        self._checked_origins.add(origin)
        return origin

    def release_origin_pin(self, node_id: str, *, route_id: str, cwd: Path) -> None:
        """Remove the launch dir pinned for a send that will not run."""
        pinned = self._pinned.pop((route_id, str(cwd)), None)
        if pinned is not None:
            pinned[0].cleanup()

    def _origin_problem(self, launch_dir: Path, expected: set[str]) -> str | None:
        """Why the launch from ``launch_dir`` must not exec, or None when it may.

        Every launch re-reads the copy it is about to exec. After an origin check,
        that copy must still name a checked origin; without any check (planner,
        no dispatch authority) there is nothing to hold it to.
        """
        if not expected:
            return None
        origin = self._launch_origin(launch_dir)
        if origin is not None and any(gateway_origin_matches(origin, e) for e in expected):
            return None
        return (
            "harness_configuration: executor origin changed since the dispatch check "
            f"(launch has {origin or 'no gateway origin'})"
        )

    def _command(
        self, prompt: str, route_id: str, cwd: Path, *, effort: Any = EFFORT_OMITTED
    ) -> list[str]:
        cmd = [
            self.prime_bin,
            "-p",
            "--no-session",
            "--mode",
            "json",
            "--provider",
            self.provider,
            "--model",
            route_id,
            "--cwd",
            str(cwd),
            *self.extra_args,
        ]
        if self.thinking is not None and effort is EFFORT_OMITTED:
            cmd.extend(["--thinking", self.thinking])
        elif effort is not None and effort is not EFFORT_OMITTED:
            cmd.extend(["--thinking", effort])
        cmd.append("--")  # prompt is data, never a flag
        cmd.append(prompt)
        return cmd

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        effort: Any = EFFORT_OMITTED,
    ) -> WorkerTerminal:
        """Run one prompt as an agent worker. Prime headless has no answer-only mode."""
        terminal = await self._run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds, effort=effort
        )
        if not terminal.harness:
            terminal = replace(terminal, harness="prime-headless")
        return terminal

    async def _run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        effort: Any = EFFORT_OMITTED,
    ) -> WorkerTerminal:
        started = time.monotonic()
        if _accepts_keyword(self._command, "effort"):
            argv = self._command(prompt, route_id, cwd, effort=effort)
        else:
            argv = self._command(prompt, route_id, cwd)
        child_env = self._child_env()
        # Prime's retry policy is semantic: each Verdict launch must make at
        # most one model request before Verdict classifies its terminal. Only
        # Verdict-owned launches are one-shot, so the policy travels in a
        # per-launch agent dir, not in the tracked project file that every
        # session in this checkout would otherwise inherit.
        # A checked send launches with the dir its origin was read from.
        pinned = self._pinned.pop((route_id, str(cwd)), None)
        if pinned is not None:
            launch_config, checked = pinned
            expected = {checked}
        else:
            launch_config, expected = self._prepare_launch(), set(self._checked_origins)
        config_dir = Path(launch_config.name)
        origin_problem = self._origin_problem(config_dir, expected)
        if origin_problem is not None:
            launch_config.cleanup()
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=origin_problem,
                duration_seconds=time.monotonic() - started,
            )
        child_env[PRIME_AGENT_DIR_ENV] = str(config_dir)
        # Project settings win over this per-launch config dir in Prime, and
        # Prime 0.9.6 has no per-launch escape, so assert the EFFECTIVE merge.
        policy_problems = prime_retry_policy_problems(
            effective_prime_settings(cwd=cwd, config_dir=config_dir)
        )
        if policy_problems:
            launch_config.cleanup()
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=(
                    "harness_configuration: prime retry policy not one-shot: "
                    + "; ".join(policy_problems)
                    + f" (fix {cwd / PROJECT_SETTINGS_RELPATH})"
                ),
                duration_seconds=time.monotonic() - started,
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                *owned_worker_command(argv, child_env),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd),
                env=child_env,
                start_new_session=True,
            )
        except OwnershipError as exc:
            launch_config.cleanup()
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=f"ownership_refused: {_sanitize(str(exc))}",
                status_code=125,
                duration_seconds=time.monotonic() - started,
            )
        except OSError as exc:
            launch_config.cleanup()
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=f"spawn failed: {_sanitize(str(exc))}",
                duration_seconds=time.monotonic() - started,
            )
        try:
            stdout_b, stderr_b, cut = await self._collect(proc, timeout_seconds)
            if cut:
                await self._kill_group(proc)
                launch_config.cleanup()
                stalled = cut == "stalled"
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model="",
                    stop_reason="stalled" if stalled else "",
                    error=(
                        f"stalled: no worker output for {self.idle_output_seconds:g}s"
                        if stalled
                        else "timeout"
                    ),
                    duration_seconds=time.monotonic() - started,
                )
        except asyncio.CancelledError:
            # BOD-276: cancel_node/cancel_run cancels this task; kill the
            # subprocess (and its process group) before propagating so a
            # cancelled run leaves no paid model calls running.
            with contextlib.suppress(BaseException):
                await self._kill_group(proc)
            with contextlib.suppress(Exception):
                launch_config.cleanup()
            raise
        duration = time.monotonic() - started
        launch_config.cleanup()
        return self._interpret(
            stdout=stdout_b.decode("utf-8", "replace"),
            stderr=stderr_b.decode("utf-8", "replace"),
            returncode=proc.returncode if proc.returncode is not None else -1,
            route_id=route_id,
            duration=duration,
        )

    async def _collect(
        self, proc: asyncio.subprocess.Process, timeout_seconds: float
    ) -> tuple[bytes, bytes, str]:
        """Read both pipes to EOF and wait for exit, bounded twice.

        Returns ``(stdout, stderr, cut)``; ``cut`` is ``""`` on a normal exit,
        ``"timeout"`` when the whole attempt ran past ``timeout_seconds`` and
        ``"stalled"`` when no stdout/stderr byte arrived for
        ``idle_output_seconds``. The caller kills the process group on a cut.
        """
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        last_output = time.monotonic()

        async def pump(name: str, stream: asyncio.StreamReader | None) -> None:
            nonlocal last_output
            if stream is None:
                return
            while chunk := await stream.read(65536):
                buffers[name] += chunk
                last_output = time.monotonic()

        tasks = {
            asyncio.ensure_future(pump("stdout", proc.stdout)),
            asyncio.ensure_future(pump("stderr", proc.stderr)),
            asyncio.ensure_future(proc.wait()),
        }
        started = time.monotonic()
        cut = ""
        try:
            while True:
                now = time.monotonic()
                hard_left = timeout_seconds - (now - started)
                idle_left = self.idle_output_seconds - (now - last_output)
                if hard_left <= 0:
                    cut = "timeout"
                    break
                if idle_left <= 0:
                    cut = "stalled"
                    break
                _, pending = await asyncio.wait(tasks, timeout=min(hard_left, idle_left))
                if not pending:
                    break
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return bytes(buffers["stdout"]), bytes(buffers["stderr"]), cut

    async def _kill_group(self, proc: asyncio.subprocess.Process) -> None:
        """SIGTERM the whole process group; escalate to SIGKILL after a grace period."""
        pgid: int | None
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, OSError):
            pgid = None
        self._signal_group(proc, pgid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_TERM_GRACE_SECONDS)
        except asyncio.TimeoutError:
            self._signal_group(proc, pgid, signal.SIGKILL)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=_TERM_GRACE_SECONDS)

    @staticmethod
    def _signal_group(
        proc: asyncio.subprocess.Process, pgid: int | None, sig: signal.Signals
    ) -> None:
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass

    @staticmethod
    def _extract_usage_single(raw: dict[str, Any]) -> tuple[int | None, int | None, float | None]:
        """Parse one usage dict into (input_tokens, output_tokens, cost_usd)."""
        # Accept both input/output (Prime stdout) and prompt_tokens/completion_tokens (OpenAI)
        inp = raw.get("input") if raw.get("input") is not None else raw.get("prompt_tokens")
        out = raw.get("output") if raw.get("output") is not None else raw.get("completion_tokens")
        input_tokens = _as_int(inp)
        output_tokens = _as_int(out)
        # cost_usd only if explicitly present — never fabricated.
        # Prime reports ``cost`` as a breakdown dict
        # ({"input", "output", "cacheRead", "cacheWrite", "total"}); use its total.
        cost_raw = raw.get("cost_usd") if raw.get("cost_usd") is not None else raw.get("cost")
        if isinstance(cost_raw, dict):
            cost_raw = cost_raw.get("total")
        cost_usd = _as_float(cost_raw)
        return input_tokens, output_tokens, cost_usd

    @staticmethod
    def _extract_usage(
        messages_or_single: list[dict[str, Any]] | dict[str, Any] | None,
    ) -> AttemptUsage | None:
        """Sum token usage over all distinct assistant messages of the attempt.

        Accepts either a list of collected messages (the normal path from
        ``_interpret`` after ``_collect_messages``) **or** a single message
        dict / ``None`` for backward compatibility.

        Each assistant turn re-sends the full conversation history, so
        ``input_tokens`` per turn is independently billed. Summing gives the
        total tokens *sent/billed* across the attempt — the right economic
        measure even though earlier turns' context overlaps.

        ``cost_usd`` is summed only when every contributing message reports a
        cost; otherwise it is ``None`` (never fabricated from partial data).
        """
        # Backward compat: single dict or None → wrap in a list.
        if messages_or_single is None:
            return None
        if isinstance(messages_or_single, dict):
            messages: list[dict[str, Any]] = [messages_or_single]
        else:
            messages = messages_or_single

        assistants = [m for m in messages if m.get("role") == "assistant"]
        # Backward compat: if the list has a single dict without "role"
        # (legacy callers pass a bare assistant dict), treat it as one message.
        if not assistants and len(messages) == 1:
            assistants = messages

        if not assistants:
            return None
        total_in: int | None = None
        total_out: int | None = None
        total_cost: float | None = None
        all_have_cost = True
        turns = 0
        for msg in assistants:
            raw = msg.get("usage")
            if not isinstance(raw, dict):
                continue
            inp, out, cost = PrimeHeadlessExecutor._extract_usage_single(raw)
            if inp is None and out is None:
                continue
            turns += 1
            if inp is not None:
                total_in = (total_in or 0) + inp
            if out is not None:
                total_out = (total_out or 0) + out
            if cost is not None:
                total_cost = (total_cost or 0.0) + cost
            else:
                all_have_cost = False
        if total_in is None and total_out is None:
            return None
        return AttemptUsage(
            input_tokens=total_in,
            output_tokens=total_out,
            cost_usd=total_cost if all_have_cost else None,
            tokens_source="prime_stdout",
            turns=turns if turns > 0 else None,
        )

    def _interpret(
        self, *, stdout: str, stderr: str, returncode: int, route_id: str, duration: float
    ) -> WorkerTerminal:
        values, parsed_any = _iter_json_values(stdout)
        messages = _collect_messages(values)
        research_fetches = extract_prime_research_fetches(messages) if messages else None
        assistant: dict[str, Any] | None = None
        for message in messages:
            if message.get("role") == "assistant":
                assistant = message
        usage = self._extract_usage(messages)
        if assistant is None:
            if returncode != 0:
                tail = _sanitize(stderr) or f"exit {returncode} with no assistant message"
                if returncode == 125 and "owned worker launch refused" in tail.lower():
                    tail = "ownership_refused: " + tail
                elif tail.lower().startswith("error: unknown option:"):
                    tail = "harness_configuration: " + tail
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model="",
                    error=tail,
                    status_code=returncode if returncode == 125 else None,
                    duration_seconds=duration,
                    usage=usage,
                    research_fetches=research_fetches,
                )
            if not parsed_any:
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model="",
                    error=f"malformed: {_sanitize(stdout, 200) or 'empty stdout'}",
                    duration_seconds=duration,
                    usage=usage,
                    research_fetches=research_fetches,
                )
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error="no_final_answer",
                duration_seconds=duration,
                usage=usage,
                research_fetches=research_fetches,
            )

        reported_model = str(assistant.get("model", ""))
        reported_provider = str(assistant.get("provider", ""))
        stop_reason = str(assistant.get("stopReason", ""))
        text = _text_of(assistant)

        if reported_provider != self.provider or reported_model != route_id:
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                stop_reason=stop_reason,
                error="model_mismatch",
                duration_seconds=duration,
                usage=usage,
                research_fetches=research_fetches,
            )
        error_message = assistant.get("errorMessage")
        if error_message:
            error_text = _sanitize(str(error_message))
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                stop_reason=stop_reason,
                error=error_text,
                status_code=_parse_status_code(error_text),
                duration_seconds=duration,
                usage=usage,
                research_fetches=research_fetches,
            )
        if stop_reason not in {"stop", "end_turn"}:
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                stop_reason=stop_reason,
                error="no_final_answer",
                duration_seconds=duration,
                usage=usage,
                research_fetches=research_fetches,
            )
        if not text.strip():
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                stop_reason=stop_reason,
                error="empty_output",
                duration_seconds=duration,
                usage=usage,
                research_fetches=research_fetches,
            )
        return WorkerTerminal(
            executor_kind="live",
            ok=True,
            output=text,
            model=reported_model,
            stop_reason=stop_reason,
            duration_seconds=duration,
            usage=usage,
            research_fetches=research_fetches,
        )


def _fault_terminal(kind: str, route_id: str, session_ref: str) -> WorkerTerminal:
    codes = {
        "quota": 429,
        "route_quota": 429,
        "rate_limit": 429,
        "auth": 401,
        "payment": 402,
        "forbidden": 403,
        "server": 503,
    }
    errors = {
        "quota": "You have exceeded your usage limit; resets in 2h",
        # Model-scoped usage cap (e.g. a per-model weekly limit): the provider's
        # other models stay usable, so only the route cools down.
        "route_quota": "model usage limit reached for this model; resets in 2h",
        "rate_limit": "rate limited",
        "auth": "authentication failed",
        "payment": "payment required",
        "forbidden": "forbidden",
        "server": "upstream server error",
        "timeout": "timeout",
        "hang": "timeout",
        "transport": "transport: connection reset",
        "no_final": "no_final_answer",
        "malformed": "malformed: not json",
        "mismatch": "model_mismatch",
    }
    if kind == "empty":
        return WorkerTerminal(
            executor_kind="fault-injected",
            ok=True,
            output="",
            model=route_id,
            session_ref=session_ref,
        )
    if kind not in errors:
        raise ValueError(f"unknown fault kind {kind!r}")
    return WorkerTerminal(
        executor_kind="fault-injected",
        ok=False,
        model=route_id,
        session_ref=session_ref,
        error=errors[kind],
        status_code=codes.get(kind),
        retry_after_seconds=30 if kind == "rate_limit" else None,
    )


_WORKER_ATTEMPT_DIR_RE = re.compile(r"^.+-a\d+$")


class FaultInjectionState:
    """Shared synthetic fault queues and counters for one orchestration run."""

    def __init__(self, faults: Mapping[str, list[str]]) -> None:
        self.faults: dict[str, list[str]] = {k: list(v) for k, v in faults.items()}
        self.dispatches = 0  # executor calls seen (planning included), for "#N" keys
        self.worker_dispatches = 0  # attempt worktrees ``<node>-a<N>`` only, for "worker#N"


class FaultInjectingExecutor:
    """Pop queued synthetic faults per route before delegating to ``inner``."""

    def __init__(
        self,
        inner: WorkerExecutor,
        faults: Mapping[str, list[str]],
        *,
        state: FaultInjectionState | None = None,
    ) -> None:
        self.inner = inner
        self._state = state or FaultInjectionState(faults)

    def gateway_origin_for(self, node_id: str, *, route_id: str, cwd: Path) -> str | None:
        return executor_gateway_origin(self.inner, node_id, route_id=route_id, cwd=cwd)

    def release_origin_pin(self, node_id: str, *, route_id: str, cwd: Path) -> None:
        release_executor_origin_pin(self.inner, node_id, route_id=route_id, cwd=cwd)

    def preflight_mechanism(self) -> Any:
        inner = getattr(self.inner, "preflight_mechanism", None)
        return inner() if callable(inner) else None

    @staticmethod
    def _is_worker_attempt(cwd: Path) -> bool:
        """True when ``cwd`` is a node attempt worktree named ``<node>-a<N>``."""
        return _WORKER_ATTEMPT_DIR_RE.fullmatch(cwd.name) is not None

    def _keys(self, route_id: str, cwd: Path) -> list[str]:
        """Match order: #N, worker#N (workers only), route, provider, @node, *.

        The node id is taken from the attempt worktree name ``<node>-a<N>`` so a
        chaos run can target "the first attempt of node X, whatever route the
        eligibility ladder picked" without predicting ranking.

        ``#N`` counts every executor call, including planner and plan-repair.
        ``worker#N`` counts only worker dispatches (attempt worktree ``<node>-a<N>``).
        """
        provider = route_id.split("/", 1)[0] + "/*"
        node = cwd.name.rsplit("-a", 1)[0] if "-a" in cwd.name else cwd.name
        keys = [f"#{self._state.dispatches}"]
        if self._is_worker_attempt(cwd):
            keys.append(f"worker#{self._state.worker_dispatches}")
        keys.extend([route_id, provider, "@" + node, "*"])
        return keys

    def _pop_fault(self, route_id: str, cwd: Path | None = None) -> str | None:
        for key in self._keys(route_id, cwd or Path(".")):
            queue = self._state.faults.get(key)
            if queue:
                return queue.pop(0)
        return None

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        tools: bool = True,
        effort: Any = EFFORT_OMITTED,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> WorkerTerminal:
        self._state.dispatches += 1
        if self._is_worker_attempt(cwd):
            self._state.worker_dispatches += 1
        kind = self._pop_fault(route_id, cwd)
        if kind is None:
            return await run_executor(
                self.inner,
                prompt,
                route_id=route_id,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                tools=tools,
                effort=effort,
                run_id=run_id,
                node_id=node_id,
            )
        if kind == "hang":
            await asyncio.sleep(timeout_seconds)
        return _fault_terminal(kind, route_id, f"fault-injected:{kind}")


ScriptFn = Callable[[str, str, Path], "WorkerTerminal | Awaitable[WorkerTerminal]"]


class ScriptedExecutor:
    """Deterministic executor backed by a plain (sync or async) callable."""

    answer_only_supported = True
    preflight_test_double = True

    def __init__(self, script: ScriptFn, *, gateway_origin: str | None = None) -> None:
        self.script = script
        # The script is arbitrary code: it declares LOCAL_EXECUTOR_ORIGIN only
        # when it sends nowhere, else the gateway it sends to.
        self.gateway_origin = gateway_origin

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        result = self.script(prompt, route_id, cwd)
        terminal = result if isinstance(result, WorkerTerminal) else await result
        return replace(terminal, executor_kind="scripted")


# ---------------------------------------------------------------- direct gateway


def _focused_view(text: str, prompt: str, budget: int) -> str:
    """Line-numbered excerpts of ``text`` around identifiers the prompt names.

    A large owned file cannot be shown whole, so the worker sees the regions it
    is most likely to edit (and edits them with exact SEARCH/REPLACE hunks).
    Names that are rare in the file (``_execute``, ``attempt_timeout_seconds``)
    are specific evidence; common ones (``self``, ``policy``) are not, so regions
    are taken rarest-name first until the budget is used.
    """
    lines = text.splitlines()
    names = {n for n in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", prompt) if not n.isupper()}
    counts = {n: sum(n in line for line in lines) for n in names}
    ranked = sorted((c, n) for n, c in counts.items() if c)
    keep: set[int] = set()
    used = 0
    for _, name in ranked:
        for i, line in enumerate(lines):
            if name not in line:
                continue
            window = set(range(max(0, i - 12), min(len(lines), i + 13))) - keep
            cost = sum(len(lines[j].encode()) + 8 for j in window)
            if used + cost > budget:
                break
            keep |= window
            used += cost
    if not keep:
        keep = set(range(len(lines)))
    out: list[str] = []
    written = 0
    previous = -2
    for i in sorted(keep):
        piece = ("...\n" if i != previous + 1 else "") + f"{i + 1}: {lines[i]}\n"
        if written + len(piece.encode()) > budget:
            break
        out.append(piece)
        written += len(piece.encode())
        previous = i
    return "".join(out)


def _rebuilt_headers(resp: httpx.Response) -> list[tuple[str, str]]:
    """Streamed response headers for a rebuilt body; body framing headers no longer apply."""
    framing = {"content-length", "transfer-encoding", "content-encoding", "content-type"}
    return [(key, value) for key, value in resp.headers.multi_items() if key.lower() not in framing]


def _final_result_line(output: str) -> str:
    """The worker's last non-empty line, upper-cased (where RESULT: DONE/BLOCKED goes)."""
    lines = [line.strip() for line in output.strip().splitlines() if line.strip()]
    return lines[-1].upper() if lines else ""


class DirectGatewayExecutor:
    """Run one prompt on one exact OmniRoute route via direct HTTP — no Prime harness.

    Text-only nodes (research/review/plan) return the model's text content.
    Implement-type nodes request fenced complete contents for owned files and
    replace them atomically inside the node worktree. Unified diffs remain a
    legacy fallback, checked by ``git apply --check`` before applying. Both modes
    fail closed with named errors for unsafe operations or unowned paths.

    Failures (4xx/5xx/timeout/empty) are mapped to :class:`WorkerTerminal`
    fields compatible with the recovery classifier so that failover works
    unchanged.
    """

    answer_only_supported = True

    _OWNED_FILES_RE = re.compile(r"^OWNED_FILES:\s*(.+)$", re.MULTILINE)
    _DIFF_FENCE_RE = re.compile(r"```(?:diff|patch)\n(.*?)```", re.DOTALL)
    # Match --- a/path and +++ b/path lines in unified diffs
    _DIFF_PATH_RE = re.compile(r"^[-+]{3}\s+[ab]/(.+)$", re.MULTILINE)

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:20128",
        api_key: str | None = None,
        timeout_connect: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # The gateway this executor sends to; the runtime checks it against the permit.
        self.gateway_origin = self.base_url
        # The one gateway key resolver; OPENAI_API_KEY stays a last resort here.
        from verdict.credentials_store import resolve_api_key

        self.api_key = api_key or resolve_api_key() or os.environ.get("OPENAI_API_KEY", "").strip()
        self.timeout_connect = timeout_connect

    def preflight_mechanism(self) -> Any:
        """Route-bound real tool probe; returns observations, never edits."""
        return _DirectPreflightMechanism(self)

    def _headers(self) -> dict[str, str]:
        """Per-request headers, with the OmniRoute evidence opt-outs (BOD-219).

        Built once per HTTP request, so each request gets its own ``X-Request-Id``.
        """
        headers: dict[str, str] = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        headers.update(omniroute_evidence_headers())
        return headers

    @staticmethod
    def _parse_owned_files(prompt: str) -> list[str]:
        """Extract the OWNED_FILES list from a hydrated node prompt."""
        m = DirectGatewayExecutor._OWNED_FILES_RE.search(prompt)
        if not m:
            return []
        raw = m.group(1).strip()
        if raw == "(none)":
            return []
        return [f.strip() for f in raw.split(",") if f.strip()]

    @staticmethod
    def _extract_files(text: str) -> dict[str, str] | None:
        """Parse FILE headers and fenced complete contents, without stripping content.

        None means legacy output; malformed FILE output must never fall back to diffs.
        Longer fences allow file contents containing Markdown code fences.
        """
        lines = text.splitlines(keepends=True)
        files: dict[str, str] = {}
        index = 0
        while index < len(lines):
            line = lines[index].rstrip("\r\n")
            index += 1
            if not line.startswith("FILE:"):
                continue
            path = line[5:].strip()
            if not path:
                raise ValueError("diff_rejected: malformed FILE block: empty path")
            if index >= len(lines):
                raise ValueError(f"diff_rejected: malformed FILE block for {path}: missing fence")
            opening = re.fullmatch(r"(`{3,}|~{3,})[^`~]*", lines[index].rstrip("\r\n"))
            if opening is None:
                raise ValueError(f"diff_rejected: malformed FILE block for {path}: missing fence")
            fence = opening.group(1)
            index += 1
            content: list[str] = []
            while index < len(lines) and lines[index].rstrip("\r\n") != fence:
                content.append(lines[index])
                index += 1
            if index == len(lines):
                raise ValueError(
                    f"diff_rejected: malformed FILE block for {path}: missing closing fence"
                )
            body = "".join(content)
            if path in files:
                # Several SEARCH/REPLACE blocks for one file are applied in order;
                # a repeated complete-contents block is ambiguous and refused.
                if not (
                    DirectGatewayExecutor._EDIT_RE.search(files[path])
                    and DirectGatewayExecutor._EDIT_RE.search(body)
                ):
                    raise ValueError(f"diff_rejected: duplicate FILE block for {path}")
                body = files[path] + body
            files[path] = body
            index += 1
        return files or None

    @staticmethod
    def _validate_file_paths(
        files: dict[str, str], owned_files: list[str], cwd: Path
    ) -> str | None:
        """Reuse diff ownership checks, then reject symlinks and worktree escapes."""
        root = cwd.resolve()
        for rel in files:
            # Prefix once so _normalize_path does not strip a real a/ or b/ directory.
            if (
                any(ord(char) < 32 or ord(char) == 127 for char in rel)
                or ".." in rel.split("/")
                or DirectGatewayExecutor._normalize_path("a/" + rel) is None
            ):
                return f"diff_rejected: invalid path: {rel!r}"
            error = DirectGatewayExecutor._validate_diff_paths(f"+++ b/{rel}", owned_files)
            if error:
                return f"diff_rejected: {error}"
            target = root / rel
            try:
                if any(p.is_symlink() for p in [target, *target.parents] if p != root):
                    return f"diff_rejected: symlink target not allowed: {rel}"
                if not target.resolve().is_relative_to(root):
                    return f"diff_rejected: path outside worktree: {rel}"
                if target.exists() and not target.is_file():
                    return f"diff_rejected: non-regular file target: {rel}"
            except (OSError, RuntimeError) as exc:
                return f"diff_rejected: cannot validate file path {rel}: {exc}"
        return None

    @staticmethod
    def _extract_diff(text: str) -> str | None:
        """Extract a unified diff from model output (fenced or raw)."""
        # Try fenced ```diff ... ``` first
        m = DirectGatewayExecutor._DIFF_FENCE_RE.search(text)
        if m:
            return m.group(1).strip()
        # Fallback: look for raw unified diff (starts with --- or diff --git)
        lines = text.split("\n")
        diff_lines: list[str] = []
        in_diff = False
        for line in lines:
            if line.startswith("diff --git ") or (line.startswith("--- ") and not in_diff):
                in_diff = True
            if in_diff:
                diff_lines.append(line)
        if diff_lines:
            return "\n".join(diff_lines)
        return None

    @staticmethod
    def _validate_diff_paths(diff_text: str, owned_files: list[str]) -> str | None:
        """Return an error string if the diff touches files outside owned_files."""
        paths = DirectGatewayExecutor._DIFF_PATH_RE.findall(diff_text)
        owned_set = set(owned_files)
        for p in paths:
            # Reject absolute paths
            if p.startswith("/"):
                return f"absolute path in diff: {p}"
            # Reject path traversal
            if ".." in p.split("/"):
                return f"path traversal in diff: {p}"
            # /dev/null is allowed (new file creation or deletion)
            if p == "dev/null":
                continue
            if p not in owned_set:
                return f"path outside owned_files: {p}"
        return None

    @staticmethod
    def _normalize_path(p: str) -> str | None:
        """Normalize a diff path; return None if invalid."""
        # Strip leading a/ or b/ prefix (standard git diff format)
        for prefix in ("a/", "b/"):
            if p.startswith(prefix):
                p = p[len(prefix) :]
                break
        normed = posixpath.normpath(p)
        # Reject empty, absolute, traversal, .git paths
        if not normed or normed == ".":
            return None
        if normed.startswith("/"):
            return None
        parts = normed.split("/")
        if ".." in parts:
            return None
        if parts[0] == ".git" or ".git" in parts:
            return None
        return normed

    async def _validate_diff_security(
        self, diff_text: str, owned_files: list[str], cwd: Path
    ) -> str | None:
        """Use git to discover ALL paths a patch touches; reject unsafe ops.

        Returns an error string if the diff is unsafe, None if safe.
        This is the primary security gate — the regex-based
        ``_validate_diff_paths`` is kept as defence in depth.
        """
        owned_set = {posixpath.normpath(f) for f in owned_files}

        # Write the diff to a temp file for git commands
        diff_path = cwd / ".verdict-validate.patch"
        try:
            diff_path.write_text(diff_text + "\n", encoding="utf-8")
        except OSError as exc:
            return f"cannot write patch for validation: {exc}"

        try:
            # --- Step 1: git apply --summary to detect dangerous operations ---
            proc = await asyncio.create_subprocess_exec(
                "git",
                "apply",
                "--summary",
                str(diff_path),
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            summary = stdout.decode("utf-8", errors="replace")
            # --summary outputs lines like:
            #   rename owned.py => evil.py (100%)
            #   copy owned.py => evil.py (100%)
            #   mode change 100644 => 100755 file.py
            #   create mode 100644 file.py
            #   delete mode 100644 file.py
            #   create mode 120000 link (symlink)
            #   create mode 160000 sub  (submodule)
            for line in summary.splitlines():
                line_lower = line.strip().lower()
                if line_lower.startswith("rename "):
                    return f"diff_rejected: rename operation not allowed: {line.strip()}"
                if line_lower.startswith("copy "):
                    return f"diff_rejected: copy operation not allowed: {line.strip()}"
                if "mode change" in line_lower:
                    return f"diff_rejected: mode change not allowed: {line.strip()}"
                # Symlink: mode 120000
                if "120000" in line:
                    return f"diff_rejected: symlink creation not allowed: {line.strip()}"
                # Submodule: mode 160000
                if "160000" in line:
                    return f"diff_rejected: submodule entry not allowed: {line.strip()}"
                # Deletion
                if line_lower.startswith("delete "):
                    return f"diff_rejected: file deletion not allowed: {line.strip()}"

            # --- Step 1b: reject binary patches ---
            if "GIT binary patch" in diff_text or "Binary files " in diff_text:
                return "diff_rejected: binary content not allowed"

            # --- Step 2: git apply --numstat -z to collect ALL touched paths ---
            proc = await asyncio.create_subprocess_exec(
                "git",
                "apply",
                "--numstat",
                "-z",
                str(diff_path),
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="replace")[-300:]
                return f"diff_rejected: git cannot parse patch: {err_msg}"

            raw = stdout.decode("utf-8", errors="replace")
            # --numstat -z output: records separated by NUL.
            # Each record: "added\tdeleted\tpath" for normal files,
            # or "added\tdeleted\t" + NUL + "from" + NUL + "to" for renames.
            # Split on NUL and process.
            parts = [p for p in raw.split("\0") if p.strip()]
            touched_paths: list[str] = []
            for part in parts:
                if "\t" in part:
                    # "added\tdeleted\tpath" — extract path after last tab
                    fields = part.split("\t")
                    if len(fields) >= 3 and fields[2]:
                        touched_paths.append(fields[2])
                else:
                    # Standalone path (rename/copy source or dest)
                    touched_paths.append(part)

            # Also parse diff --git headers for rename/copy source/dest
            # (belt-and-suspenders: catches cases --numstat might miss)
            for line in diff_text.splitlines():
                if line.startswith("rename from ") or line.startswith("rename to "):
                    p = line.split(" ", 2)[-1].strip()
                    touched_paths.append(p)
                if line.startswith("copy from ") or line.startswith("copy to "):
                    p = line.split(" ", 2)[-1].strip()
                    touched_paths.append(p)

            # Normalize and validate every path
            for raw_path in touched_paths:
                normed = self._normalize_path(raw_path)
                if normed is None:
                    return f"diff_rejected: invalid path: {raw_path!r}"
                if normed not in owned_set:
                    return f"diff_rejected: path outside owned_files: {normed}"

            # If numstat returned NO paths but the diff has content,
            # that's suspicious (could be mode-only or other exotic format)
            if not touched_paths and diff_text.strip() and "diff --git " in diff_text:
                return "diff_rejected: patch touches no files (mode-only or exotic format)"

        except asyncio.TimeoutError:
            return "diff_rejected: git validation timed out"
        except OSError as exc:
            return f"diff_rejected: git validation error: {exc}"
        finally:
            diff_path.unlink(missing_ok=True)

        return None

    _EDIT_RE = re.compile(
        r"^<{7} SEARCH\n(.*?)^={7}\n(.*?)^>{7} REPLACE\n?", re.DOTALL | re.MULTILINE
    )

    @staticmethod
    def _read_owned_regular(cwd: Path, rel: str) -> str:
        """Read an owned file without following any symlink; regular files only.

        Bytes are decoded without newline translation, so CRLF files keep their
        line endings through a SEARCH/REPLACE edit.
        """
        with contextlib.ExitStack() as stack:
            directory = os.open(cwd.resolve(), os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            components = Path(rel).parts
            for component in components[:-1]:
                directory = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                stack.callback(os.close, directory)
            fd = os.open(
                components[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not a regular file")
            chunks: list[bytes] = []
            while chunk := os.read(fd, 1 << 20):
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8")

    @staticmethod
    def _resolve_edits(
        files: dict[str, str], owned_files: list[str], cwd: Path
    ) -> tuple[dict[str, str], str | None]:
        """Turn EDIT blocks into complete new contents; FILE blocks pass through.

        A block whose body is a sequence of SEARCH/REPLACE hunks edits the current
        file: each SEARCH text must occur exactly once (after earlier hunks), so a
        model that cannot see the whole file can still change it without guessing.
        """
        resolved: dict[str, str] = {}
        for rel, body in files.items():
            hunks = DirectGatewayExecutor._EDIT_RE.findall(body)
            if not hunks:
                resolved[rel] = body
                continue
            if DirectGatewayExecutor._EDIT_RE.sub("", body).strip():
                return {}, f"diff_rejected: text outside SEARCH/REPLACE hunks for {rel}"
            error = DirectGatewayExecutor._validate_file_paths({rel: ""}, owned_files, cwd)
            if error:
                return {}, error
            try:
                current = DirectGatewayExecutor._read_owned_regular(cwd, rel)
            except (OSError, UnicodeError, ValueError) as exc:
                return {}, f"diff_rejected: cannot read {rel} for SEARCH/REPLACE: {exc}"
            for number, (search, replacement) in enumerate(hunks, 1):
                count = current.count(search) if search else 0
                if count != 1:
                    found = "not found" if count == 0 else f"found {count} times"
                    return {}, f"diff_rejected: {rel} hunk {number}: SEARCH text {found}"
                current = current.replace(search, replacement, 1)
            resolved[rel] = current
        return resolved, None

    def _apply_files(self, files: dict[str, str], owned_files: list[str], cwd: Path) -> str | None:
        """Validate every target before writing; replace each file atomically.

        Parent directory descriptors and O_NOFOLLOW prevent symlink swaps from
        redirecting writes outside the worktree. Replacements never follow links.
        """
        error = self._validate_file_paths(files, owned_files, cwd)
        if error:
            return error
        try:
            for rel, content in files.items():
                with contextlib.ExitStack() as stack:
                    directory = os.open(cwd.resolve(), os.O_RDONLY | os.O_DIRECTORY)
                    stack.callback(os.close, directory)
                    components = Path(rel).parts
                    for component in components[:-1]:
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(component, dir_fd=directory)
                        directory = os.open(
                            component,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=directory,
                        )
                        stack.callback(os.close, directory)
                    name = components[-1]
                    mode = 0o644
                    try:
                        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            return f"diff_rejected: non-regular file target: {rel}"
                        mode = stat.S_IMODE(info.st_mode)
                    except FileNotFoundError:
                        pass
                    temporary = f".verdict-file-{secrets.token_hex(16)}"
                    fd = os.open(
                        temporary,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        mode,
                        dir_fd=directory,
                    )
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                            stream.write(content)
                            stream.flush()
                            os.fchmod(stream.fileno(), mode)
                            os.fsync(stream.fileno())
                        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
                    finally:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(temporary, dir_fd=directory)
        except (OSError, ValueError) as exc:
            return f"diff_rejected: cannot write FILE contents: {exc}"
        return None

    @staticmethod
    def _augment_prompt_for_diff(
        prompt: str, owned_files: list[str], cwd: Path, budget_bytes: int = 60_000
    ) -> str:
        """Append whole-file instructions and current contents (legacy method name)."""
        parts: list[str] = [prompt]
        parts.append("")
        parts.append("EXECUTION_MODE: one answer, no tools.")
        parts.append("You cannot run commands, read other files or call tools here. Do not try.")
        parts.append("Verdict applies your FILE blocks and then runs VERIFICATION_COMMAND itself;")
        parts.append("this overrides any rule above that asks you to run it. Never report")
        parts.append("BLOCKED only because you cannot run a command.")
        parts.append("")
        parts.append("OUTPUT_FORMAT: one FILE block per changed owned file (no unified diffs)")
        parts.append("Each block is a header FILE: <relative path> followed by one fenced block.")
        parts.append("The fenced block holds EITHER the COMPLETE new file contents,")
        parts.append("OR one or more exact edit hunks, each written as:")
        parts.append("<<<<<<< SEARCH\n<exact current lines>\n=======\n<new lines>\n>>>>>>> REPLACE")
        parts.append("Use hunks for any file shown TRUNCATED or OMITTED below: you cannot")
        parts.append("rewrite it whole. Each SEARCH text must match the current file exactly")
        parts.append("and occur exactly once; include enough surrounding lines to be unique.")
        parts.append("Example: FILE: src/example.py\n```python\nvalue = 1\n```")
        parts.append("Use longer fences if the contents contain triple backticks.")
        parts.append("Empty content is allowed: FILE header, opening fence, then closing fence.")
        parts.append("Only modify files listed in OWNED_FILES. Never include paths outside them.")
        parts.append("Do not delete files, rename files, change modes, or create symlinks.")
        parts.append("")
        parts.append("CURRENT FILE CONTENTS (for reference):")
        remaining = budget_bytes
        for rel in owned_files:
            error = DirectGatewayExecutor._validate_file_paths({rel: ""}, owned_files, cwd)
            if error:
                parts.append(f"--- {rel} (unsafe target: {error}) ---")
                continue
            path = cwd / rel
            if not path.exists():
                parts.append(f"--- {rel} (does not exist yet — new file) ---")
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                parts.append(f"--- {rel} (unreadable: {exc}) ---")
                continue
            if not data:
                parts.append(f"--- {rel} (EXISTS and is EMPTY — output COMPLETE contents) ---")
                continue
            share = max(0, remaining // max(1, len(owned_files) - owned_files.index(rel)))
            if len(data) <= share:
                parts.append(f"--- {rel} ---")
                parts.append(data.decode("utf-8", errors="replace"))
                remaining -= len(data)
                continue
            if share <= 0:
                parts.append(f"--- {rel} (OMITTED: budget exhausted; edit with SEARCH/REPLACE) ---")
                continue
            view = _focused_view(data.decode("utf-8", errors="replace"), prompt, share)
            parts.append(
                f"--- {rel} (TRUNCATED: {len(data)} bytes; excerpts shown with line numbers; "
                "edit with SEARCH/REPLACE, never the whole file) ---"
            )
            parts.append(view)
            remaining -= len(view.encode())
        return "\n".join(parts)

    async def _apply_diff(self, diff_text: str, cwd: Path) -> tuple[bool, str]:
        """Run git apply --check then git apply. Returns (ok, error_detail)."""
        # Write diff to a temp file
        diff_path = cwd / ".verdict-pending.patch"
        try:
            diff_path.write_text(diff_text + "\n", encoding="utf-8")
        except OSError as exc:
            return False, f"cannot write patch file: {exc}"
        try:
            # --check first (dry run)
            proc = await asyncio.create_subprocess_exec(
                "git",
                "apply",
                "--check",
                str(diff_path),
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode != 0:
                tail = stderr.decode("utf-8", errors="replace")[-300:]
                return False, f"git apply --check failed: {tail}"
            # Apply for real
            proc = await asyncio.create_subprocess_exec(
                "git",
                "apply",
                "--whitespace=nowarn",
                str(diff_path),
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode != 0:
                tail = stderr.decode("utf-8", errors="replace")[-300:]
                return False, f"git apply failed: {tail}"
            return True, ""
        except asyncio.TimeoutError:
            return False, "git apply timed out"
        except OSError as exc:
            return False, f"git apply error: {exc}"
        finally:
            diff_path.unlink(missing_ok=True)

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        tools: bool = True,
        effort: Any = EFFORT_OMITTED,
    ) -> WorkerTerminal:
        terminal = await self._run(
            prompt,
            route_id=route_id,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            tools=tools,
            effort=effort,
        )
        if not terminal.harness:
            terminal = replace(terminal, harness="direct-gateway")
        return terminal

    async def _run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        tools: bool = True,
        effort: Any = EFFORT_OMITTED,
    ) -> WorkerTerminal:
        started = time.monotonic()
        owned_files = self._parse_owned_files(prompt) if tools else []
        is_implement = bool(owned_files)

        # For implement nodes, request complete contents of changed owned files.
        effective_prompt = prompt
        if is_implement:
            effective_prompt = self._augment_prompt_for_diff(prompt, owned_files, cwd)

        url = f"{self.base_url}/v1/chat/completions"
        payload = {
            "model": route_id,
            "messages": [{"role": "user", "content": effective_prompt}],
            # Long answers stream: the gateway ends a non-streamed request whose model
            # has not started answering within its start deadline (30 s), and large
            # implement prompts often take longer to produce the whole answer.
            "stream": is_implement,
        }
        if effort is not EFFORT_OMITTED and effort is not None:
            # Passthrough field. OmniRoute does not report applied effort.
            payload["reasoning_effort"] = effort
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                if is_implement:
                    # httpx timeouts are per read; bound the whole streamed answer too.
                    resp = await asyncio.wait_for(
                        self._post_streamed(client, url, payload), timeout_seconds
                    )
                else:
                    resp = await client.post(url, json=payload, headers=self._headers())
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error="timeout",
                duration_seconds=time.monotonic() - started,
            )
        except (httpx.TransportError, OSError) as exc:
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=f"transport: {_sanitize(str(exc), 200)}",
                duration_seconds=time.monotonic() - started,
            )
        duration = time.monotonic() - started

        # Parse the HTTP response into a WorkerTerminal
        terminal = self._interpret(resp, route_id=route_id, duration=duration)

        # For non-implement nodes or failed HTTP, return as-is
        if not is_implement or not terminal.ok:
            return terminal

        # A worker that reports its task blocked (final RESULT line) and sends no
        # FILE blocks is task feedback for the runtime, not a malformed edit.
        if _final_result_line(terminal.output).startswith("RESULT: BLOCKED"):
            if "FILE:" in terminal.output:
                # Never apply edits from a worker that says it could not finish.
                return replace(
                    terminal,
                    ok=False,
                    error="diff_rejected: FILE blocks with RESULT: BLOCKED; nothing applied",
                )
            return terminal

        # Prefer complete FILE blocks; only legacy output may use diff fallback.
        try:
            files = self._extract_files(terminal.output)
        except ValueError as exc:
            return replace(terminal, ok=False, error=str(exc))
        if files is not None:
            files, error = self._resolve_edits(files, owned_files, cwd)
            error = error or self._apply_files(files, owned_files, cwd)
            return replace(terminal, ok=False, error=error) if error else terminal

        # --- Legacy implement node: extract, validate, and apply the diff ---
        diff_text = self._extract_diff(terminal.output)
        if diff_text is None:
            return replace(
                terminal, ok=False, error="diff_rejected: no unified diff found in model output"
            )

        # Primary security gate: git-based path + operation validation
        security_error = await self._validate_diff_security(diff_text, owned_files, cwd)
        if security_error is not None:
            return replace(
                terminal,
                ok=False,
                error=security_error
                if security_error.startswith("diff_rejected:")
                else f"diff_rejected: {security_error}",
            )

        # Defence in depth: regex-based path check
        path_error = self._validate_diff_paths(diff_text, owned_files)
        if path_error is not None:
            return replace(terminal, ok=False, error=f"diff_rejected: {path_error}")

        # Apply the diff
        applied, apply_error = await self._apply_diff(diff_text, cwd)
        if not applied:
            return replace(terminal, ok=False, error=f"diff_apply_failed: {apply_error}")

        return terminal

    @staticmethod
    def _stream_failure(resp: httpx.Response, detail: str) -> httpx.Response:
        """A 502 response for a stream that failed after the gateway answered 200."""
        return httpx.Response(
            502,
            headers=_rebuilt_headers(resp),
            text=f"stream_failed: {detail}",
            request=resp.request,
        )

    async def _post_streamed(
        self, client: httpx.AsyncClient, url: str, payload: dict[str, Any]
    ) -> httpx.Response:
        """POST a streamed chat completion and rebuild one non-streamed response.

        The returned response has the same JSON shape ``_interpret`` reads, so
        every existing check (status, finish_reason, usage, empty output) applies.
        """
        async with client.stream("POST", url, json=payload, headers=self._headers()) as resp:
            if resp.status_code >= 400:
                await resp.aread()
                return resp
            parts: list[str] = []
            finish = ""
            usage: Any = None
            model = ""
            response_id = ""
            done = False
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    done = True
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    return self._stream_failure(resp, "malformed stream event")
                if chunk.get("error"):
                    return self._stream_failure(resp, json.dumps(chunk["error"])[:400])
                model = chunk.get("model") or model
                response_id = chunk.get("id") or response_id
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        parts.append(delta["content"])
                    finish = choice.get("finish_reason") or finish
            if not done:
                # A stream that ends without [DONE] was cut off; never a complete answer.
                return self._stream_failure(resp, "stream ended before [DONE]")
        body = {
            "id": response_id,
            "model": model,
            "choices": [
                {
                    "message": {"role": "assistant", "content": "".join(parts)},
                    "finish_reason": finish,
                }
            ],
            "usage": usage,
        }
        return httpx.Response(200, headers=_rebuilt_headers(resp), json=body, request=resp.request)

    @staticmethod
    def _interpret(resp: httpx.Response, *, route_id: str, duration: float) -> WorkerTerminal:
        """Map an OpenAI-compatible chat/completions response to WorkerTerminal."""
        identity = served_identity_from_headers(resp.headers)
        if resp.status_code >= 400:
            error_text = _sanitize(resp.text, 400)
            retry_after: float | None = None
            raw_retry = resp.headers.get("retry-after")
            if raw_retry:
                with contextlib.suppress(ValueError):
                    retry_after = float(raw_retry)
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=error_text,
                status_code=resp.status_code,
                retry_after_seconds=retry_after,
                duration_seconds=duration,
                served_check=None
                if identity is None
                else check_served(route_id, identity).to_dict(),
            )
        check = check_served(route_id, identity)
        served_check = check.to_dict()
        try:
            body = resp.json()
        except (ValueError, TypeError):
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error=f"malformed: {_sanitize(resp.text, 200)}",
                duration_seconds=duration,
                served_check=served_check,
            )
        choices = body.get("choices") or []
        if not choices:
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model="",
                error="empty_output",
                duration_seconds=duration,
                served_check=served_check,
            )
        choice = choices[0]
        message = choice.get("message", {})
        text = message.get("content", "")
        finish = choice.get("finish_reason", "")
        stop_reason = "end_turn" if finish in {"stop", "end_turn"} else finish

        # Extract usage
        raw_usage = body.get("usage")
        usage: AttemptUsage | None = None
        if isinstance(raw_usage, dict):
            inp = raw_usage.get("prompt_tokens") or raw_usage.get("input_tokens")
            out = raw_usage.get("completion_tokens") or raw_usage.get("output_tokens")
            cost = raw_usage.get("cost")
            if inp is not None or out is not None:
                usage = AttemptUsage(
                    input_tokens=int(inp) if inp is not None else None,
                    output_tokens=int(out) if out is not None else None,
                    cost_usd=float(cost) if cost is not None else None,
                    tokens_source="http_response",
                    turns=1,
                )

        reported_model = str(body.get("model") or "")

        if check.status == "mismatch":
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                output=text,
                model=check.served_route or reported_model,
                stop_reason=stop_reason or "end_turn",
                error="model_mismatch",
                duration_seconds=duration,
                session_ref=f"direct-gateway:{body.get('id', '')}",
                usage=usage,
                served_check=served_check,
            )

        if stop_reason not in {"end_turn", "stop", ""}:
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                stop_reason=stop_reason,
                error="no_final_answer",
                duration_seconds=duration,
                served_check=served_check,
                usage=usage,
            )

        if not text.strip():
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=reported_model,
                error="empty_output",
                duration_seconds=duration,
                served_check=served_check,
                usage=usage,
            )

        return WorkerTerminal(
            executor_kind="live",
            ok=True,
            output=text,
            model=reported_model,
            stop_reason=stop_reason or "end_turn",
            duration_seconds=duration,
            served_check=served_check,
            session_ref=f"direct-gateway:{body.get('id', '')}",
            usage=usage,
        )


# ----------------------------------------------------------------- mixed


class MixedExecutor:
    """Route each node to a named executor from an explicit map.

    The map key is a node id (e.g. ``setup-db``).  Calls that do not match any
    key — planning, plan-repair, or unmapped worker nodes — fall back to
    ``default``.

    Node id is extracted from ``cwd``: the runtime places attempt worktrees at
    ``<run_dir>/worktrees/<node_id>-a<N>``.  ``MixedExecutor`` identifies an
    attempt worktree by requiring both a ``worktrees`` parent *and* a basename
    ending in ``-a<digits>``.  Any other ``cwd`` — the bare repo root for
    planning calls, or a special worktree like ``_integration`` — maps to
    ``default``.

    The delegate's ``harness`` field is preserved exactly as-is.  Every real
    executor (``PrimeHeadlessExecutor``, ``DirectGatewayExecutor``) self-stamps
    ``harness`` before returning.  Scripted stand-ins should set their own
    ``harness`` label to something distinct from live names so test receipts
    never claim a live harness that did not actually run.

    Usage (via ``--executor-map``)::

        verdict orchestrate "goal" \
            --executor-map "node-1=prime-headless,node-2=direct-gateway"
    """

    def __init__(self, node_map: dict[str, WorkerExecutor], default: WorkerExecutor) -> None:
        self._map = dict(node_map)
        self._default = default

    def preflight_mechanism(self) -> Any:
        make = getattr(self._default, "preflight_mechanism", None)
        return make() if callable(make) else None

    @property
    def mapped_node_ids(self) -> frozenset[str]:
        """Node ids explicitly assigned to a non-default executor."""
        return frozenset(self._map)

    @staticmethod
    def _node_id_from_cwd(cwd: Path) -> str | None:
        """Return the node id when *cwd* is an attempt worktree, else None.

        An attempt worktree lives at ``<run_dir>/worktrees/<node_id>-a<N>``.
        We require both the ``worktrees`` parent directory name *and* the
        ``-a<digits>`` suffix so that a repository root named ``node-1-a1``
        is never mistaken for an attempt worktree.
        """
        if cwd.parent.name != "worktrees":
            return None
        name = cwd.name
        if "-a" in name:
            parts = name.rsplit("-a", 1)
            if len(parts) == 2 and parts[1].isdigit():
                return parts[0]
        return None

    def gateway_origin_for(self, node_id: str, *, route_id: str, cwd: Path) -> str | None:
        return executor_gateway_origin(
            self._map.get(node_id, self._default), node_id, route_id=route_id, cwd=cwd
        )

    def release_origin_pin(self, node_id: str, *, route_id: str, cwd: Path) -> None:
        release_executor_origin_pin(
            self._map.get(node_id, self._default), node_id, route_id=route_id, cwd=cwd
        )

    def _pick(self, cwd: Path) -> WorkerExecutor:
        """Return the executor for this call."""
        node_id = self._node_id_from_cwd(cwd)
        if node_id is not None and node_id in self._map:
            return self._map[node_id]
        return self._default

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        tools: bool = True,
        effort: Any = EFFORT_OMITTED,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> WorkerTerminal:
        # Delegate entirely.  executor_kind and harness are set by the delegate
        # (PrimeHeadlessExecutor/DirectGatewayExecutor self-stamp harness;
        # ScriptedExecutor stamps executor_kind='scripted').  MixedExecutor
        # must NOT overwrite either field so fault-injected and scripted
        # provenance remain intact.
        return await run_executor(
            self._pick(cwd),
            prompt,
            route_id=route_id,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            tools=tools,
            effort=effort,
            run_id=run_id,
            node_id=node_id,
        )


class _PrimePreflight:
    """Read-only gateway probe for Prime's structured tool contract."""

    def __init__(self, executor: Any) -> None:
        self.executor = executor

    async def probe(self, contract: Any) -> dict[str, Any]:
        import httpx

        from verdict.credentials_store import resolve_api_key
        from verdict.served_identity import check_served, served_identity_from_headers

        launch = None
        base = ""
        try:
            launch = self.executor._prepare_launch()
            base = self.executor._launch_origin(Path(launch.name)) or ""
        except Exception:
            base = ""
        finally:
            if launch is not None:
                launch.cleanup()
        base = (base or os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128")).rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        key = resolve_api_key() or os.environ.get("OPENAI_API_KEY", "").strip()
        headers = {"content-type": "application/json"}
        if key:
            headers["authorization"] = f"Bearer {key}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    f"{base}/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": contract.route_id,
                        "messages": [
                            {"role": "user", "content": "Call edit with path and content."}
                        ],
                        "tools": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "edit",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {
                                            "path": {"type": "string"},
                                            "content": {"type": "string"},
                                        },
                                        "required": ["path", "content"],
                                    },
                                },
                            }
                        ],
                        "tool_choice": "required",
                        "stream": False,
                    },
                )
        except (httpx.TimeoutException, httpx.TransportError, OSError):
            return {"status": 0}
        status = getattr(response, "status_code", 0)
        if status != 200:
            retry = getattr(response, "headers", {}).get("retry-after")
            return {
                "status": status,
                "retry_after": int(retry) if isinstance(retry, str) and retry.isdigit() else None,
            }
        resp_headers = getattr(response, "headers", {})
        if (
            check_served(contract.route_id, served_identity_from_headers(resp_headers)).status
            != "verified"
        ):
            return {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
        if not str(resp_headers.get("content-type", "")).startswith("application/json"):
            return {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
        body = response.json()
        choice = (body.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        call = (msg.get("tool_calls") or [{}])[0].get("function") or {}
        try:
            args = json.loads(call.get("arguments", "null"))
        except (TypeError, ValueError):
            args = None
        if call.get("name") != "edit" or not isinstance(args, dict):
            return {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
        return {
            "ok": True,
            "route_id": contract.route_id,
            "model_id": body.get("model", ""),
            "content_type": "application/json",
            "tool_name": "edit",
            "arguments": args,
        }


class _DirectPreflightMechanism:
    """A no-tools-write probe over the executor's own route/credentials/transport."""

    def __init__(self, executor: Any) -> None:
        self.executor = executor

    async def probe(self, contract: Any) -> dict[str, Any]:
        import httpx

        base = self.executor.base_url.rstrip("/")
        payload = {
            "model": contract.route_id,
            "messages": [
                {
                    "role": "user",
                    "content": "Reply with a short safe result in this exact text form: FILE: probe.txt followed by a fenced block. Do not edit files.",
                }
            ],
            "stream": False,
        }
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    f"{base}/v1/chat/completions", json=payload, headers=self.executor._headers()
                )
        except (httpx.TimeoutException, httpx.TransportError, OSError):
            return {"status": 0}
        status = getattr(response, "status_code", 0)
        if status != 200:
            retry = getattr(response, "headers", {}).get("retry-after")
            return {
                "status": status,
                "retry_after": int(retry) if isinstance(retry, str) and retry.isdigit() else None,
            }
        from verdict.served_identity import check_served, served_identity_from_headers

        headers = getattr(response, "headers", {})
        if (
            check_served(contract.route_id, served_identity_from_headers(headers)).status
            != "verified"
        ):
            return {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
        content_type = headers.get("content-type", "") if hasattr(headers, "get") else ""
        if not content_type.startswith("application/json"):
            return {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
        body = response.json()
        choices = body.get("choices") or []
        message = choices[0].get("message", {}) if choices else {}
        text = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(text, str) or not text.strip():
            return {
                "ok": False,
                "route_id": contract.route_id,
                "model_id": body.get("model", ""),
                "content_type": "text/plain",
                "text": text,
            }
        try:
            files = DirectGatewayExecutor._extract_files(text)
        except ValueError:
            files = None
        if files is None or "probe.txt" not in files:
            return {
                "ok": False,
                "route_id": contract.route_id,
                "model_id": body.get("model", ""),
                "content_type": "text/plain",
                "text": text,
            }
        return {
            "ok": True,
            "route_id": contract.route_id,
            "model_id": body.get("model", ""),
            "content_type": "application/json"
            if isinstance(text, str) and text.strip()
            else "text/plain",
            "text": text,
        }
