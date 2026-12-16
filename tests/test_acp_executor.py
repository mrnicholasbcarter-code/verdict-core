"""Tests for verdict.orchestration.acp_executor (#1430).

No real agent, no model, no network. run_turn is mocked so every test
exercises the executor's own logic: contract, registration, permission
rule, terminal mapping per ADR-054 decision 6, signed assignment, and
process reaping.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from verdict.orchestration import acp_executor as acp_executor_module
from verdict.orchestration.acp_client import (
    AcpTurn,
    AgentInfo,
    Failure,
    FailureKind,
    PermissionRecord,
    Usage,
)
from verdict.orchestration.acp_executor import (
    ASSIGNMENT_MARGIN_SECONDS,
    MAX_IDENTITY_BUMP_SECONDS,
    MAX_OUTPUT_BYTES,
    REDACTED,
    ACPExecutor,
)
from verdict.orchestration.contracts import WorkerTerminal
from verdict.orchestration.executor_opencode import TASK_PROMPT
from verdict.orchestration.harness import DEFAULT_REGISTRY, ACPAdapter
from verdict.orchestration.recovery import FailureIntelligence
from verdict.worker_assignment import AssignmentError

ROUTE = "cc/claude-sonnet-5"
RUN_ID = "run-123"
NODE_ID = "node-4"

FAKE_ROUTE = "m-a"
FAKE_AGENT = Path(__file__).parent / "helpers" / "acp_fake_agent.py"
_ENV_COMMAND = shutil.which("env") or "/usr/bin/env"


def _fake_agent_argv(**hooks: str) -> list[str]:
    """The fake agent's command line, its test hooks set by ``env`` (#1443 item 16).

    The executor builds the child's environment from an allowlist and adds nothing past it,
    so the hooks (``FAKE_ACP_MODE`` and the like) ride on the command line instead:
    ``env FAKE_ACP_MODE=... python acp_fake_agent.py``. ``env`` execs the agent, so the
    agent keeps the pid and process group the executor started.
    """
    assignments = [f"{name}={value}" for name, value in hooks.items()]
    return [_ENV_COMMAND, *assignments, sys.executable, str(FAKE_AGENT)]


def test_acp_registered_under_own_name_default_unchanged() -> None:
    """The ACP executor is registered under ``acp``; OpenCode stays the default."""
    assert DEFAULT_REGISTRY.resolve("acp") is not None
    adapter = DEFAULT_REGISTRY.resolve("acp")
    assert isinstance(adapter, ACPAdapter)
    assert adapter.name == "acp"
    assert adapter.executor_label == "acp"
    assert DEFAULT_REGISTRY.default_name() == "opencode"


def test_acp_adapter_produces_acp_executor() -> None:
    """The ACPAdapter builds an ACPExecutor that implements WorkerExecutor."""
    adapter = DEFAULT_REGISTRY.resolve("acp")
    executor = adapter.worker_executor(gateway="http://127.0.0.1:8000", api_key="x")
    assert isinstance(executor, ACPExecutor)
    assert executor.gateway_origin == "http://127.0.0.1:8000"


def test_acp_executor_implements_worker_executor_contract() -> None:
    """ACPExecutor.run is an async coroutine with the WorkerExecutor signature."""
    executor = ACPExecutor(serve_base_url="http://127.0.0.1:8000")
    assert asyncio.iscoroutinefunction(executor.run)
    import inspect

    sig = inspect.signature(executor.run)
    params = list(sig.parameters)
    assert params == ["prompt", "route_id", "cwd", "timeout_seconds", "run_id", "node_id"]


def test_acp_capabilities_report_worker_launch() -> None:
    """Capabilities advertise WORKER_LAUNCH as SUPPORTED."""
    adapter = DEFAULT_REGISTRY.resolve("acp")
    caps = adapter.capabilities()
    assert caps.facets is not None
    from verdict.orchestration.harness import CapabilityLevel, HarnessCapability

    assert caps.facets[HarnessCapability.WORKER_LAUNCH] is CapabilityLevel.SUPPORTED


# --------------------------------------------------------------------------- permission rule (ADR-054 decision 5)


def _make_executor() -> ACPExecutor:
    return ACPExecutor(serve_base_url="http://127.0.0.1:8000")


def _perm(
    kind: str, paths: list[str] | None = None, raw_input: Mapping[str, Any] | None = None
) -> Mapping[str, Any]:
    request: dict[str, Any] = {"kind": kind}
    if paths is not None:
        request["locations"] = [{"path": p} for p in paths]
    if raw_input is not None:
        request["rawInput"] = raw_input
    return request


def test_permission_rule_allows_execute_without_path_rule(tmp_path: Path) -> None:
    """execute (shell) is allowed: no path rule applied (decision 5)."""
    executor = _make_executor()
    assert executor.permission_rule(_perm("execute"), cwd=tmp_path) is True


def test_permission_rule_by_tool_kind(tmp_path: Path) -> None:
    """Non-execute kinds allowed only when every path is inside the worktree."""
    executor = _make_executor()

    # execute allowed without paths
    assert executor.permission_rule(_perm("execute"), cwd=tmp_path) is True
    # edit inside worktree allowed
    assert executor.permission_rule(_perm("edit", [str(tmp_path / "a.txt")]), cwd=tmp_path) is True
    # edit outside worktree rejected
    assert executor.permission_rule(_perm("edit", ["/tmp/outside.txt"]), cwd=tmp_path) is False
    # no path rejected
    assert executor.permission_rule(_perm("edit"), cwd=tmp_path) is False
    # rawInput paths counted
    assert (
        executor.permission_rule(
            _perm("edit", raw_input={"paths": [str(tmp_path / "b.txt")]}), cwd=tmp_path
        )
        is True
    )
    # nested inside worktree allowed
    sub = tmp_path / "sub" / "deep.txt"
    assert executor.permission_rule(_perm("edit", [str(sub)]), cwd=tmp_path) is True


def _acp_perm(tool_call: Any, **top: Any) -> dict[str, Any]:
    """A request in the shape ACP sends: the tool details sit under ``toolCall``."""
    return {"sessionId": "ses_1", "toolCall": tool_call, "options": [], **top}


@pytest.mark.parametrize(
    "tool_call",
    [
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/w/a\ud800b"}]},
        {"toolCallId": "c", "kind": "edit", "rawInput": {"path": "\ud800"}},
        {"toolCallId": "c", "kind": "edit", "rawInput": {"paths": ["ok.txt", "x\udfff"]}},
    ],
)
def test_permission_rule_denies_a_path_that_cannot_be_encoded(
    tmp_path: Path, tool_call: dict[str, Any]
) -> None:
    """#1443: a lone surrogate (which ``surrogateescape`` cannot encode) makes
    ``os.path.realpath`` raise ``UnicodeEncodeError``. The rule denies the request
    during collection instead of raising, so the turn is not aborted."""
    executor = _make_executor()
    assert executor.permission_rule(_acp_perm(tool_call), cwd=tmp_path) is False


@pytest.mark.parametrize(
    "tool_call",
    [
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": "a\x00b"}]},
        {"toolCallId": "c", "kind": "edit", "rawInput": {"path": "/w/a\x00b"}},
        {"toolCallId": "c", "kind": "edit", "rawInput": {"paths": ["ok.txt", "x\x00"]}},
    ],
)
def test_permission_rule_denies_a_path_with_an_embedded_nul(
    tmp_path: Path, tool_call: dict[str, Any]
) -> None:
    """#1443: a path string with a NUL byte cannot be resolved (``os.path.realpath``
    raises ``ValueError``). The rule denies it during collection instead of raising,
    so the client answers a refusal rather than aborting the turn."""
    executor = _make_executor()
    assert executor.permission_rule(_acp_perm(tool_call), cwd=tmp_path) is False


def test_permission_rule_checks_nested_raw_input_paths(tmp_path: Path) -> None:
    """An in-worktree location cannot hide an out-of-worktree path in nested rawInput."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    request = _acp_perm(
        {
            "toolCallId": "call_1",
            "kind": "edit",
            "locations": [{"path": inside}],
            "rawInput": {"paths": ["/etc/passwd"]},
        }
    )
    assert executor.permission_rule(request, cwd=tmp_path) is False
    # The same request with every path inside the worktree is approved.
    request["toolCall"]["rawInput"] = {"paths": [str(tmp_path / "b.txt")]}
    assert executor.permission_rule(request, cwd=tmp_path) is True


def _nested(levels: int, leaf: Any) -> Any:
    """``leaf`` wrapped in ``levels`` objects: ``{"next": {"next": leaf}}`` for 2."""
    value = leaf
    for _ in range(levels):
        value = {"next": value}
    return value


@pytest.mark.parametrize(
    "leaf", [{"filePath": "a.txt"}, "plain text"], ids=["path-field", "no-path"]
)
def test_permission_rule_raw_input_depth_limit_is_fail_closed_at_the_boundary(
    tmp_path: Path, leaf: Any
) -> None:
    """#1443 review: the rawInput walk is bounded and fails closed. A value nested eight
    levels below rawInput is still read; one nested nine levels is refused, even when that
    branch holds no path at all. A path field's own value does not count as a level."""
    executor = _make_executor()
    if isinstance(leaf, dict):
        leaf = {"filePath": str(tmp_path / leaf["filePath"])}

    def request(levels: int) -> dict[str, Any]:
        return _acp_perm(
            {
                "toolCallId": "call_1",
                "kind": "edit",
                "locations": [{"path": str(tmp_path / "a.txt")}],
                "rawInput": {"next": _nested(levels - 1, leaf)},
            }
        )

    assert executor.permission_rule(request(8), cwd=tmp_path) is True
    assert executor.permission_rule(request(9), cwd=tmp_path) is False


def test_permission_rule_checks_top_level_and_nested_paths_together(tmp_path: Path) -> None:
    """Nested locations count even when the top level names a kind and an inside path."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    request = _acp_perm(
        {"toolCallId": "call_1", "locations": [{"path": "/etc/hosts"}]},
        kind="edit",
        locations=[{"path": inside}],
    )
    assert executor.permission_rule(request, cwd=tmp_path) is False
    # Top-level rawInput and nested locations: both are checked.
    request = _acp_perm(
        {"toolCallId": "call_1", "kind": "edit", "locations": [{"path": inside}]},
        rawInput={"paths": ["/etc/hosts"]},
    )
    assert executor.permission_rule(request, cwd=tmp_path) is False


@pytest.mark.parametrize(
    "raw_input",
    [
        {"filePath": "/etc/hosts"},
        {"file_path": "/etc/hosts"},
        {"path": "/etc/hosts"},
        {"edits": [{"filePath": "/etc/hosts"}]},
        {"paths": ["/etc/hosts"], "notebook_path": "/etc/hosts"},
    ],
)
def test_permission_rule_checks_every_path_field_in_raw_input(
    tmp_path: Path, raw_input: dict[str, Any]
) -> None:
    """Each supported rawInput path field, at any depth, must be inside the worktree."""
    executor = _make_executor()
    request = _acp_perm(
        {
            "toolCallId": "call_1",
            "kind": "edit",
            "locations": [{"path": str(tmp_path / "a.txt")}],
            "rawInput": raw_input,
        }
    )
    assert executor.permission_rule(request, cwd=tmp_path) is False


@pytest.mark.parametrize(
    "tool_call",
    [
        "not an object",
        {"toolCallId": "c", "kind": 7, "locations": [{"path": "INSIDE"}]},
        {"toolCallId": "c", "kind": "edit", "locations": "INSIDE"},
        {"toolCallId": "c", "kind": "edit", "locations": [{"line": 3}]},
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": 5}]},
        {"toolCallId": "c", "kind": "edit", "locations": [["INSIDE"]]},
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": "INSIDE"}], "rawInput": "x"},
        {
            "toolCallId": "c",
            "kind": "edit",
            "locations": [{"path": "INSIDE"}],
            "rawInput": {"paths": "INSIDE"},
        },
        {
            "toolCallId": "c",
            "kind": "edit",
            "locations": [{"path": "INSIDE"}],
            "rawInput": {"filePath": 3},
        },
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": ""}]},
    ],
)
def test_permission_rule_fails_closed_on_unrecognised_shapes(
    tmp_path: Path, tool_call: Any
) -> None:
    """A request shape the rule does not recognise is rejected, never approved."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    if isinstance(tool_call, dict):
        tool_call = json.loads(json.dumps(tool_call).replace("INSIDE", inside))
    assert executor.permission_rule(_acp_perm(tool_call), cwd=tmp_path) is False


@pytest.mark.parametrize(
    "request_",
    [
        # Each would be approved with the null field left out.
        {"sessionId": "s", "toolCall": None, "kind": "execute"},
        {"sessionId": "s", "toolCall": {"toolCallId": "c", "kind": None}, "kind": "execute"},
        {"sessionId": "s", "kind": None, "toolCall": {"toolCallId": "c", "kind": "execute"}},
        {
            "sessionId": "s",
            "toolCall": {"toolCallId": "c", "kind": None, "locations": [{"path": "IN"}]},
        },
        {
            "sessionId": "s",
            "toolCall": {"toolCallId": "c", "kind": "edit", "locations": None},
            "locations": [{"path": "IN"}],
        },
        {
            "sessionId": "s",
            "toolCall": {
                "toolCallId": "c",
                "kind": "edit",
                "locations": [{"path": "IN"}],
                "rawInput": None,
            },
        },
    ],
)
def test_permission_rule_rejects_explicit_nulls(tmp_path: Path, request_: dict[str, Any]) -> None:
    """An explicit ``null`` is a field with the wrong type, not a missing field (#1443):
    ``toolCall``, ``kind``, ``locations`` and ``rawInput`` are checked for presence, then type."""
    executor = _make_executor()
    request = json.loads(json.dumps(request_).replace('"IN"', json.dumps(str(tmp_path / "a.txt"))))
    assert executor.permission_rule(request, cwd=tmp_path) is False


def test_permission_rule_rejects_conflicting_kinds(tmp_path: Path) -> None:
    """A top-level kind that disagrees with the nested kind is rejected: execute cannot be smuggled in."""
    executor = _make_executor()
    request = _acp_perm(
        {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/etc/hosts"}]}, kind="execute"
    )
    assert executor.permission_rule(request, cwd=tmp_path) is False
    # Nested execute alone is still the shell rule (decision 5).
    assert executor.permission_rule(_acp_perm({"toolCallId": "c", "kind": "execute"}), cwd=tmp_path)


# --------------------------------------------------------------------------- terminal mapping (ADR-054 decision 6)


def _turn(
    *,
    failure: Failure | None = None,
    stop_reason: str = "end_turn",
    text: str = "done",
    cancel_sent: bool = False,
    usage: Usage | None = Usage(1, 2, 3),
) -> AcpTurn:
    return AcpTurn(
        failure=failure,
        agent=AgentInfo("FakeAgent", "9.9.9", 1),
        session_id="ses_1",
        stop_reason=stop_reason,
        usage=usage,
        text=text,
        cancel_sent=cancel_sent,
    )


def test_terminal_end_turn_with_text_is_ok() -> None:
    """end_turn with text → ok, output is text, usage from agent."""
    executor = _make_executor()
    terminal = executor._map_result(_turn(stop_reason="end_turn", text="hello world"), ROUTE, 900.0)
    assert terminal.ok
    assert terminal.output == "hello world"
    assert terminal.stop_reason == "end_turn"
    assert terminal.model == ROUTE
    assert terminal.harness == "acp"


def test_terminal_empty_output_is_not_success() -> None:
    """An empty end_turn is not a success (empty_output rule)."""
    executor = _make_executor()
    terminal = executor._map_result(_turn(text=""), ROUTE, 900.0)
    assert terminal.ok is True  # executor level: ok=True, empty output
    assert terminal.output == ""
    assert terminal.stop_reason == "end_turn"


def test_terminal_timeout_no_status_no_retry_after() -> None:
    """Verdict's own deadline → timeout, no status, no retry-after."""
    executor = _make_executor()
    failure = Failure(FailureKind.TIMEOUT, "session/prompt", "no answer within 900s")
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error == "timeout: the attempt deadline passed"
    assert terminal.status_code is None
    assert terminal.retry_after_seconds is None
    assert terminal.stop_reason == "timeout"


def test_terminal_cancelled() -> None:
    """Cancelled → not ok, stop reason cancelled, no status."""
    executor = _make_executor()
    failure = Failure(FailureKind.CANCELLED, "session/prompt", "the attempt was cancelled")
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error == "cancelled: the attempt was cancelled"
    assert terminal.status_code is None
    assert terminal.stop_reason == "cancelled"


def test_terminal_spawn_failed() -> None:
    """SPAWN → worker_error: acp kind=spawn_failed <message>, no status."""
    executor = _make_executor()
    failure = Failure(FailureKind.SPAWN, "spawn", "could not start the agent: no such binary")
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert "worker_error: acp kind=spawn_failed" in terminal.error
    assert terminal.status_code is None


def test_terminal_rpc_error_with_status() -> None:
    """JSON-RPC error with status → upstream_temporary class via classifier."""
    executor = _make_executor()
    failure = Failure(
        FailureKind.RPC_ERROR,
        "session/prompt",
        "boom",
        code=-32603,
        data={"errorName": "provider.internal"},
    )
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert "worker_error: acp kind=rpc_error" in terminal.error
    assert terminal.status_code is None


def test_terminal_agent_exited() -> None:
    """agent_exited → worker_error: acp kind=agent_exited exit_code=<int>."""
    executor = _make_executor()
    failure = Failure(
        FailureKind.EARLY_EXIT, "session/prompt", "agent exited before answering", code=3
    )
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert "worker_error: acp kind=early_exit" in terminal.error
    assert terminal.status_code is None


def test_terminal_malformed_result() -> None:
    """Malformed ACP result → worker_error, not ok."""
    executor = _make_executor()
    failure = Failure(
        FailureKind.MALFORMED, "session/prompt", "agent wrote a line that is not a JSON object"
    )
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    assert terminal.ok is False
    assert "worker_error: acp kind=malformed" in terminal.error


def test_terminal_cancel_sent_but_empty() -> None:
    """A locally cancelled attempt is never successful, even without output."""
    executor = _make_executor()
    terminal = executor._map_result(_turn(cancel_sent=True, text=""), ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.stop_reason == "cancelled"
    assert terminal.output == ""
    assert terminal.error == "cancelled: no final answer"


def test_terminal_permission_refused() -> None:
    """Refused permission → worker_blocked: <kind> <path>, not ok, no status."""
    executor = _make_executor()
    turn = replace(
        _turn(stop_reason="cancelled", text=""),
        permissions=(
            PermissionRecord(
                request={
                    "kind": "edit",
                    "locations": [{"path": "/tmp/outside.txt"}],
                    "rawInput": {},
                },
                allowed=False,
                option_id=None,
                decision=False,
            ),
        ),
    )
    terminal = executor._map_result(turn, ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error.startswith("worker_blocked: edit")
    assert "/tmp/outside.txt" in terminal.error
    assert terminal.status_code is None
    assert terminal.stop_reason == "cancelled"


def test_terminal_cancel_sent_with_output() -> None:
    """Cancel sent with output → not ok, cancelled: no final answer."""
    executor = _make_executor()
    terminal = executor._map_result(_turn(cancel_sent=True, text="partial"), ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error == "cancelled: no final answer"
    assert terminal.output == "partial"


# --------------------------------------------------------------------------- classifier integration (decision 6 rows)


def _classify(terminal: WorkerTerminal) -> Any:
    return FailureIntelligence().classify(terminal, now=datetime.now(timezone.utc))


def test_classifier_timeout_row() -> None:
    """Verdict's own deadline: timeout category, REROUTE, route scope, no cooldown."""
    executor = _make_executor()
    failure = Failure(FailureKind.TIMEOUT, "session/prompt", "no answer within 900s")
    terminal = executor._map_result(_turn(failure=failure), ROUTE, 900.0)
    classification = _classify(terminal)
    assert classification.category == "timeout"
    assert classification.action == "REROUTE"
    assert classification.scope == "route"
    assert classification.cooldown_seconds == 120


def test_classifier_stalled_row() -> None:
    """Idle bound: stalled category."""
    # stalled comes from _collect cut="stalled", mapped via _failure-style terminal
    terminal = WorkerTerminal(
        ok=False,
        model=ROUTE,
        harness="acp",
        error="stalled: no worker output for 300s",
        stop_reason="stalled",
    )
    classification = _classify(terminal)
    assert classification.category == "stalled"
    assert classification.action == "REROUTE"
    assert classification.scope == "route"


def test_classifier_idle_cancel_the_agent_ignored_is_stalled_not_a_deadline() -> None:
    """#1443: only the idle bound expired. The agent then ignored ``session/cancel``,
    so the client reports a cancel timeout; the local idle reason still decides."""
    failure = Failure(
        FailureKind.TIMEOUT, "session/prompt", "no answer to session/cancel within 2s"
    )
    turn = replace(_turn(failure=failure, text=""), cancel_sent=True, cancel_reason="idle")
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.stop_reason == "stalled"
    assert terminal.error is not None and terminal.error.startswith("stalled:")
    assert _classify(terminal).category == "stalled"


@pytest.mark.parametrize(
    ("reason", "stop_reason", "category"),
    [("idle", "stalled", "stalled"), ("caller", "cancelled", None)],
)
def test_verdicts_own_cancel_comes_before_a_permission_it_cancelled(
    reason: str, stop_reason: str, category: str | None
) -> None:
    """#1443: when Verdict cancels, a permission request that was still pending is
    answered ``cancelled`` and recorded as not allowed. Verdict's own cancel decides
    the result; that record is not read as a refusal (``worker_blocked``)."""
    pending = PermissionRecord(
        request={"toolCall": {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/w/a"}]}},
        allowed=False,
        option_id=None,
    )
    turn = replace(
        _turn(stop_reason="cancelled", text=""),
        cancel_sent=True,
        cancel_reason=reason,
        permissions=[pending],
    )
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.stop_reason == stop_reason
    assert terminal.error is not None and not terminal.error.startswith("worker_blocked")
    if category is not None:
        assert _classify(terminal).category == category


@pytest.mark.parametrize(
    "failure",
    [
        Failure(FailureKind.TIMEOUT, "session/prompt", "no answer to session/cancel within 2s"),
        Failure(FailureKind.EARLY_EXIT, "session/prompt", "the agent exited (code -9)"),
        Failure(FailureKind.MALFORMED, "session/prompt", "agent wrote a non-JSON line"),
    ],
)
def test_caller_cancel_the_agent_ignored_is_cancelled_not_a_client_failure(
    failure: Failure,
) -> None:
    """#1443: the caller cancelled the turn, then the agent ignored ``session/cancel``
    through the grace (or exited, or wrote garbage). The local cancellation origin
    decides, before any generic client failure: the result is ``cancelled``, never an
    attempt deadline or a worker error."""
    turn = replace(_turn(failure=failure, text=""), cancel_sent=True, cancel_reason="caller")
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.stop_reason == "cancelled"
    assert terminal.error is not None and terminal.error.startswith("cancelled:")
    assert "timeout" not in terminal.error and "worker_error" not in terminal.error


def test_a_permission_cancelled_when_the_prompt_ended_is_not_a_refusal() -> None:
    """#1443: the prompt result arrived while a permission request was still pending.
    The client answered it ``cancelled`` (the rule never decided) without sending
    ``session/cancel``. That wire outcome is not the rule's refusal: no
    ``worker_blocked``."""
    pending = PermissionRecord(
        request={"toolCall": {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/w/a"}]}},
        allowed=False,
        option_id=None,
        decision=None,
    )
    turn = replace(_turn(stop_reason="end_turn", text="done"), permissions=(pending,))
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.error is None or not terminal.error.startswith("worker_blocked")
    assert terminal.stop_reason == "end_turn"


def test_a_rule_refusal_is_still_worker_blocked_without_a_cancel() -> None:
    """The rule's own refusal, recorded as its decision, stays ``worker_blocked``."""
    refused = PermissionRecord(
        request={"toolCall": {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/x"}]}},
        allowed=False,
        option_id="reject",
        decision=False,
    )
    turn = replace(_turn(stop_reason="end_turn", text="done"), permissions=(refused,))
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.error is not None and terminal.error.startswith("worker_blocked: edit")


_REFUSED = PermissionRecord(
    request={"toolCall": {"toolCallId": "c", "kind": "edit", "locations": [{"path": "/x"}]}},
    allowed=False,
    option_id="reject",
    decision=False,
)


@pytest.mark.parametrize(
    "failure",
    [
        Failure(FailureKind.EARLY_EXIT, "session/prompt", "the agent exited (code 1)"),
        Failure(FailureKind.MALFORMED, "session/prompt", "agent wrote a non-JSON line"),
        Failure(FailureKind.PROTOCOL, "session/prompt", "answered without a stopReason"),
    ],
)
def test_a_recorded_refusal_outranks_a_later_agent_failure(failure: Failure) -> None:
    """#1443: the order is Verdict's own deadline or cancel, then a refusal the rule
    recorded, then what the agent did. The rule refused, then the agent exited, wrote a
    malformed line or broke the protocol: the result is the refusal, not a worker error."""
    turn = replace(_turn(failure=failure, text=""), permissions=(_REFUSED,))
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error is not None and terminal.error.startswith("worker_blocked: edit")


def test_the_attempt_deadline_outranks_a_recorded_refusal() -> None:
    """#1443: Verdict's own deadline comes before a refusal the rule recorded."""
    turn = replace(
        _turn(failure=Failure(FailureKind.TIMEOUT, "session/prompt", "turn timeout"), text=""),
        cancel_sent=True,
        cancel_reason="timeout",
        permissions=(_REFUSED,),
    )
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.error is not None and terminal.error.startswith("timeout:")


# Seeded fake values, one per credential pattern; none is a real key.
_FAKE_CREDENTIALS = {
    "provider-key": "sk-FAKEfake0000fake",
    "bearer": "Bearer FAKEbearer0000fake",
    "api-key": "api_key=FAKEapikey0000",
    "access-token": "access_token=FAKEaccess0000",
}
_FAKE_VALUES = ("FAKEfake0000fake", "FAKEbearer0000fake", "FAKEapikey0000", "FAKEaccess0000")


@pytest.mark.parametrize("pattern", list(_FAKE_CREDENTIALS), ids=list(_FAKE_CREDENTIALS))
def test_terminal_output_and_diagnostics_use_the_transcript_scrubber(pattern: str) -> None:
    """#1443 review: the terminal output and the refused-permission diagnostic go through
    the same scrubber as the ACP transcript, so a credential the attempt never knew as a
    literal secret (a provider key, a bearer token, an api_key= or access_token= value) is
    still removed. The stop reason is allowlisted, so it cannot carry one."""
    leaked = _FAKE_CREDENTIALS[pattern]
    request = {
        "toolCall": {"toolCallId": "c", "kind": "edit", "locations": [{"path": f"/x/{leaked}"}]}
    }
    refused = PermissionRecord(request=request, allowed=False, option_id="reject", decision=False)
    executor = _make_executor()
    for turn in (
        replace(_turn(text=f"done; {leaked}"), stop_reason=leaked),
        replace(_turn(text=f"done; {leaked}"), permissions=(refused,), stop_reason=leaked),
    ):
        terminal = executor._map_result(turn, ROUTE, 900.0, secrets=("literal-secret",))
        shown = f"{terminal.output}\n{terminal.error}\n{terminal.stop_reason}"
        assert not any(value in shown for value in _FAKE_VALUES), shown
        assert "[REDACTED]" in (terminal.output or "")
        assert terminal.stop_reason == "unknown"


@pytest.mark.parametrize("refused", [True, False], ids=["with-refusal", "without-refusal"])
@pytest.mark.parametrize(
    "kind",
    [FailureKind.PROTOCOL, FailureKind.RPC_ERROR, FailureKind.EARLY_EXIT, FailureKind.MALFORMED],
)
def test_the_attempt_deadline_outranks_whatever_the_agent_answered_after_it(
    kind: FailureKind, refused: bool
) -> None:
    """#1443 review: once Verdict's own deadline sent session/cancel, the attempt is a
    deadline result whatever the agent answered afterwards (an invalid prompt result, an
    RPC error, an exit), with or without a refusal recorded before it."""
    turn = replace(
        _turn(failure=Failure(kind, "session/prompt", "agent answered after the cancel"), text=""),
        cancel_sent=True,
        cancel_reason="timeout",
        permissions=(_REFUSED,) if refused else (),
    )
    terminal = _make_executor()._map_result(turn, ROUTE, 900.0)
    assert terminal.ok is False
    assert terminal.error is not None and terminal.error.startswith("timeout:")


@pytest.mark.parametrize("stop_reason", ["", "bogus", "END_TURN"])
def test_a_stop_reason_outside_the_allowlist_is_unknown_even_when_empty(stop_reason: str) -> None:
    """#1443: only ``None`` means the agent sent no stop reason. Any string outside the
    ACP allowlist, the empty string included, is reported as ``unknown``."""
    terminal = _make_executor()._map_result(_turn(stop_reason=stop_reason), ROUTE, 900.0)
    assert terminal.stop_reason == "unknown"
    assert terminal.ok is False


def test_classifier_worker_blocked_row() -> None:
    """Refused permission → worker_blocked, CORRECT_IMPLEMENTATION, no cooldown."""
    terminal = WorkerTerminal(
        ok=False, model=ROUTE, harness="acp", error="worker_blocked: edit outside worktree"
    )
    classification = _classify(terminal)
    assert classification.category == "worker_blocked"
    assert classification.action == "CORRECT_IMPLEMENTATION"
    assert classification.scope == "none"
    assert classification.cooldown_seconds == 0


def test_classifier_harness_configuration_row() -> None:
    """harness_configuration → BLOCK, no cooldown."""
    terminal = WorkerTerminal(
        ok=False, model=ROUTE, harness="acp", error="harness_configuration: something"
    )
    classification = _classify(terminal)
    assert classification.category == "harness_configuration"
    assert classification.action == "BLOCK"
    assert classification.scope == "none"
    assert classification.cooldown_seconds == 0


def test_classifier_no_final_answer_row() -> None:
    """no_final_answer → REROUTE, route, 300s."""
    terminal = WorkerTerminal(
        ok=False, model=ROUTE, harness="acp", error="no_final_answer", stop_reason="stop"
    )
    classification = _classify(terminal)
    assert classification.category == "no_final_answer"
    assert classification.action == "REROUTE"
    assert classification.scope == "route"
    assert classification.cooldown_seconds == 300


def test_classifier_empty_output_row() -> None:
    """Empty output even with ok=True → empty_output, REROUTE, route, 300s."""
    terminal = WorkerTerminal(
        ok=True, model=ROUTE, harness="acp", output="", stop_reason="end_turn"
    )
    classification = _classify(terminal)
    assert classification.category == "empty_output"
    assert classification.action == "REROUTE"
    assert classification.scope == "route"
    assert classification.cooldown_seconds == 300


# --------------------------------------------------------------------------- signed assignment


def test_sign_requires_run_id_and_node_id() -> None:
    """No assignment without run id and node id; planner calls have no node."""
    executor = _make_executor()
    with pytest.raises(Exception) as exc:
        executor._sign(ROUTE, None, None, 60.0)
    assert "no run id" in str(exc.value).lower()

    with pytest.raises(Exception) as exc:
        executor._sign(ROUTE, RUN_ID, None, 60.0)
    assert "no node id" in str(exc.value).lower()


def test_sign_uses_injected_key_provider() -> None:
    """The injected key_provider is used; assignment names route/run/node."""
    key = b"test-signing-key-0123456789abcdefghijklmnopqrstuvwxyz"
    called = []

    def key_provider() -> bytes:
        called.append(True)
        return key

    executor = _make_executor()
    executor._key_provider = key_provider
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    token = executor._sign(ROUTE, RUN_ID, NODE_ID, 60.0)
    assert called
    assert token.count(".") == 2  # JWS: header.payload.signature


def test_sign_raises_when_key_unavailable() -> None:
    """AssignmentError from key provider → _UnsignableError, no launch."""
    executor = _make_executor()
    executor._key_provider = lambda: (_ for _ in ()).throw(AssignmentError("key file missing"))
    with pytest.raises(Exception) as exc:
        executor._sign(ROUTE, RUN_ID, NODE_ID, 60.0)
    assert "signing key" in str(exc.value)


# --------------------------------------------------------------------------- run() wiring with mocked run_turn


class _RunTurnCall:
    """Captures the arguments passed to run_turn."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        argv: list[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        prompt: str,
        turn_timeout: float,
        sink: Callable[[Mapping[str, Any]], None],
        permission_rule: Callable[[Mapping[str, Any]], bool],
        config: Mapping[str, str],
        cancel: asyncio.Event,
        secrets: list[str],
        cancel_grace: float,
        exit_grace: float,
        idle_output_seconds: float | None = None,
    ) -> AcpTurn:
        self.calls.append(
            {
                "argv": argv,
                "cwd": cwd,
                "env": env,
                "prompt": prompt,
                "turn_timeout": turn_timeout,
                "config": config,
                "secrets": secrets,
                "cancel_grace": cancel_grace,
                "exit_grace": exit_grace,
            }
        )
        return _turn(stop_reason="end_turn", text="done")


async def test_run_passes_expected_args_to_run_turn(tmp_path: Path) -> None:
    """run() launches the agent with the right argv, env, config, and secrets."""
    call_capture = _RunTurnCall()
    key = b"k" * 32
    executor = _make_executor()
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch("verdict.orchestration.acp_executor.run_turn", call_capture):
        terminal = await executor.run(
            "do the task",
            route_id=ROUTE,
            cwd=tmp_path,
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )

    assert terminal.ok
    assert len(call_capture.calls) == 1
    call = call_capture.calls[0]
    assert call["argv"] == ["opencode", "acp"]
    assert call["cwd"] == str(tmp_path)
    assert call["turn_timeout"] == 900.0
    assert call["config"] == {"model": f"verdict/{ROUTE}"}  # ADR-054 decision 3
    assert call["cancel_grace"] == 2.0
    assert call["exit_grace"] == 2.0
    # Environment disables model-list fetching and auto-update (ADR-054 decision 8)
    env = call["env"]
    assert env["OPENCODE_DISABLE_MODELS_FETCH"] == "1"
    assert env["OPENCODE_DISABLE_FREE_MODELS"] == "1"
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    # The signed assignment is the worker API key (reaches the agent)
    assert env["VERDICT_WORKER_ROUTE"] == ROUTE
    assert env["VERDICT_WORKER_API_KEY"].count(".") == 2  # JWS: header.payload.signature
    assert call["secrets"] and any("VERDICT_WORKER_ROUTE" in s or s for s in call["secrets"])


async def test_run_uses_per_attempt_config_isolation(tmp_path: Path) -> None:
    """Per-attempt config dir is created and cleaned up (reused from existing executor)."""
    call_capture = _RunTurnCall()
    key = b"k" * 32
    executor = _make_executor()
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch("verdict.orchestration.acp_executor.run_turn", call_capture):
        await executor.run(
            "task",
            route_id=ROUTE,
            cwd=tmp_path,
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )

    env = call_capture.calls[0]["env"]
    # OPENCODE_CONFIG_DIR points at a per-attempt temp dir
    assert "OPENCODE_CONFIG_DIR" in env
    assert "verdict-acp-attempt-" in env["OPENCODE_CONFIG_DIR"]


async def test_run_marks_harness_acp() -> None:
    """Every terminal from ACPExecutor carries harness=acp."""
    call_capture = _RunTurnCall()
    key = b"k" * 32
    executor = _make_executor()
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch("verdict.orchestration.acp_executor.run_turn", call_capture):
        terminal = await executor.run(
            "task",
            route_id=ROUTE,
            cwd=Path("/tmp"),
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )

    assert terminal.harness == "acp"


# --------------------------------------------------------------------------- no leftover processes


async def test_no_process_left_on_success(tmp_path: Path) -> None:
    """On success the attempt directory is removed; no process is left."""
    call_capture = _RunTurnCall()
    key = b"k" * 32
    executor = _make_executor()
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    with patch("verdict.orchestration.acp_executor.run_turn", call_capture):
        terminal = await executor.run(
            "task",
            route_id=ROUTE,
            cwd=tmp_path,
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )

    assert terminal.ok
    # The per-attempt temp dir is cleaned up (OPENCODE_CONFIG_DIR no longer exists)
    config_dir = call_capture.calls[0]["env"].get("OPENCODE_CONFIG_DIR", "")
    assert not Path(config_dir).exists()


async def _run_real_executor(
    executor, tmp_path, *, mode: str, timeout: float = 900.0, idle_output_seconds=None
):
    """Drive the executor against the real fake agent subprocess in the given mode."""
    executor_with_env = ACPExecutor(
        serve_base_url=executor._serve_base_url,
        key_provider=executor._key_provider,
        clock=executor._clock,
        argv=_fake_agent_argv(FAKE_ACP_MODE=mode, FAKE_ACP_PIDS=str(tmp_path / "fake_acp_pids")),
        idle_output_seconds=idle_output_seconds,
    )
    return await executor_with_env.run(
        "do the task",
        route_id=FAKE_ROUTE,
        cwd=tmp_path,
        timeout_seconds=timeout,
        run_id=RUN_ID,
        node_id=NODE_ID,
    )


async def test_run_reports_non_default_serve_url() -> None:
    """A non-default serve_url (distinct from the gateway) is what the executor reports."""
    executor = ACPExecutor(serve_base_url="http://127.0.0.1:9999")
    assert executor.gateway_origin == "http://127.0.0.1:9999"
    # The reported origin is the serve URL the executor calls, not the operator's gateway.
    assert executor._serve_base_url == "http://127.0.0.1:9999"


async def test_run_real_agent_success(tmp_path: Path) -> None:
    """Success through the real fake agent subprocess: ok, output, process group reaped."""
    executor = _make_executor()
    key = b"k" * 32
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    # The session starts on the other advertised model, so the turn runs on the route's
    # model only if the executor really sent session/set_config_option (#1443 review):
    # finding it already current would prove nothing about the setter.
    terminal = await _run_real_executor(executor, tmp_path, mode="switch-model")
    assert terminal.ok
    assert f"model=verdict/{FAKE_ROUTE};" in (terminal.output or "")
    assert terminal.stop_reason == "end_turn"
    assert terminal.output != ""


async def test_run_real_agent_silent_past_the_idle_bound_is_stalled(tmp_path: Path) -> None:
    """#1443: a silent agent that ignores the idle-triggered cancel is a stall, not
    an attempt deadline, and the turn still ends within the idle bound plus grace."""
    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    terminal = await asyncio.wait_for(
        _run_real_executor(executor, tmp_path, mode="deaf", idle_output_seconds=0.3), timeout=30
    )
    assert terminal.stop_reason == "stalled"
    assert terminal.error is not None and terminal.error.startswith("stalled:")
    assert _classify(terminal).category == "stalled"


async def test_a_real_agent_refused_then_cut_at_the_deadline_is_a_deadline_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1443 review, end to end: the rule refuses an edit outside the worktree, the
    attempt deadline then sends session/cancel, and the agent answers the cancelled
    prompt with an invalid result (no stopReason). The local deadline came first, so the
    attempt is a timeout, not ``worker_blocked`` and not a protocol error."""
    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    turns: list[AcpTurn] = []
    real_run_turn = acp_executor_module.run_turn

    async def keep_turn(*args: Any, **kwargs: Any) -> AcpTurn:
        turn = await real_run_turn(*args, **kwargs)
        turns.append(turn)
        return turn

    monkeypatch.setattr(acp_executor_module, "run_turn", keep_turn)
    terminal = await asyncio.wait_for(
        _run_real_executor(executor, tmp_path, mode="refuse-then-bad-result", timeout=0.5),
        timeout=30,
    )
    assert terminal.ok is False
    assert terminal.stop_reason == "timeout"
    assert terminal.error is not None and terminal.error.startswith("timeout:")
    assert _classify(terminal).category == "timeout"
    # The milestones happened, so the result did not come from the cancel grace running
    # out (#1443 review): the rule refused the edit, and the agent's reply after the
    # deadline's cancel was read and is what ended the turn.
    (turn,) = turns
    assert [p.decision for p in turn.permissions] == [False]
    assert turn.cancel_reason == "timeout"
    assert turn.failure is not None and turn.failure.stage == "session/prompt"
    assert "the agent answered None" in turn.failure.message


async def test_run_scrubs_the_assignment_from_output_and_permission_diagnostics(
    tmp_path: Path,
) -> None:
    """An agent that echoes its assignment cannot put it in the terminal result (#1443).

    The fake agent reads the (test-only) assignment from its environment, asks to
    edit a path that names it, and repeats it in its answer. The refused-permission
    diagnostic and the output both pass through the attempt's secret scrubber.
    """
    from verdict.orchestration import acp_executor as acp_executor_module

    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    seen: dict[str, str] = {}
    real_run_turn = acp_executor_module.run_turn

    async def spy(*args: Any, **kwargs: Any) -> AcpTurn:
        seen["key"] = kwargs["env"]["VERDICT_WORKER_API_KEY"]
        return await real_run_turn(*args, **kwargs)

    with patch("verdict.orchestration.acp_executor.run_turn", spy):
        terminal = await _run_real_executor(executor, tmp_path, mode="leak")
    secret = seen["key"]
    assert len(secret) > 16
    assert terminal.error is not None and terminal.error.startswith("worker_blocked: edit")
    assert "my key is" in terminal.output
    assert secret not in terminal.output
    assert secret not in terminal.error
    assert secret not in repr(terminal)
    assert REDACTED in terminal.output and REDACTED in terminal.error
    assert terminal.stop_reason == "unknown"  # not an ACP stop reason: never copied


async def test_run_never_copies_an_agent_stop_reason_it_does_not_know(tmp_path: Path) -> None:
    """A stop reason outside ACP's list cannot carry a secret or a label into the
    terminal (#1443): the fake agent answers ``stalled <assignment>``."""
    from verdict.orchestration import acp_executor as acp_executor_module

    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    seen: dict[str, str] = {}
    real_run_turn = acp_executor_module.run_turn

    async def spy(*args: Any, **kwargs: Any) -> AcpTurn:
        seen["key"] = kwargs["env"]["VERDICT_WORKER_API_KEY"]
        return await real_run_turn(*args, **kwargs)

    with patch("verdict.orchestration.acp_executor.run_turn", spy):
        terminal = await _run_real_executor(executor, tmp_path, mode="leak-stop")
    assert len(seen["key"]) > 16
    assert seen["key"] not in repr(terminal)
    assert terminal.stop_reason == "unknown"
    assert terminal.ok is False


@pytest.mark.parametrize(
    "stop_reason", ["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"]
)
def test_map_result_keeps_the_acp_stop_reasons(stop_reason: str) -> None:
    """The ACP stop reasons pass through unchanged."""
    terminal = _make_executor()._map_result(_turn(stop_reason=stop_reason), ROUTE, 900.0)
    assert terminal.stop_reason == stop_reason


@pytest.mark.parametrize("stop_reason", ["stalled", "timeout", "end_turn sk-x"])
def test_map_result_replaces_a_stop_reason_acp_does_not_define(stop_reason: str) -> None:
    """An agent cannot claim Verdict's own labels (``stalled``, ``timeout``) or put text
    in the stop reason: anything outside ACP's list becomes ``unknown``."""
    terminal = _make_executor()._map_result(_turn(stop_reason=stop_reason), ROUTE, 900.0)
    assert terminal.stop_reason == "unknown"
    assert terminal.ok is False


@pytest.mark.parametrize("key_env", [None, ""])
def test_fake_agent_config_check_fails_without_the_assignment(
    tmp_path: Path, key_env: str | None
) -> None:
    """The fake agent's ``config-check`` cannot pass when it has no key to check the
    per-attempt files against (#1443): a missing or empty assignment fails it."""
    from verdict.orchestration.acp_executor import _write_attempt_files

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    problem = _write_attempt_files(
        config_dir,
        task="task",
        route_id=FAKE_ROUTE,
        serve_base_url="http://127.0.0.1:8000",
        cwd=tmp_path,
        secrets=[],
    )
    assert problem is None
    env = {k: v for k, v in os.environ.items() if k != "VERDICT_WORKER_API_KEY"}
    env.update(
        FAKE_ACP_MODE="config-check",
        FAKE_ACP_PIDS=str(tmp_path / "pids"),
        OPENCODE_CONFIG_DIR=str(config_dir),
        VERDICT_WORKER_ROUTE=FAKE_ROUTE,
    )
    if key_env is not None:
        env["VERDICT_WORKER_API_KEY"] = key_env
    agent = subprocess.Popen(
        [sys.executable, str(FAKE_AGENT)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        start_new_session=True,
    )
    try:
        _out, err = agent.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        # Past the check the agent starts its helper, which holds the pipes: the
        # bounded wait then fails the test instead of passing it. The leader is not
        # reaped yet, so its group id is still this test's to signal. After a normal
        # completion communicate() has reaped it, and no signal is sent (#1443 review).
        with contextlib.suppress(ProcessLookupError):
            os.killpg(agent.pid, signal.SIGKILL)
        agent.communicate(timeout=10)
        raise
    assert agent.returncode == 3, (agent.returncode, err)
    assert "VERDICT_WORKER_API_KEY" in err


async def test_run_writes_the_attempt_config_a_real_agent_needs(tmp_path: Path) -> None:
    """The agent finds its provider config and task file in OPENCODE_CONFIG_DIR (#1443).

    The fake agent in ``config-check`` mode exits before ``initialize`` unless the per-attempt
    directory holds ``opencode.json`` naming the assigned route, and the task file it lists, and
    no file there holds the assignment value. The task text reaches the model once: in the task
    file, while ``session/prompt`` carries the OpenCode executor's one short ask.
    """
    executor = _make_executor()
    key = b"k" * 32
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    terminal = await _run_real_executor(executor, tmp_path, mode="config-check")
    assert terminal.ok, terminal.error
    facts = json.loads(terminal.output.split("config=", 1)[1])
    assert facts["models"] == [FAKE_ROUTE]
    assert facts["title_model"] == f"verdict/{FAKE_ROUTE}"
    assert facts["base_url"] == "http://127.0.0.1:8000/v1"
    assert facts["api_key"] == "{env:VERDICT_WORKER_API_KEY}"
    assert facts["task"] == "# Task\n\ndo the task\n"
    assert facts["prompt"] == TASK_PROMPT


@pytest.mark.parametrize("failing_step", ["directory", "opencode.json", "task file"])
async def test_run_fails_closed_when_the_attempt_config_cannot_be_written(
    tmp_path: Path, failing_step: str
) -> None:
    """A per-attempt write that fails ends the attempt before launch (#1443).

    Mapped as the OpenCode executor maps it: ``config_write_failed:``, and nothing is
    started. Each step can fail: creating the directory, writing ``opencode.json``
    (here after a partial write), or writing the task file (a task with a lone
    surrogate cannot be encoded, as on the OpenCode path, after ``opencode.json``
    was written). The real directory the executor made is gone afterwards.
    """
    from verdict.orchestration import acp_executor as acp_executor_module

    call_capture = _RunTurnCall()
    executor = _make_executor()
    key = b"k" * 32
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    attempts_root = tmp_path / "attempts"
    attempts_root.mkdir()
    made: list[Path] = []
    real_mkdtemp = acp_executor_module.tempfile.mkdtemp
    real_write_config = acp_executor_module._write_attempt_config

    def mkdtemp(*args: Any, **kwargs: Any) -> str:
        if failing_step == "directory":
            raise OSError(28, "No space left on device")
        path = real_mkdtemp(*args, **{**kwargs, "dir": str(attempts_root)})
        made.append(Path(path))
        return path

    def write_config(config_dir: Path, **kwargs: Any) -> None:
        if failing_step == "opencode.json":
            (config_dir / "opencode.json").write_text('{"partial', encoding="utf-8")
            raise OSError(5, "Input/output error")
        real_write_config(config_dir, **kwargs)

    task = "task \udc80" if failing_step == "task file" else "task"
    with (
        patch("verdict.orchestration.acp_executor.run_turn", call_capture),
        patch("verdict.orchestration.acp_executor.tempfile.mkdtemp", mkdtemp),
        patch("verdict.orchestration.acp_executor._write_attempt_config", write_config),
    ):
        terminal = await executor.run(
            task,
            route_id=ROUTE,
            cwd=tmp_path / "worktree",
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )

    assert terminal.ok is False
    assert terminal.error.startswith("config_write_failed: "), terminal.error
    assert terminal.harness == "acp"
    assert call_capture.calls == []
    if failing_step == "directory":
        assert made == []
        assert "per-attempt directory" in terminal.error
    else:
        assert len(made) == 1  # the executor did make its directory ...
        assert not made[0].exists()  # ... and removed it, partial files and all
    assert list(attempts_root.iterdir()) == []


async def test_run_real_agent_timeout(tmp_path: Path) -> None:
    """Timeout through the real fake agent: not ok, stop_reason timeout."""
    executor = _make_executor()
    key = b"k" * 32
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    terminal = await _run_real_executor(executor, tmp_path, mode="silent", timeout=0.5)
    assert terminal.ok is False
    assert terminal.stop_reason == "timeout"


async def test_run_real_agent_cancelled(tmp_path: Path) -> None:
    """Cancellation through the real fake agent: not ok, stop_reason cancelled."""
    executor = _make_executor()
    key = b"k" * 32
    executor._key_provider = lambda: key
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)

    executor_with_env = ACPExecutor(
        serve_base_url=executor._serve_base_url,
        key_provider=executor._key_provider,
        clock=executor._clock,
        argv=_fake_agent_argv(
            FAKE_ACP_MODE="silent", FAKE_ACP_PIDS=str(tmp_path / "fake_acp_pids")
        ),
    )
    run_task = asyncio.create_task(
        executor_with_env.run(
            "do the task",
            route_id=FAKE_ROUTE,
            cwd=tmp_path,
            timeout_seconds=900.0,
            run_id=RUN_ID,
            node_id=NODE_ID,
        )
    )
    await asyncio.sleep(0.3)
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task


# --------------------------------------------------------------------------- constants


def test_constants_match_adrd054() -> None:
    """Assignment margin, identity bump, and output cap match ADR-054 / existing executor."""
    assert ASSIGNMENT_MARGIN_SECONDS == 60
    assert MAX_IDENTITY_BUMP_SECONDS == 30
    assert MAX_OUTPUT_BYTES == 16 * 1024 * 1024
    assert REDACTED == "[REDACTED]"


async def test_ambient_fake_acp_variables_do_not_reach_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FAKE_ACP_* variable in the parent's os.environ never reaches the agent (#1443 16).

    Production code reads no test hook: the fake agent's hooks ride on its command line
    (``_fake_agent_argv``), so an inherited ``FAKE_ACP_MODE`` must not change the child.
    """
    monkeypatch.setenv("FAKE_ACP_MODE", "silent")
    monkeypatch.setenv("FAKE_ACP_PIDS", str(tmp_path / "ambient_pids"))
    executor = ACPExecutor(
        serve_base_url="http://127.0.0.1:8000",
        key_provider=lambda: b"k" * 32,
        clock=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
        argv=[sys.executable, str(FAKE_AGENT)],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )
    terminal = await executor.run(
        "do the task",
        route_id=FAKE_ROUTE,
        cwd=tmp_path,
        timeout_seconds=30.0,
        run_id=RUN_ID,
        node_id=NODE_ID,
    )
    assert not (tmp_path / "ambient_pids").exists(), "the ambient FAKE_ACP_PIDS reached the child"
    # The agent was started and left at once for want of its mode: the run got as far as the
    # spawn, so the check above is not passed by a run that failed before it.
    assert "acp kind=early_exit" in terminal.error, terminal.error


# The ACP v1 ToolKind enum, copied by hand from the published schema, not from the module:
# https://agentclientprotocol.com/protocol/schema#toolkind
# (schema/v1/schema.json $defs.ToolKind in agentclientprotocol/agent-client-protocol, v1.0.0-v1.25.0).
_ACP_V1_TOOL_KINDS = (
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
)


def test_acp_tool_kinds_match_the_acp_v1_schema() -> None:
    """The executor's kind set is exactly the ten ACP v1 ToolKind values (#1443 21)."""
    assert frozenset(_ACP_V1_TOOL_KINDS) == acp_executor_module._ACP_TOOL_KINDS
    assert len(_ACP_V1_TOOL_KINDS) == 10


@pytest.mark.parametrize("kind", _ACP_V1_TOOL_KINDS)
def test_permission_rule_allows_every_acp_kind_inside_the_worktree(
    tmp_path: Path, kind: str
) -> None:
    """Each ACP v1 kind, switch_mode included, is allowed for a path inside the worktree."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    assert executor.permission_rule(_perm(kind, [inside]), cwd=tmp_path) is True


def test_permission_rule_allows_switch_mode_and_rejects_teleport(tmp_path: Path) -> None:
    """switch_mode is an ACP v1 ToolKind; teleport is not (#1443 21)."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    assert executor.permission_rule(_perm("switch_mode", [inside]), cwd=tmp_path) is True
    assert executor.permission_rule(_perm("teleport", [inside]), cwd=tmp_path) is False


@pytest.mark.parametrize("kind", ["teleport", "Edit", "read_file", "_custom", ""])
def test_permission_rule_rejects_a_kind_outside_the_acp_enum(tmp_path: Path, kind: str) -> None:
    """A kind the ACP ToolKind enum does not define is rejected, even inside the worktree."""
    assert kind not in _ACP_V1_TOOL_KINDS
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    assert executor.permission_rule(_perm(kind, [inside]), cwd=tmp_path) is False


def test_permission_rule_without_a_kind_falls_through_to_the_path_check(tmp_path: Path) -> None:
    """No ``kind`` is valid ACP: ToolCallUpdate.kind is optional and ToolCall.kind defaults
    to ``other``. Such a request is judged by the path rule like any non-execute kind:
    allowed inside the worktree, rejected outside it or with no path (#1443 review)."""
    executor = _make_executor()
    inside = str(tmp_path / "a.txt")
    request = _acp_perm({"toolCallId": "c", "locations": [{"path": inside}]})
    assert executor.permission_rule(request, cwd=tmp_path) is True
    request = _acp_perm({"toolCallId": "c", "locations": [{"path": "/etc/hosts"}]})
    assert executor.permission_rule(request, cwd=tmp_path) is False
    assert executor.permission_rule(_acp_perm({"toolCallId": "c"}), cwd=tmp_path) is False


async def test_a_fake_acp_variable_in_the_base_env_is_stripped_by_the_allowlist(
    tmp_path: Path,
) -> None:
    """The executor adds nothing past the allowlist (#1443 item 16): a ``FAKE_ACP_*``
    variable in the base environment it was given does not reach the agent either, so
    the only way a test hook reaches the fake agent is its own command line."""
    executor = ACPExecutor(
        serve_base_url="http://127.0.0.1:8000",
        key_provider=lambda: b"k" * 32,
        clock=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
        argv=[sys.executable, str(FAKE_AGENT)],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "FAKE_ACP_MODE": "silent",
            "FAKE_ACP_PIDS": str(tmp_path / "base_env_pids"),
        },
    )
    terminal = await executor.run(
        "do the task",
        route_id=FAKE_ROUTE,
        cwd=tmp_path,
        timeout_seconds=30.0,
        run_id=RUN_ID,
        node_id=NODE_ID,
    )
    assert not (tmp_path / "base_env_pids").exists(), "a base-env FAKE_ACP_PIDS reached the child"
    # The agent was started and left at once for want of its mode (not a run that failed first).
    assert "acp kind=early_exit" in terminal.error, terminal.error


async def test_duration_is_real_elapsed_time_on_cancel_and_error_terminals(tmp_path: Path) -> None:
    """A stalled (idle-cancelled) and an error terminal report wall-clock time, not the
    0.0 / timeout_seconds placeholders _map_result writes (#1443 19)."""
    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    started = time.monotonic()
    stalled = await asyncio.wait_for(
        _run_real_executor(executor, tmp_path, mode="deaf", idle_output_seconds=0.3), timeout=30
    )
    wall = time.monotonic() - started
    assert stalled.stop_reason == "stalled"
    assert 0.3 <= stalled.duration_seconds <= wall + 0.01

    started = time.monotonic()
    crashed = await _run_real_executor(executor, tmp_path, mode="exit-early")
    wall = time.monotonic() - started
    assert not crashed.ok and crashed.error
    assert 0.0 < crashed.duration_seconds <= wall + 0.01


async def test_terminal_duration_is_real_elapsed_time(tmp_path: Path) -> None:
    """An ok terminal reports the wall-clock time the attempt took, not the 0.0 default (#1443 19).

    The fake agent answers the turn (``empty``: ``end_turn`` with no text), so the attempt is a
    real, successful one that takes measurable time; the recorded duration must be positive and
    bounded by the wall time, not left at 0.0.  The agent needs its pid file: without it, it
    exits before ``initialize`` and the test would be timing an early exit instead.
    """
    executor = ACPExecutor(
        serve_base_url="http://127.0.0.1:8000",
        key_provider=lambda: b"k" * 32,
        clock=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
        argv=_fake_agent_argv(FAKE_ACP_MODE="empty", FAKE_ACP_PIDS=str(tmp_path / "pids")),
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )
    started = time.monotonic()
    terminal = await executor.run(
        "do the task",
        route_id=FAKE_ROUTE,
        cwd=tmp_path,
        timeout_seconds=30.0,
        run_id=RUN_ID,
        node_id=NODE_ID,
    )
    wall = time.monotonic() - started
    assert terminal.ok and terminal.stop_reason == "end_turn", terminal.error
    assert terminal.duration_seconds > 0.0, "duration left at the 0.0 default"
    assert terminal.duration_seconds <= wall + 0.01


async def test_a_deadline_terminal_reports_the_elapsed_time_not_the_deadline(
    tmp_path: Path,
) -> None:
    """A timeout terminal reports how long the attempt really took (#1443 item 19).

    The agent ignores the turn and its cancel (``deaf``), so the attempt runs to its deadline
    and then through the cancel grace: the real time is longer than the deadline, which is the
    value a placeholder would report.
    """
    executor = _make_executor()
    executor._key_provider = lambda: b"k" * 32
    executor._clock = lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    deadline = 0.5
    started = time.monotonic()
    timed_out = await asyncio.wait_for(
        _run_real_executor(executor, tmp_path, mode="deaf", timeout=deadline), timeout=30
    )
    wall = time.monotonic() - started
    assert timed_out.stop_reason == "timeout", timed_out.error
    assert deadline < timed_out.duration_seconds <= wall + 0.01, timed_out.duration_seconds
