"""Executor wrapper that injects one labeled S06 fault on the first call."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import (
    EFFORT_OMITTED,
    WorkerExecutor,
    WorkerTerminal,
    executor_gateway_origin,
    release_executor_origin_pin,
    run_executor,
)
from verdict.orchestration.s06_faults import FAULT_ENV, PLANNER_TIMEOUT_SECONDS, S06FaultError


class S06LabeledExecutor:
    """Wrap an executor and inject one S06 fault against a real child process."""

    def __init__(
        self,
        inner: WorkerExecutor,
        fault_type: str,
        *,
        planner_timeout_seconds: float = PLANNER_TIMEOUT_SECONDS,
    ) -> None:
        if fault_type not in {"planner_timeout", "worker_crash"}:
            raise S06FaultError(f"executor wrapper does not support {fault_type}")
        self.inner = inner
        self.fault_type = fault_type
        self.planner_timeout_seconds = planner_timeout_seconds
        self._fired = False
        self.fault_fired = False

    def gateway_origin_for(self, node_id: str, *, route_id: str, cwd: Path) -> str | None:
        return executor_gateway_origin(self.inner, node_id, route_id=route_id, cwd=cwd)

    def release_origin_pin(self, node_id: str, *, route_id: str, cwd: Path) -> None:
        release_executor_origin_pin(self.inner, node_id, route_id=route_id, cwd=cwd)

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
        if not self._fired:
            self._fired = True
            if self.fault_type == "worker_crash":
                return await self._crash_worker(
                    prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
                )
            return await self._timeout_planner(
                prompt,
                route_id=route_id,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                tools=tools,
                effort=effort,
                run_id=run_id,
                node_id=node_id,
            )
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

    async def _crash_worker(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        child = _start_step_child(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )
        await asyncio.sleep(0.05)
        if child.poll() is not None:
            raise S06FaultError("worker_crash found no live worker child process")
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=2)
        if child.poll() is None:
            raise S06FaultError("worker_crash failed to kill the worker child process")
        self.fault_fired = True
        return WorkerTerminal(
            ok=False,
            error="s06 worker_crash",
            stop_reason="worker_crash",
            executor_kind="fault-injected",
            fault_type="worker_crash",
        )

    async def _timeout_planner(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        tools: bool,
        effort: Any,
        run_id: str | None,
        node_id: str | None,
    ) -> WorkerTerminal:
        child = _start_step_child(
            prompt,
            route_id=route_id,
            cwd=cwd,
            timeout_seconds=min(timeout_seconds, self.planner_timeout_seconds),
        )
        deadline = asyncio.get_running_loop().time() + self.planner_timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            if child.poll() is not None:
                self.fault_fired = False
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
            await asyncio.sleep(0.02)
        if child.poll() is None:
            os.kill(child.pid, signal.SIGKILL)
            child.wait(timeout=2)
            self.fault_fired = True
            return WorkerTerminal(
                ok=False,
                error="s06 planner_timeout",
                stop_reason="planner_timeout",
                executor_kind="fault-injected",
                fault_type="planner_timeout",
            )
        self.fault_fired = False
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


def _start_step_child(
    prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
) -> subprocess.Popen[bytes]:
    request = {
        "prompt": prompt,
        "route_id": route_id,
        "cwd": str(cwd),
        "timeout_seconds": timeout_seconds,
    }
    child = subprocess.Popen(
        [sys.executable, "-m", "verdict.orchestration.s06_child"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(cwd),
    )
    assert child.stdin is not None
    child.stdin.write(json.dumps(request).encode("utf-8"))
    child.stdin.close()
    return child


def wrap_from_env(executor: WorkerExecutor, *, role: str) -> WorkerExecutor:
    """Wrap planner/worker executors when VERDICT_S06_FAULT is set."""
    fault = os.environ.get(FAULT_ENV) or ""
    if role == "worker" and fault == "worker_crash":
        return S06LabeledExecutor(executor, "worker_crash")
    if role == "planner" and fault == "planner_timeout":
        return S06LabeledExecutor(executor, "planner_timeout")
    return executor
