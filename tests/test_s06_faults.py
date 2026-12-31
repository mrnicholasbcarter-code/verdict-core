"""Real S06 fault injection: process kill, CI env, and serve-port refusal."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from verdict.orchestration.contracts import WorkerTerminal
from verdict.orchestration.s06_executor import S06LabeledExecutor
from verdict.orchestration.s06_faults import (
    CI_FAILURE_ENV,
    FaultHarness,
    S06FaultError,
    apply_fault_to_receipt,
    ci_gate_fails,
    exclude_injected_failures,
    receipt_fault_fields,
    tcp_open,
    tcp_refused,
)


def _sleep_child(seconds: float) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_unknown_fault_fails_closed() -> None:
    with pytest.raises(S06FaultError, match="unknown fault"):
        FaultHarness().inject("disk_full")


def test_planner_timeout_sigkills_real_process() -> None:
    child = _sleep_child(30)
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
    child = _sleep_child(30)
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
    assert ci_gate_fails() is False


def test_network_partition_refuses_then_recovers() -> None:
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert tcp_open("127.0.0.1", port) is True
        record = FaultHarness().inject_network_partition(host="127.0.0.1", port=port)
        assert record.fault_type == "network_partition"
        assert record.fault_injected is True
        assert record.recovered is True
        assert tcp_open("127.0.0.1", port) is True
        assert tcp_refused("127.0.0.1", 1) is True
    finally:
        server.shutdown()
        server.server_close()


def test_network_partition_requires_running_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the port reserved but not listening, including for both fallback probes.
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        port = holder.getsockname()[1]
        monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("VERDICT_GATEWAY", f"http://127.0.0.1:{port}")
        with pytest.raises(S06FaultError, match="reachable"):
            FaultHarness().inject_network_partition(host="127.0.0.1", port=port)


def test_receipt_labels_required() -> None:
    child = _sleep_child(5)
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
    child = _sleep_child(0.1)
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


def test_labeled_executor_worker_crash_then_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_S06_STEP_CMD", "sleep 30")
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
    assert wrapped.fault_fired is True
    assert second.ok is True
    assert inner.calls == 1


def test_labeled_executor_planner_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERDICT_S06_STEP_CMD", "sleep 30")
    wrapped = S06LabeledExecutor(_Hang(), "planner_timeout", planner_timeout_seconds=0.1)

    async def _run() -> WorkerTerminal:
        return await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=5)

    terminal = asyncio.run(_run())
    assert terminal.ok is False
    assert terminal.fault_type == "planner_timeout"
    assert terminal.executor_kind == "fault-injected"
    assert wrapped.fault_fired is True


def test_verbose_child_output_does_not_masquerade_as_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "VERDICT_S06_STEP_CMD",
        "python -c \"import sys; sys.stdout.write('x'*200000); sys.stderr.write('y'*200000)\"",
    )
    wrapped = S06LabeledExecutor(_Ok(), "planner_timeout", planner_timeout_seconds=2.0)

    async def _run() -> WorkerTerminal:
        return await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=5)

    terminal = asyncio.run(_run())
    assert wrapped.fault_fired is False
    assert terminal.fault_type == ""
    assert terminal.ok is True


def test_labeled_executor_planner_timeout_miss_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_S06_STEP_CMD", "true")
    wrapped = S06LabeledExecutor(_Ok(), "planner_timeout", planner_timeout_seconds=2.0)

    async def _run() -> WorkerTerminal:
        return await wrapped.run("p", route_id="r", cwd=tmp_path, timeout_seconds=5)

    terminal = asyncio.run(_run())
    assert terminal.ok is True
    assert terminal.fault_type == ""
    assert terminal.executor_kind != "fault-injected"
    assert wrapped.fault_fired is False


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True
