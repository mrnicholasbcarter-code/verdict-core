"""#1566: a run that hits its deadline checkpoints each in-flight node's owned files.

The checkpoint is a local commit on the node's own branch inside the run's
worktree. It is never pushed or merged, and delivery still refuses a BLOCKED run.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_orch_salvage import NOW, Events, Selector, SimpleClassifier
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.executors import ScriptedExecutor
from verdict.orchestration.runtime import DagRuntime, RuntimePolicy


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "README.md").write_text("x\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _node(nid: str = "a") -> WorkNode:
    return WorkNode(
        nid,
        f"write {nid}",
        owned_files=(f"{nid}.txt",),
        verification_command=("sh", "-c", f"test -f {nid}.txt"),
    )


def _node_branch(repo: Path) -> str:
    """The in-flight node's branch: ``verdict/run-<run>/a-a1``. Empty if absent."""
    names = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/verdict/").split()
    return next((n for n in names if n.endswith("/a-a1")), "")


def _deadline_run(repo: Path, *, unowned: bool = False) -> tuple[Any, Events, Path]:
    """Node writes its owned file (and optionally an unowned one), then hangs past the deadline."""
    run_dir = repo.parent / "run"

    async def script(prompt: str, route: str, cwd: Path) -> Any:
        (cwd / "a.txt").write_text("partial work\n")
        if unowned:
            (cwd / "stray.txt").write_text("not mine\n")
        await asyncio.sleep(30)  # outlives the run deadline; the runtime cancels it
        raise AssertionError("the deadline should have cancelled this node")

    events = Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=WorkGraph("g", (_node(),)),
        selector=Selector(["r1/m1"]),
        executor=ScriptedExecutor(script),
        classifier=SimpleClassifier(),
        events=events,
        prompt_for=lambda n, cwd, **kw: f"{n.node_id}: {n.objective}",
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False, run_deadline_seconds=0.5),
        now=lambda: NOW,
    )
    result = asyncio.run(runtime.run())
    return result, events, run_dir


def test_deadline_checkpoints_owned_file_on_node_branch(repo: Path) -> None:
    result, _events, _ = _deadline_run(repo)
    assert result.reason == "run deadline exceeded"
    branch = _node_branch(repo)
    assert branch, "the in-flight node's branch must still exist"
    assert _git(repo, "show", f"{branch}:a.txt") == "partial work"


def test_deadline_checkpoint_commits_owned_files_only(repo: Path) -> None:
    _deadline_run(repo, unowned=True)
    branch = _node_branch(repo)
    files = _git(repo, "show", "--name-only", "--format=", branch).splitlines()
    assert "a.txt" in files
    assert "stray.txt" not in files, "an unowned file must not enter the checkpoint"


def test_deadline_records_checkpoint_sha_in_event_log(repo: Path) -> None:
    _, events, _ = _deadline_run(repo)
    rows = events.of("checkpoint", "a")
    assert len(rows) == 1, rows
    assert rows[0]["sha"] == _git(repo, "rev-parse", _node_branch(repo))


def test_blocked_deadline_run_is_still_refused_by_delivery(repo: Path) -> None:
    from tests.test_deliver_gate import _make_run, _request
    from verdict.orchestration.deliver import DeliverReason, DeliverRefusal, plan_delivery

    run_dir = _make_run(repo.parent, outcome="BLOCKED")
    decision = plan_delivery(_request(run_dir))
    assert isinstance(decision, DeliverRefusal)
    assert decision.code is DeliverReason.RUN_NOT_COMPLETE
