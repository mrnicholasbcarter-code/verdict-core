"""#1566: a run that hits its deadline checkpoints each in-flight node's owned files.

The checkpoint is a local commit on the node's own branch inside the run's
worktree. It is never pushed or merged, and delivery still refuses a BLOCKED run.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.test_orch_salvage import NOW, Events, Selector, SimpleClassifier
from verdict.orchestration.contracts import WorkerTerminal, WorkGraph, WorkNode
from verdict.orchestration.deliver import (
    DeliverReason,
    DeliverRefusal,
    DeliverRequest,
    plan_delivery,
)
from verdict.orchestration.executors import ScriptedExecutor
from verdict.orchestration.receipt import EventLog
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
    (root / ".gitignore").write_text("build/\n")
    (root / "old.txt").write_text("old\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _node(nid: str = "a", *owned: str, verify: str = "") -> WorkNode:
    return WorkNode(
        nid,
        f"write {nid}",
        owned_files=owned or (f"{nid}.txt",),
        verification_command=("sh", "-c", verify or f"test -f {nid}.txt"),
    )


def _node_branch(repo: Path, nid: str = "a") -> str:
    """The in-flight node's branch: ``verdict/run-<run>/<nid>-a1``. Empty if absent."""
    names = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/verdict/").split()
    return next((n for n in names if n.endswith(f"/{nid}-a1")), "")


def _files(repo: Path, nid: str = "a") -> list[str]:
    return _git(repo, "show", "--name-only", "--format=", _node_branch(repo, nid)).splitlines()


# Writes a node's files. Returning a terminal ends the worker with it instead of hanging.
Write = Callable[[str, Path], WorkerTerminal | None]


def _write_own(nid: str, cwd: Path) -> None:
    (cwd / f"{nid}.txt").write_text("partial work\n")


def _deadline_run(
    repo: Path, *, nodes: tuple[WorkNode, ...] = (), write: Write = _write_own, events: Any = None
) -> tuple[Any, Any, Path]:
    """Each node writes its files, then hangs until the run deadline cancels it.

    The deadline fires only once every node has written, so the test does not race
    the wall clock however slowly the nodes are dispatched on a loaded machine.
    """
    run_dir = repo.parent / "run"
    graph_nodes = nodes or (_node(),)
    written: set[str] = set()
    runtime: DagRuntime

    async def script(prompt: str, route: str, cwd: Path) -> Any:
        nid = cwd.name.rsplit("-a", 1)[0]  # the worktree is <node>-a<attempt>
        terminal = write(nid, cwd)
        written.add(nid)
        if len(written) == len(graph_nodes):
            runtime.policy = replace(runtime.policy, run_deadline_seconds=0.0)
        if terminal is not None:
            return terminal  # the deadline then lands in the phase after the worker
        await asyncio.sleep(30)  # outlives the run deadline; the runtime cancels it
        raise AssertionError("the deadline should have cancelled this node")

    log = events if events is not None else Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=WorkGraph("g", graph_nodes),
        selector=Selector(["r1/m1"]),
        executor=ScriptedExecutor(script),
        classifier=SimpleClassifier(),
        events=log,
        prompt_for=lambda n, cwd, **kw: f"{n.node_id}: {n.objective}",
        reviewer=None,
        policy=RuntimePolicy(require_review=False, run_repo_gates=False, run_deadline_seconds=60),
        now=lambda: NOW,
    )
    result = asyncio.run(runtime.run())
    return result, log, run_dir


def test_deadline_checkpoints_owned_file_on_node_branch(repo: Path) -> None:
    result, _events, _ = _deadline_run(repo)
    assert result.reason == "run deadline exceeded"
    branch = _node_branch(repo)
    assert branch, "the in-flight node's branch must still exist"
    assert _git(repo, "show", f"{branch}:a.txt") == "partial work"


def test_deadline_checkpoint_commits_owned_files_only(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        (cwd / "stray.txt").write_text("not mine\n")

    _deadline_run(repo, write=write)
    files = _files(repo)
    assert "a.txt" in files
    assert "stray.txt" not in files, "an unowned file must not enter the checkpoint"


def test_deadline_records_checkpoint_sha_in_event_log(repo: Path) -> None:
    _, events, _ = _deadline_run(repo)
    rows = events.of("checkpoint", "a")
    assert len(rows) == 1, rows
    assert rows[0]["sha"] == _git(repo, "rev-parse", _node_branch(repo))
    assert rows[0]["files"] == ["a.txt"] and rows[0]["file_count"] == 1
    assert rows[0]["error"] == ""


def test_an_owned_ignored_file_is_checkpointed_with_the_rest(repo: Path) -> None:
    # changed_files force-adds an owned ignored file; the checkpoint must keep it, and a
    # refused re-add must not lose the node's other files with it.
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        (cwd / "build").mkdir()
        (cwd / "build" / "out.txt").write_text("generated\n")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "a.txt", "build/out.txt"),), write=write)
    assert sorted(_files(repo)) == ["a.txt", "build/out.txt"]
    assert events.of("checkpoint", "a")[0]["error"] == ""


def test_every_in_flight_node_gets_its_own_checkpoint(repo: Path) -> None:
    _, events, _ = _deadline_run(repo, nodes=(_node("a"), _node("b")))
    for nid in ("a", "b"):
        assert _files(repo, nid) == [f"{nid}.txt"]
        [row] = events.of("checkpoint", nid)
        assert row["sha"] == _git(repo, "rev-parse", _node_branch(repo, nid))


def test_a_failed_checkpoint_is_recorded_and_the_run_stays_blocked(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        gitdir = Path((cwd / ".git").read_text().split(":", 1)[1].strip())
        (gitdir / "index.lock").write_text("")  # every git write in the worktree now fails

    result, events, _ = _deadline_run(repo, write=write)
    assert result.reason == "run deadline exceeded"
    [row] = events.of("checkpoint", "a")
    assert row["sha"] == "" and row["error"].startswith("OrchestrationError")


def test_the_checkpointed_deadline_run_is_still_refused_by_delivery(repo: Path) -> None:
    run_dir = repo.parent / "run"
    run_dir.mkdir()
    _deadline_run(repo, events=EventLog(run_dir / "events.jsonl"))
    events = EventLog(run_dir / "events.jsonl", repair=False).read()
    assert any(e.type == "checkpoint" and e.data.get("sha") for e in events)
    decision = plan_delivery(
        DeliverRequest(run_dir=run_dir, issue_number=1566, issue_title="checkpoint")
    )
    assert isinstance(decision, DeliverRefusal)
    assert decision.code is DeliverReason.RUN_NOT_COMPLETE


def _done(nid: str, cwd: Path) -> WorkerTerminal:
    _write_own(nid, cwd)
    return WorkerTerminal(ok=True, output="RESULT: DONE", model="r1/m1")


def test_a_node_cancelled_after_its_worker_returned_keeps_its_work(repo: Path) -> None:
    # The worker finished; the deadline cancels the node while its verification hangs.
    # The checkout must survive the unwinding so the checkpoint can commit it.
    node = _node("a", verify="sleep 30")
    result, events, _ = _deadline_run(repo, nodes=(node,), write=_done)
    assert result.reason == "run deadline exceeded"
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["sha"] == _git(repo, "rev-parse", _node_branch(repo))
    assert _git(repo, "show", f"{_node_branch(repo)}:a.txt") == "partial work"


def test_a_worker_committed_deletion_does_not_lose_the_checkpoint(repo: Path) -> None:
    # The owned old.txt is deleted in the worker's own commit, so it differs from the
    # node base but is absent from the branch head and the disk.
    def write(nid: str, cwd: Path) -> None:
        _git(cwd, "rm", "-q", "old.txt")
        _git(cwd, "commit", "-qm", "worker removes old.txt")
        _write_own(nid, cwd)

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "a.txt", "old.txt"),), write=write)
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["worker_committed"] is True
    branch = _node_branch(repo)
    assert row["sha"] == _git(repo, "rev-parse", branch)
    assert _git(repo, "show", f"{branch}:a.txt") == "partial work"
    assert "old.txt" not in _git(repo, "ls-tree", "--name-only", branch).split()


def test_a_worker_commit_with_nothing_left_is_recorded_as_the_checkpoint(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        _git(cwd, "add", "a.txt")
        _git(cwd, "commit", "-qm", "worker commits a.txt")

    _, events, _ = _deadline_run(repo, write=write)
    [row] = events.of("checkpoint", "a")
    branch = _node_branch(repo)
    assert row["sha"] == _git(repo, "rev-parse", branch) and row["worker_committed"] is True
    assert _git(repo, "log", "-1", "--format=%s", branch) == "worker commits a.txt"


def test_a_non_ascii_owned_path_is_checkpointed(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        (cwd / "résumé.txt").write_text("partial work\n")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "résumé.txt"),), write=write)
    [row] = events.of("checkpoint", "a")
    assert row["files"] == ["résumé.txt"] and row["error"] == ""
    assert _git(repo, "show", f"{_node_branch(repo)}:résumé.txt") == "partial work"
