"""run_golden_path restores lifecycle node checkpoints before dispatch."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import (
    CapacityClass,
    EligibilityStage,
    FailureClassification,
    ReviewResult,
    RouteVerdict,
    TaskRequirements,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.run import run_golden_path
from verdict.orchestration.runtime import NodeRun
from verdict.story_lifecycle.checkpoint import CheckpointUnrestorableError


class _Sel:
    def evaluate(self, r: TaskRequirements, *, now: datetime) -> tuple[RouteVerdict, ...]:
        return ()

    def select(
        self, r: TaskRequirements, *, now: datetime
    ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
        v = RouteVerdict(
            "cc/x", "cc", EligibilityStage.SELECTED, None, "ok", CapacityClass.SUBSCRIPTION, rank=0
        )
        if "cc/x" in r.exclude_routes:
            return None, (v,)
        return v, (v,)

    def record_failure(self, route_id: str, f: FailureClassification, *, now: datetime) -> None: ...

    def record_success(self, route_id: str, *, now: datetime) -> None: ...


class _Exec:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        node_id = next(
            line.split(":", 1)[1].strip()
            for line in prompt.splitlines()
            if line.startswith("NODE:")
        )
        self.calls.append(f"{node_id}:{route_id}")
        (cwd / f"{node_id}.txt").write_text(f"{node_id}\n")
        return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop")


class _Classifier:
    def classify(self, t: WorkerTerminal, *, now: datetime) -> FailureClassification:
        return FailureClassification("unknown", "REROUTE", 1, "route")


class _Reviewer:
    async def review(self, **kwargs: Any) -> ReviewResult:
        return ReviewResult("PASS", "fake", "cx/rev")


def _repo(path: Path) -> None:
    path.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)
    (path / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)


async def test_golden_path_restores_excluded_routes_before_dispatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _repo(repo)
    graph = WorkGraph(
        "g", (WorkNode("a", "write a", owned_files=("a.txt",), verification_command=("true",)),)
    )
    seen: list[set[str]] = []

    def restore(nodes: dict[str, NodeRun], ids: set[str], supervisor: Any) -> dict[str, int]:
        nodes["a"].excluded_routes.add("cc/x")
        ids.add("ctrl-1")
        supervisor.restart_count = 2
        supervisor.deadline = 1_900_000_000.0
        seen.append(set(nodes["a"].excluded_routes))
        return {"execute": 1}

    saved: list[int] = []

    def save(nodes: dict[str, NodeRun], ids: set[str], supervisor: Any, counters: Any) -> None:
        saved.append(nodes["a"].attempt)
        assert "ctrl-1" in ids
        assert supervisor.restart_count == 2

    executor = _Exec()
    result = await run_golden_path(
        "g",
        repo=repo,
        runs_root=tmp_path / "runs",
        selector=_Sel(),
        executor=executor,
        classifier=_Classifier(),
        reviewer=_Reviewer(),
        graph=graph,
        run_id="r1",
        checkpoint_restore=restore,
        checkpoint_save=save,
    )
    assert seen == [{"cc/x"}]
    assert saved
    assert executor.calls == []
    assert result.outcome != "COMPLETE"


async def test_golden_path_unrestorable_checkpoint_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _repo(repo)
    graph = WorkGraph(
        "g", (WorkNode("a", "write a", owned_files=("a.txt",), verification_command=("true",)),)
    )

    def restore(nodes: dict[str, NodeRun], ids: set[str], supervisor: Any) -> dict[str, int]:
        raise CheckpointUnrestorableError()

    executor = _Exec()
    result = await run_golden_path(
        "g",
        repo=repo,
        runs_root=tmp_path / "runs",
        selector=_Sel(),
        executor=executor,
        classifier=_Classifier(),
        reviewer=_Reviewer(),
        graph=graph,
        run_id="r1",
        checkpoint_restore=restore,
    )
    assert result.outcome == "BLOCKED"
    assert result.reason == "checkpoint_unrestorable"
    assert executor.calls == []
