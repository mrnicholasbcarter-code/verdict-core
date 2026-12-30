"""ACP worker executor for Verdict orchestration.

Runs one task on one exact OmniRoute route through the Agent Client Protocol
(JSON-RPC over stdio), driven by the asyncio-native ACP client in
``verdict.orchestration.acp_client`` (#1425).

Each attempt:

0. Signs a per-attempt worker assignment for route, run and node
   (:func:`verdict.worker_assignment.mint_assignment`).  Any failure is one
   ``harness_configuration:`` message, treated by recovery as a block, not a retry.
   The assignment is the worker's only credential for serve.
1. Writes a per-attempt config directory and task file, then launches the agent
   binary in ACP mode with its own environment (nothing inherited) and cwd equal
   to the node's worktree.
2. Runs ``run_turn``: initialize, session/new, session/set_config_option (model),
   session/prompt, then shutdown.  Every message in both directions is recorded
   and scrubbed.
3. Maps the result to :class:`~verdict.orchestration.contracts.WorkerTerminal`
   per ADR-054 Decision 6: Verdict's own deadline/idle/refusal rows come first,
   then the agent's stop reason and any JSON-RPC error.
4. Kills the agent's process group on every path; deletes the per-attempt dir.
5. Reads back what serve recorded under the assignment (digest only, never the
   credential) and puts it on the terminal.

Dispatch origin — workers send through Verdict serve (:8000), not OmniRoute
(:20128), and the runtime checks the reported origin against the dispatch check.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeGuard

from verdict.orchestration.acp_client import AcpTurn, FailureKind, run_turn, scrub_text
from verdict.orchestration.contracts import AttemptUsage, WorkerServeOrigin, WorkerTerminal
from verdict.orchestration.executor_opencode import (
    _CONTROL_RE,
    _STDERR_TAIL_CHARS,
    TASK_PROMPT,
    _build_child_env,
    _task_file_problem,
    _UnsignableError,
    _write_attempt_config,
    _write_task_file,
)
from verdict.orchestration.executors import idle_output_seconds_from_env
from verdict.orchestration.serve_evidence import EvidenceMark, SeenDatabases, take_mark
from verdict.worker_assignment import (
    AssignmentError,
    assignment_digest,
    load_assignment_key,
    mint_assignment,
)

__all__ = ["ACPExecutor"]

#: Seconds a signed assignment stays valid past the attempt's own timeout.
ASSIGNMENT_MARGIN_SECONDS = 60

#: How many whole seconds a later issue time an assignment may be pushed to keep
#: its identity unique among this executor's live assignments.
MAX_IDENTITY_BUMP_SECONDS = 30

#: Cap on worker output kept in memory per attempt.
MAX_OUTPUT_BYTES = 16 * 1024 * 1024

#: Marker that replaces a secret in any text taken from the worker subprocess.
REDACTED = "[REDACTED]"

#: The one message ``verdict serve`` answers any refused worker assignment with.
_SERVE_REFUSAL_MESSAGE = "authentication failed"

#: Setup-stage ACP failures (initialize, session/new, set_config_option) are
#: non-retryable harness_configuration per ADR-054 Decision 6.
_SETUP_STAGES = frozenset({"initialize", "session/new", "session/set_config_option"})
# ACP ToolKind enum (agent-client-protocol schema v1). A kind outside it is rejected;
# an absent kind is valid ACP (ToolCall.kind defaults to "other") and takes the path rule.
_ACP_TOOL_KINDS = frozenset(
    {
        "read",
        "edit",
        "delete",
        "move",
        "search",
        "execute",
        "think",
        "fetch",
        "switch_mode",
        "other",
    }
)
# What the agent did, as opposed to Verdict's own deadline, cancel, spawn or rule:
# a refusal the rule recorded outranks these (#1443).
_AGENT_FAILURES = frozenset(
    {FailureKind.EARLY_EXIT, FailureKind.MALFORMED, FailureKind.RPC_ERROR, FailureKind.PROTOCOL}
)

#: The environment variable that carries the worker assignment.  The attempt config names it
#: (``{env:VERDICT_WORKER_API_KEY}``); its value is only ever in the child's environment.
_API_KEY_ENV = "VERDICT_WORKER_API_KEY"


def _write_attempt_files(
    config_dir: Path,
    *,
    task: str,
    route_id: str,
    serve_base_url: str,
    cwd: Path,
    secrets: Sequence[str],
) -> str | None:
    """Write the agent's config and task file into ``config_dir``; the error if that fails.

    The OpenCode executor's own writers, unchanged (ADR-053, kept by ADR-054): ``opencode.json``
    names the ``verdict`` provider at the serve origin, pins ``route_id`` and refers to the key
    by its environment variable name only, and lists the task file, which holds the task text.
    A failure is mapped as ``OpenCodeExecutor._run`` maps it, ``config_write_failed: ...``, and
    the caller then launches nothing.
    """
    try:
        _write_attempt_config(
            config_dir,
            route_id=route_id,
            serve_base_url=serve_base_url,
            api_key_env=_API_KEY_ENV,
            cwd=cwd,
        )
        _write_task_file(config_dir, task)
    except (OSError, UnicodeError) as exc:
        return f"config_write_failed: {_clean(str(exc), secrets)}"
    problem = _task_file_problem(config_dir)
    return None if problem is None else f"config_write_failed: {problem}"


def _clean(text: str, secrets: Iterable[str]) -> str:
    """Text for a diagnostic: control characters out, then the one ACP scrubber
    (``scrub_text``, the same as the recording's), then the last ``_STDERR_TAIL_CHARS``.

    Control characters go first so one cannot hide a secret from the scrubber, and the
    cut goes last so it cannot split one (#1443 review).
    """
    return scrub_text(_CONTROL_RE.sub("", text), secrets).strip()[-_STDERR_TAIL_CHARS:]


_MAX_RAW_INPUT_DEPTH = 8

# The stop reasons ACP defines for session/prompt. Any other value the agent sends
# is replaced with ``unknown``: it is agent text, which can carry a secret or claim
# one of Verdict's own labels (``stalled``, ``timeout``).
ACP_STOP_REASONS = frozenset(
    {"end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"}
)


def _path_field(key: str) -> str | None:
    """``"one"`` or ``"many"`` when a rawInput key names a path, else ``None``.

    ``path``, ``filePath``, ``file_path``, ``notebook_path`` name one path;
    ``paths``, ``filePaths`` name a list of them.
    """
    name = key.replace("_", "").replace("-", "").lower()
    if name.endswith("paths"):
        return "many"
    return "one" if name.endswith("path") else None


def _checkable_path(value: Any) -> TypeGuard[str]:
    """True when ``value`` is a path string the rule can resolve.

    A path must be a non-empty string that the file system encoding can encode
    (``os.fsencode``) and that holds no NUL byte: ``os.path.realpath`` raises
    ``UnicodeEncodeError`` on a lone surrogate and ``ValueError`` on an embedded
    NUL, and the rule must answer a denial, never raise (the client would turn the
    exception into a callback error and abort the turn) (#1443).
    """
    if not isinstance(value, str) or not value:
        return False
    try:
        encoded = os.fsencode(value)
    except UnicodeError:
        return False
    return b"\x00" not in encoded


def _raw_input_paths(value: Any, paths: list[str], depth: int = 0) -> bool:
    """Collect every path field in a rawInput value, down to ``_MAX_RAW_INPUT_DEPTH``.

    The walk is bounded and fails closed: a value nested more than
    ``_MAX_RAW_INPUT_DEPTH`` (8) objects or lists below rawInput is refused, even
    when that branch holds no path. A path field's own value is not a level.

    Returns ``False`` when the value has a shape the permission rule cannot
    check: a single-path field that is not a non-empty string without a NUL byte, a list field
    that is not a list of them, or nesting deeper than ``_MAX_RAW_INPUT_DEPTH``.
    """
    if depth > _MAX_RAW_INPUT_DEPTH:
        return False
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                return False
            field = _path_field(key)
            if field is not None:
                values = item if field == "many" else [item]
                if not isinstance(values, list) or not all(_checkable_path(p) for p in values):
                    return False
                paths.extend(values)
            elif not _raw_input_paths(item, paths, depth + 1):
                return False
        return True
    if isinstance(value, list):
        return all(_raw_input_paths(item, paths, depth + 1) for item in value)
    return True


def _location_paths(locations: Any, paths: list[str]) -> bool:
    """Collect ACP ``locations`` paths; ``False`` on a shape that cannot be checked."""
    if not isinstance(locations, list):
        return False
    for loc in locations:
        path = loc.get("path") if isinstance(loc, Mapping) else loc
        if not _checkable_path(path):
            return False
        paths.append(path)
    return True


def _permission_request_facts(request: Any) -> tuple[str | None, list[str]] | None:
    """The tool kind and every path a permission request names, or ``None``.

    The tool details can sit at the top level of the request, under
    ``toolCall`` (the ACP shape), or both. Both places are read in full:
    ``kind``, every ``locations`` entry, and every path field of ``rawInput``
    down to the fail-closed depth limit. ``None`` means the shape is not recognised (a non-object
    ``toolCall``, a non-string kind, kinds that disagree, a malformed location
    or path field, any of them an explicit null), and the caller must reject
    the request.
    """
    if not isinstance(request, Mapping):
        return None
    # Presence first, then type: an explicit null is a field of the wrong type,
    # never the same as leaving the field out.
    views: list[Mapping[str, Any]] = [request]
    if "toolCall" in request:
        tool_call = request["toolCall"]
        if not isinstance(tool_call, Mapping):
            return None
        views.append(tool_call)
    kinds: set[str] = set()
    paths: list[str] = []
    for view in views:
        if "kind" in view:
            kind = view["kind"]
            if not isinstance(kind, str):
                return None
            kinds.add(kind)
        if "locations" in view and not _location_paths(view["locations"], paths):
            return None
        if "rawInput" in view:
            raw = view["rawInput"]
            if not (isinstance(raw, Mapping) and _raw_input_paths(raw, paths)):
                return None
    if len(kinds) > 1:
        return None
    return (next(iter(kinds)) if kinds else None), paths


def _looks_like_serve_refusal(status: int | None, message: str) -> bool:
    return status in {401, 403} and message.strip().rstrip(".").lower() == _SERVE_REFUSAL_MESSAGE


def _serve_never_admitted(serve_receipts: dict[str, Any]) -> bool:
    return serve_receipts.get("status") == "read" and serve_receipts.get("requests") == 0


def _assignment_lifetime(timeout_seconds: float) -> int:
    return max(int(timeout_seconds) + ASSIGNMENT_MARGIN_SECONDS, 60)


@dataclass
class _Attempt:
    digest: str = ""
    mark: EvidenceMark | None = None
    launched: bool = False
    refusal_candidate: int | None = None


class ACPExecutor:
    """Run one task through the ACP worker executor.

    ``serve_token_provider``, ``key_provider``, ``clock`` and
    ``receipts_db_provider`` default to Verdict's own resolvers and exist so
    tests need no real home, key or database.
    """

    @property
    def gateway_origin(self) -> WorkerServeOrigin:
        return WorkerServeOrigin(self._serve_base_url)

    def __init__(
        self,
        *,
        serve_base_url: str | None = None,
        idle_output_seconds: float | None = None,
        max_output_bytes: int | None = None,
        serve_token_provider: Callable[[], str | None] | None = None,
        key_provider: Callable[[], bytes] | None = None,
        clock: Callable[[], Any] | None = None,
        receipts_db_provider: Callable[[], Path | str | None] | None = None,
        env: dict[str, str] | None = None,
        argv: Sequence[str] | None = None,
    ) -> None:
        from verdict.serve_service import resolve_serve_origin

        self._serve_base_url = resolve_serve_origin(serve_base_url)
        self._serve_token_provider = serve_token_provider
        self._key_provider = key_provider
        self._clock = clock
        self._receipts_db_provider = receipts_db_provider
        self._env = dict(env) if env is not None else None
        self._argv: list[str] = list(argv) if argv is not None else ["opencode", "acp"]
        self.max_output_bytes: int = (
            max_output_bytes if max_output_bytes is not None else MAX_OUTPUT_BYTES
        )
        self.idle_output_seconds: float = (
            idle_output_seconds
            if idle_output_seconds is not None
            else idle_output_seconds_from_env(self._base_env())
        )
        self._issued: dict[str, Any] = {}
        self._issued_lock = threading.Lock()
        self._seen_databases = SeenDatabases()

    def preflight_mechanism(self) -> Any:
        from verdict.orchestration.executor_opencode import _OpenCodePreflight

        return _OpenCodePreflight(self)

    async def preflight_probe(self, contract: Any) -> dict[str, Any]:
        from verdict.orchestration.executor_opencode import probe_through_serve

        return await probe_through_serve(
            contract,
            origin=self._serve_base_url,
            key_provider=self._key_provider,
            clock=self._clock,
        )

    def _base_env(self) -> dict[str, str]:
        return dict(self._env) if self._env is not None else dict(os.environ)

    def _mark_receipts(self) -> EvidenceMark:
        try:
            return take_mark(self._receipts_db())
        except Exception as exc:
            return EvidenceMark(
                None, 0, f"serve's receipt database cannot be located ({type(exc).__name__})"
            )

    def _receipts_db(self) -> Path | str | None:
        if self._receipts_db_provider is not None:
            return self._receipts_db_provider()
        from verdict.serve_service import resolve_serve_receipts_db

        return resolve_serve_receipts_db()

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> WorkerTerminal:
        started = time.monotonic()
        attempt = _Attempt()
        try:
            terminal = await self._run(
                prompt,
                route_id=route_id,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
            )
        except Exception as exc:
            terminal = self._failure(route_id, started, f"worker_error: {type(exc).__name__}")
        terminal = replace(terminal, duration_seconds=time.monotonic() - started)
        if not terminal.harness:
            terminal = replace(terminal, harness="acp")
        if attempt.launched and attempt.digest and attempt.mark is not None:
            record = await self._serve_evidence(attempt.mark, attempt.digest)
            terminal = replace(terminal, worker_assignment=record)
            if attempt.refusal_candidate is not None and _serve_never_admitted(
                record["serve_receipts"]
            ):
                terminal = self._serve_refusal(terminal, attempt.refusal_candidate)
        return terminal

    def _serve_refusal(self, terminal: WorkerTerminal, status: int) -> WorkerTerminal:
        return replace(
            terminal,
            error=(
                f"harness_configuration: verdict serve refused the worker assignment "
                f"(HTTP {status}; serve's receipts, which hold an earlier assignment of this run, "
                f"hold no request under this one); an assignment is "
                f"refused when it is expired, tampered, or signed with a key serve does not hold, "
                f"so check that the orchestrator and serve share the signing key and the clock"
            ),
            status_code=status,
            retry_after_seconds=None,
        )

    async def _serve_evidence(self, mark: EvidenceMark, digest: str) -> dict[str, Any]:
        try:
            serve_receipts = await asyncio.to_thread(
                self._seen_databases.read, origin=self._serve_base_url, mark=mark, digest=digest
            )
        except Exception as exc:
            serve_receipts = {
                "status": "unavailable",
                "reason": f"reading serve's receipts failed ({type(exc).__name__})",
                "requests": None,
                "requests_waived": None,
                "requirement_waivers": None,
            }
        return {"assignment_digest": digest, "serve_receipts": serve_receipts}

    def _failure(self, route_id: str, started: float, error: str) -> WorkerTerminal:
        return WorkerTerminal(
            executor_kind="live",
            ok=False,
            model=route_id,
            harness="acp",
            error=error,
            duration_seconds=time.monotonic() - started,
        )

    async def _run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        run_id: str | None,
        node_id: str | None,
        attempt: _Attempt,
    ) -> WorkerTerminal:
        # --- pre-dispatch: signed assignment ---
        try:
            assignment = await asyncio.to_thread(
                self._sign, route_id, run_id, node_id, timeout_seconds
            )
        except _UnsignableError as exc:
            return self._failure(route_id, time.monotonic(), f"harness_configuration: {exc}")
        attempt.digest = assignment_digest(assignment)
        attempt.mark = self._mark_receipts()
        _, payload_text, tag_text = assignment.split(".")
        serve_token_provider = self._serve_token_provider
        serve_token = serve_token_provider() if serve_token_provider else None
        secrets = [
            assignment,
            tag_text,
            payload_text,
            serve_token or "",
            self._base_env().get(_API_KEY_ENV, ""),
        ]
        try:
            config_dir = Path(tempfile.mkdtemp(prefix="verdict-acp-attempt-"))
        except OSError as exc:
            return self._failure(
                route_id,
                time.monotonic(),
                "config_write_failed: cannot create the per-attempt directory: "
                + _clean(str(exc), secrets),
            )
        try:
            write_error = _write_attempt_files(
                config_dir,
                task=prompt,
                route_id=route_id,
                serve_base_url=self._serve_base_url,
                cwd=cwd,
                secrets=secrets,
            )
            if write_error is not None:
                return self._failure(route_id, time.monotonic(), write_error)
            attempt.launched = True
            terminal = await self._execute_turn(
                prompt=TASK_PROMPT,
                route_id=route_id,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                config_dir=config_dir,
                secrets=[s for s in secrets if s],
                assignment=assignment,
            )
            if (
                terminal.error
                and attempt.refusal_candidate is None
                and _SERVE_REFUSAL_MESSAGE in terminal.error.lower()
            ):
                attempt.refusal_candidate = 401
            return terminal
        finally:
            shutil.rmtree(config_dir, ignore_errors=True)

    def permission_rule(self, request: Mapping[str, Any], *, cwd: Path) -> bool:
        """Decide an ACP permission request by tool kind, per ADR-054 Decision 5.

        ``execute`` (the shell) is allowed without a path rule. Every other kind
        is allowed only when at least one path is named and every path, resolved
        with realpath, is inside the node's worktree. A request with no path is
        rejected. A kind outside the ten ACP v1 ``ToolKind`` values (``_ACP_TOOL_KINDS``,
        custom ``_``-prefixed kinds included) is rejected wherever its paths point; a
        request with no kind is judged like ``other``, the ACP default.

        The client passes the request as the agent sent it, so the tool details
        can sit at the top level, under ``toolCall``, or both. Every path field
        in both places is checked, and a shape the rule does not recognise is
        rejected (see ``_permission_request_facts``).
        """
        facts = _permission_request_facts(request)
        if facts is None:
            return False
        kind, paths = facts
        if kind is not None and kind not in _ACP_TOOL_KINDS:
            return False
        if kind == "execute":
            return True
        worktree_resolved = os.path.realpath(str(cwd))
        if not paths:
            return False
        for p in paths:
            resolved = os.path.realpath(os.path.join(str(cwd), p))
            if resolved != worktree_resolved and not resolved.startswith(
                worktree_resolved + os.sep
            ):
                return False
        return True

    async def _execute_turn(
        self,
        *,
        prompt: str,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        config_dir: Path,
        secrets: Sequence[str],
        assignment: str,
    ) -> WorkerTerminal:
        env = _build_child_env(
            config_dir=config_dir,
            data_dir=config_dir,
            state_dir=config_dir,
            api_key_env=_API_KEY_ENV,
            api_key_value=assignment,
            base_env=self._base_env(),
        )
        env["VERDICT_WORKER_ROUTE"] = route_id
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
        env["OPENCODE_DISABLE_FREE_MODELS"] = "1"
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        # Nothing is added past the allowlist: no test hook lives here (#1443 item 16). The
        # fake agent's hooks ride on its command line (``env K=V ...`` in ``argv``).

        cancel = asyncio.Event()

        def sink(message: Mapping[str, Any]) -> None:
            pass  # recording is internal to the client

        def permission_rule(request: Mapping[str, Any]) -> bool:
            return self.permission_rule(request, cwd=cwd)

        turn = await run_turn(
            argv=self._argv,
            cwd=str(cwd),
            env=env,
            prompt=prompt,
            turn_timeout=timeout_seconds,
            sink=sink,
            permission_rule=permission_rule,
            # ADR-054 decision 3: the per-attempt config offers each model as
            # ``verdict/<route>``, the same value the OpenCode executor passes.
            config={"model": f"verdict/{route_id}"},
            cancel=cancel,
            secrets=secrets,
            cancel_grace=2.0,
            exit_grace=2.0,
            idle_output_seconds=self.idle_output_seconds,
        )

        return self._map_result(turn, route_id, timeout_seconds, secrets=secrets)

    def _map_result(
        self, turn: AcpTurn, route_id: str, timeout_seconds: float, *, secrets: Sequence[str] = ()
    ) -> WorkerTerminal:
        # Durations are left at the default: ``run`` sets every terminal's to the attempt's
        # wall-clock time (#1443 item 19), so none is written here.
        # The local cancellation origin decides before any client failure (#1443):
        # when Verdict cancelled the turn for the idle bound or for its caller, an
        # agent that then ignores session/cancel makes the client report a cancel
        # timeout, an exit or a malformed line, but the attempt deadline never
        # passed. Such a turn falls through to the stalled or cancelled result below.
        own_cancel = turn.cancel_sent and turn.cancel_reason in {"idle", "caller"}
        # Verdict's own deadline ranks with them (#1443 review): once the deadline sent
        # session/cancel, whatever the agent answered after it (an invalid prompt
        # result, an RPC error, an exit or a malformed line) is a deadline result, with
        # or without a refusal recorded before it.
        own_deadline = (
            turn.cancel_sent
            and turn.cancel_reason == "timeout"
            and turn.failure is not None
            and turn.failure.kind in _AGENT_FAILURES
            and turn.failure.stage not in _SETUP_STAGES
        )
        # Then a refusal the rule recorded, then what the agent did (#1443): an exit,
        # a malformed line or a protocol error after the rule refused does not hide
        # the refusal. Verdict's own deadline and setup failures still come first.
        rule_refused = any(p.decision is False for p in turn.permissions)
        agent_failure_after_refusal = (
            rule_refused
            and not own_deadline
            and turn.failure is not None
            and turn.failure.kind in _AGENT_FAILURES
            and turn.failure.stage not in _SETUP_STAGES
        )
        if turn.failure is not None and not own_cancel and not agent_failure_after_refusal:
            failure = turn.failure
            kind = FailureKind.TIMEOUT if own_deadline else failure.kind
            message = failure.message or ""

            # Setup-stage RPC/protocol failures are non-retryable harness_configuration
            # per ADR-054 Decision 6: the agent never got started, so nothing to retry.
            if failure.stage in _SETUP_STAGES and kind in {
                FailureKind.RPC_ERROR,
                FailureKind.PROTOCOL,
            }:
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model=route_id,
                    harness="acp",
                    error=f"harness_configuration: acp setup failure ({kind.value}: {message})",
                    status_code=None,
                    retry_after_seconds=None,
                    stop_reason="",
                )

            if kind == FailureKind.TIMEOUT:
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model=route_id,
                    harness="acp",
                    error="timeout: the attempt deadline passed",
                    status_code=None,
                    retry_after_seconds=None,
                    stop_reason="timeout",
                )
            if kind == FailureKind.CANCELLED:
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model=route_id,
                    harness="acp",
                    error="cancelled: the attempt was cancelled",
                    status_code=None,
                    retry_after_seconds=None,
                    stop_reason="cancelled",
                )
            if kind == FailureKind.SPAWN:
                return WorkerTerminal(
                    executor_kind="live",
                    ok=False,
                    model=route_id,
                    harness="acp",
                    error=f"worker_error: acp kind=spawn_failed {message}",
                    status_code=None,
                    retry_after_seconds=None,
                    stop_reason="",
                )
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=route_id,
                harness="acp",
                error=f"worker_error: acp kind={kind.value} {message}",
                status_code=None,
                retry_after_seconds=None,
                stop_reason="",
            )

        # Only ``None`` means the agent gave no stop reason. Any string outside the
        # ACP allowlist, the empty string included, is reported as ``unknown`` (#1443).
        if turn.stop_reason is None:
            stop_reason = ""
        elif turn.stop_reason in ACP_STOP_REASONS:
            stop_reason = turn.stop_reason
        else:
            stop_reason = "unknown"
        usage = self._map_usage(turn.usage)
        # The agent holds the assignment in its environment, so anything it says
        # may echo it: scrub before the cap, so a cut cannot split a secret.
        output = scrub_text(turn.text or "", secrets)
        # Cap output at the ADR-054 maximum so a runaway agent cannot exhaust memory.
        if len(output) > self.max_output_bytes:
            output = output[: self.max_output_bytes] + "\n[output truncated by verdict]"

        # Verdict cancelled the turn: never success, even without output.
        # An idle (no output) cancel is reported as stalled. Verdict's own cancel
        # comes before a refusal (#1443): cancelling answers every permission
        # request still pending as cancelled, and records it as not allowed,
        # which is not a refusal the permission rule made.
        if turn.cancel_sent:
            stop_reason = "stalled" if turn.cancel_reason == "idle" else "cancelled"
            error = (
                "stalled: no worker output within the idle bound"
                if turn.cancel_reason == "idle"
                else "cancelled: no final answer"
            )
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=route_id,
                harness="acp",
                error=error,
                status_code=None,
                retry_after_seconds=None,
                stop_reason=stop_reason,
                output=output,
                usage=usage,
            )

        # A refused permission (ADR-054 Decision 6): Verdict's own refusal takes
        # priority over whatever stop reason the agent then gave.
        # Only the rule's own decision is a refusal: a request the client answered
        # ``cancelled`` because the prompt ended first (decision ``None``) is not.
        refused = [p for p in turn.permissions if p.decision is False]
        if refused:
            facts = _permission_request_facts(refused[0].request)
            tool_kind, paths = facts if facts is not None else (None, [])
            path_str = _clean(", ".join(paths), secrets)
            kind_str = _clean(tool_kind or "unknown", secrets)
            return WorkerTerminal(
                executor_kind="live",
                ok=False,
                model=route_id,
                harness="acp",
                error=f"worker_blocked: {kind_str} {path_str}".strip(),
                status_code=None,
                retry_after_seconds=None,
                stop_reason=stop_reason,
                output=output,
                usage=usage,
            )

        # An empty end_turn (no work at all) is not a failure at executor level;
        # recovery classifies it as empty_output and reroutes.
        if turn.empty:
            return WorkerTerminal(
                executor_kind="live",
                ok=True,
                model=route_id,
                harness="acp",
                error="",
                status_code=None,
                retry_after_seconds=None,
                stop_reason="end_turn",
                output="",
                usage=usage,
            )

        # end_turn with work is success; any other stop reason (max_tokens,
        # refusal, unknown) without a local cancel is not.
        if stop_reason == "end_turn" and (output.strip() or turn.tool_calls):
            return WorkerTerminal(
                executor_kind="live",
                ok=True,
                model=route_id,
                harness="acp",
                error="",
                status_code=None,
                retry_after_seconds=None,
                stop_reason=stop_reason,
                output=output,
                usage=usage,
            )

        return WorkerTerminal(
            executor_kind="live",
            ok=False,
            model=route_id,
            harness="acp",
            error="no_final_answer",
            status_code=None,
            retry_after_seconds=None,
            stop_reason=stop_reason or "end_turn",
            output=output,
            usage=usage,
        )

    def _map_usage(self, usage: Any) -> AttemptUsage | None:
        if usage is None:
            return None
        return AttemptUsage(
            input_tokens=usage.input_tokens if hasattr(usage, "input_tokens") else None,
            output_tokens=usage.output_tokens if hasattr(usage, "output_tokens") else None,
            cost_usd=None,
            tokens_source="acp_usage_update",
            turns=None,
            cost_note=None,
        )

    def _sign(
        self, route_id: str, run_id: str | None, node_id: str | None, timeout_seconds: float
    ) -> str:
        if not isinstance(run_id, str) or not run_id:
            raise _UnsignableError(
                "no run id was given for this attempt, so no worker assignment can be signed"
            )
        if not isinstance(node_id, str) or not node_id:
            raise _UnsignableError(
                "no node id was given for this attempt, so no worker assignment can be signed "
                "(a planner call has none)"
            )
        try:
            lifetime = _assignment_lifetime(timeout_seconds)
        except ValueError as exc:
            raise _UnsignableError(str(exc)) from exc
        try:
            key = (self._key_provider or load_assignment_key)()
        except AssignmentError as exc:
            raise _UnsignableError(
                f"the worker assignment signing key is unavailable ({exc.reason})"
            ) from exc
        except Exception as exc:
            raise _UnsignableError(
                f"the worker assignment signing key cannot be loaded ({type(exc).__name__})"
            ) from exc
        now = self._clock() if self._clock else None
        if now is None:
            now = _dt.datetime.now(_dt.timezone.utc)
        with self._issued_lock:
            self._issued = {d: end for d, end in self._issued.items() if end > now}
            for bump in range(MAX_IDENTITY_BUMP_SECONDS + 1):
                issued_at = now + _dt.timedelta(seconds=bump)
                token = mint_assignment(
                    key,
                    route_id=route_id,
                    run_id=run_id,
                    node_id=node_id,
                    lifetime_seconds=lifetime,
                    now=issued_at,
                )
                digest = assignment_digest(token)
                if digest not in self._issued:
                    self._issued[digest] = issued_at + _dt.timedelta(seconds=lifetime)
                    return token
        raise _UnsignableError(
            "the worker assignment cannot be given a distinct identity: this executor already "
            f"holds {MAX_IDENTITY_BUMP_SECONDS + 1} live assignments for the same route, run and "
            "node signed within the same second"
        )
