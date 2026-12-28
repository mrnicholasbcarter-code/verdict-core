"""Real S06 fault injection: process kill, CI env, and serve-port block."""

from __future__ import annotations

import asyncio
import os
import socket
from pathlib import Path

import pytest

from verdict.orchestration.contracts import WorkerTerminal
from verdict.orchestration.s06_executor import S06LabeledExecutor
from verdict.orchestration.s06_faults import (
    CI_FAILURE_ENV,
    FaultHarness,
    S06FaultError,
    apply_fault_to_receipt,
    exclude_injected_failures,
    receipt_fault_fields,
    spawn_sleeper,
)


def test_unknown_fault_fails_closed() -> None:
    with pytest.raises(S06FaultError, match="unknown fault"):
        FaultHarness().inject("disk_full")


def test_planner_timeout_sigkills_real_process() -> None:
    child = spawn_sleeper(30)
    try:
        record = FaultHarness().inject_planner_timeout(pid=child.pid, timeout_seconds=0.2)
        assert record.fault_injected is True
        assert record.fault_type == "planner_timeout"
        assert record.recovered is True
        assert child.poll() is not None
        assert child.returncode == -9 or child.returncode == 9 or not _alive(child.pid)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)


def test_worker_crash_sigkills_real_process() -> None:
    child = spawn_sleeper(30)
    try:
        record = FaultHarness().inject_worker_crash(pid=child.pid)
        assert record.fault_type == "worker_crash"
        assert record.fault_injected is True
        assert record.recovered is True
        child.wait(timeout=2)
        assert child.poll() is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)


def test_ci_failure_sets_env_and_recovers() -> None:
    os.environ.pop(CI_FAILURE_ENV, None)
    record = FaultHarness().inject_ci_failure()
    assert record.fault_type == "ci_failure"
    assert record.recovered is True
    assert os.environ.get(CI_FAILURE_ENV) != "1"


def test_network_partition_blocks_and_releases_port() -> None:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    port = int(holder.getsockname()[1])
    holder.close()
    harness = FaultHarness()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", port))
    blocker.listen(1)
    harness._blocker = blocker
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    probe.connect(("127.0.0.1", port))
    probe.close()
    harness.clear_network_partition()
    record = harness.inject_network_partition(host="127.0.0.1", port=port)
    assert record.fault_type == "network_partition"
    assert record.fault_injected is True
    assert record.recovered is True
    free = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    free.bind(("127.0.0.1", port))
    free.close()


def test_receipt_labels_required() -> None:
    child = spawn_sleeper(5)
    try:
        record = FaultHarness().inject_worker_crash(pid=child.pid)
        labels = receipt_fault_fields(record)
        assert labels == {"fault_injected": True, "fault_type": "worker_crash"}
        labeled = apply_fault_to_receipt({"run_id": "r1"}, record)
        assert labeled["fault_injected"] is True
        assert labeled["fault_type"] == "worker_crash"
        assert labeled["run_id"] == "r1"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)


def test_exclude_injected_failures() -> None:
    kept = exclude_injected_failures(
        [
            {"outcome": "failure", "fault_injected": True},
            {"outcome": "failure", "fault_injected": False},
        ]
    )
    assert kept == [{"outcome": "failure", "fault_injected": False}]


def test_dead_pid_fails_closed() -> None:
    child = spawn_sleeper(0.1)
    child.wait(timeout=2)
    with pytest.raises(S06FaultError, match="not running"):
        FaultHarness().inject_worker_crash(pid=child.pid)


class _Hang:
    async def run(self, prompt: str, **kwargs: object) -> WorkerTerminal:
        await asyncio.sleep(5)
        return WorkerTerminal(ok=True, output=prompt)


class _Ok:
    def __init__(self) -> None:
        self.calls = 0

    async def run(self, prompt: str, **kwargs: object) -> WorkerTerminal:
        self.calls += 1
        return WorkerTerminal(ok=True, output="ok", model=str(kwargs.get("route_id") or ""))


def test_labeled_executor_worker_crash_then_recovers(tmp_path: Path) -> None:
    inner = _Ok()
    wrapped = S06LabeledExecutor(inner, "worker_crash")

    async def _run() -> tuple[WorkerTerminal, WorkerTerminal]:
        first = await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=1)
        second = await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=1)
        return first, second

    first, second = asyncio.run(_run())
    assert first.ok is False
    assert first.fault_type == "worker_crash"
    assert first.executor_kind == "fault-injected"
    assert second.ok is True
    assert inner.calls == 1


def test_labeled_executor_planner_timeout(tmp_path: Path) -> None:
    wrapped = S06LabeledExecutor(_Hang(), "planner_timeout", planner_timeout_seconds=0.1)

    async def _run() -> WorkerTerminal:
        return await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=5)

    terminal = asyncio.run(_run())
    assert terminal.ok is False
    assert terminal.fault_type == "planner_timeout"
    assert terminal.executor_kind == "fault-injected"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
