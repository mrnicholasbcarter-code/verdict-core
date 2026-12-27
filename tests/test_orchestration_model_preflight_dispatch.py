"""A worker is not called until its actual route and tool contract qualify."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from verdict.orchestration import controller_operations as operations
from verdict.orchestration.contracts import WorkerTerminal
from verdict.orchestration.model_preflight import PreflightResult


def _terminal(route: str) -> WorkerTerminal:
    return WorkerTerminal(ok=True, output="work", model=route, executor_kind="live")


class SpyExecutor:
    def __init__(self):
        self.calls: list[tuple[str, str, bool]] = []
        self.run = AsyncMock(side_effect=self._run)

    async def _run(self, prompt: str, **kwargs: Any) -> WorkerTerminal:
        self.calls.append((prompt, kwargs["route_id"], kwargs.get("tools", True)))
        return _terminal(kwargs["route_id"])


def _qualifies(contract, mechanism=None, clock=None):
    return PreflightResult(
        "qualified",
        True,
        ("structured_tool_call", "arguments_valid"),
        contract.route_id,
        "2026-12-27T04:02:00Z",
        "2026-12-27T04:07:00Z",
    )


def test_no_worker_dispatch_without_a_matching_pass(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()
    calls = []

    def fake_probe(contract, mechanism, clock):
        calls.append(contract)
        return _qualifies(contract)

    monkeypatch.setattr(
        "verdict.orchestration.controller_operations._preflight_worker_route", fake_probe
    )
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "implement only my owned file with structured tool output",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="worker",
            attempt_id="node-1",
        )
    )
    assert len(calls) == 1
    assert calls[0].route_id == "provider/route-a"
    assert calls[0].mode == "structured-tool"
    assert len(spy.calls) == 1
    assert terminal.ok is True


def test_route_contract_refusal_never_dispatches_to_the_worker(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()
    seen = []

    def refuse(contract, mechanism, clock):
        seen.append(contract)
        from datetime import datetime, timezone

        from verdict.orchestration.model_preflight import _fail

        return _fail(
            contract,
            "probe_contract_refused",
            datetime.now(timezone.utc),
            ["required_tool_missing"],
        )

    monkeypatch.setattr(
        "verdict.orchestration.controller_operations._preflight_worker_route", refuse
    )
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "implement only my owned file",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="worker",
            attempt_id="node-1",
        )
    )
    assert spy.run.await_count == 0
    assert terminal.ok is False
    assert terminal.error == "preflight_refused"
    assert len(seen) == 1


def test_non_worker_call_cannot_be_dispatched_with_the_worker_contract(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()
    monkeypatch.setattr(
        "verdict.orchestration.controller_operations._preflight_worker_route", _qualifies
    )
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "plain structured answer",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="planner",
            attempt_id="plan-1",
        )
    )
    assert spy.run.await_count == 1
    assert terminal.ok is True


def test_default_live_route_without_proof_is_never_dispatched(tmp_path: Path):
    spy = SpyExecutor()
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "implement owned file",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="worker",
            attempt_id="node-1",
        )
    )
    assert terminal.ok is False
    assert terminal.error == "preflight_refused"
    assert spy.run.await_count == 0


def test_preflight_refusal_is_route_failure_and_verification_failure_is_preserved():
    from datetime import datetime, timezone

    from verdict.orchestration.recovery import FailureIntelligence

    classifier = FailureIntelligence()
    now = datetime.now(timezone.utc)
    refused = classifier.classify(
        WorkerTerminal(ok=False, error="preflight_refused", model="provider/route-a"), now=now
    )
    verification = classifier.classify(
        WorkerTerminal(
            ok=False, error="verification_failed: test assertion", model="provider/route-a"
        ),
        now=now,
    )
    assert refused.action == "REROUTE"
    assert verification.action == "CORRECT_IMPLEMENTATION"
