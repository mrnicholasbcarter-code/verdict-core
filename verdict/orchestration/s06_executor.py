"""Executor wrapper that injects one labeled S06 fault on the first call."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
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
from verdict.orchestration.s06_faults import (
    FAULT_ENV,
    PLANNER_TIMEOUT_SECONDS,
    S06FaultError,
    spawn_sleeper,
)


class S06LabeledExecutor:
    """Wrap an executor and inject one S06 fault, labeled on the terminal."""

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
                    prompt,
                    route_id=route_id,
                    cwd=cwd,
                    timeout_seconds=timeout_seconds,
                    tools=tools,
                    effort=effort,
                    run_id=run_id,
                    node_id=node_id,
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
        worker = spawn_sleeper(max(timeout_seconds, 5.0))
        task = asyncio.create_task(
            run_executor(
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
        )
        await asyncio.sleep(0.05)
        if worker.poll() is not None:
            task.cancel()
            raise S06FaultError("worker_crash found no live worker subprocess")
        os.kill(worker.pid, signal.SIGKILL)
        worker.wait(timeout=2)
        if worker.poll() is None:
            task.cancel()
            raise S06FaultError("worker_crash failed to kill the worker subprocess")
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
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
        planner = spawn_sleeper(max(self.planner_timeout_seconds + 5.0, 5.0))
        task = asyncio.create_task(
            run_executor(
                self.inner,
                prompt,
                route_id=route_id,
                cwd=cwd,
                timeout_seconds=min(timeout_seconds, self.planner_timeout_seconds),
                tools=tools,
                effort=effort,
                run_id=run_id,
                node_id=node_id,
            )
        )
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self.planner_timeout_seconds)
        except TimeoutError:
            os.kill(planner.pid, signal.SIGKILL)
            planner.wait(timeout=2)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            self.fault_fired = True
            return WorkerTerminal(
                ok=False,
                error="s06 planner_timeout",
                stop_reason="planner_timeout",
                executor_kind="fault-injected",
                fault_type="planner_timeout",
            )
        if planner.poll() is None:
            os.kill(planner.pid, signal.SIGKILL)
            planner.wait(timeout=2)
        self.fault_fired = False
        return WorkerTerminal(
            ok=False,
            error="s06 planner_timeout did not fire",
            stop_reason="planner_timeout_missed",
            executor_kind="fault-injected",
            fault_type="planner_timeout",
        )


def wrap_from_env(executor: WorkerExecutor, *, role: str) -> WorkerExecutor:
    """Wrap planner/worker executors when VERDICT_S06_FAULT is set."""
    fault = os.environ.get(FAULT_ENV) or ""
    if role == "worker" and fault == "worker_crash":
        return S06LabeledExecutor(executor, "worker_crash")
    if role == "planner" and fault == "planner_timeout":
        return S06LabeledExecutor(executor, "planner_timeout")
    return executor
