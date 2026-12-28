"""Executor wrapper that injects one labeled S06 fault on the first call."""

from __future__ import annotations

import asyncio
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
from verdict.orchestration.s06_faults import PLANNER_TIMEOUT_SECONDS, S06FaultError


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
                return WorkerTerminal(
                    ok=False,
                    error="s06 worker_crash",
                    stop_reason="worker_crash",
                    executor_kind="fault-injected",
                    fault_type="worker_crash",
                )
            try:
                return await asyncio.wait_for(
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
                    ),
                    timeout=self.planner_timeout_seconds,
                )
            except TimeoutError:
                return WorkerTerminal(
                    ok=False,
                    error="s06 planner_timeout",
                    stop_reason="planner_timeout",
                    executor_kind="fault-injected",
                    fault_type="planner_timeout",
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
