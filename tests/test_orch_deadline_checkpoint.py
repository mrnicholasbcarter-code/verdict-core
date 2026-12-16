"""#1566: a run that hits its deadline checkpoints each in-flight node's owned files.

The checkpoint is a local commit on the node's own branch inside the run's
worktree. It is never pushed or merged, and delivery still refuses a BLOCKED run.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from collections.abc import Callable, Sequence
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
from verdict.orchestration.runtime import DagRuntime, RuntimePolicy, subprocess_runner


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


def _node(
    nid: str = "a", *owned: str, verify: str = "", depends_on: tuple[str, ...] = ()
) -> WorkNode:
    return WorkNode(
        nid,
        f"write {nid}",
        owned_files=owned or (f"{nid}.txt",),
        verification_command=("sh", "-c", verify or f"test -f {nid}.txt"),
        depends_on=depends_on,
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
    repo: Path,
    *,
    nodes: tuple[WorkNode, ...] = (),
    write: Write = _write_own,
    events: Any = None,
    runner: Any = subprocess_runner,
    on_cancel: Callable[[str, Path], None] | None = None,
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
        try:
            await asyncio.sleep(30)  # outlives the run deadline; the runtime cancels it
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel(nid, cwd)
            raise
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
        runner=runner,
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
    async def failing_commit(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if "commit" in argv and any(str(a).startswith("checkpoint ") for a in argv):
            return 1, "simulated commit failure"
        return await subprocess_runner(argv, cwd, timeout)

    result, events, _ = _deadline_run(repo, runner=failing_commit)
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


def _gitdir(cwd: Path) -> Path:
    return Path((cwd / ".git").read_text().split(":", 1)[1].strip())


def test_a_stale_index_lock_from_a_killed_git_does_not_fail_the_checkpoint(repo: Path) -> None:
    # A git process the cancel killed leaves index.lock behind in the checkout.
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        (_gitdir(cwd) / "index.lock").write_text("")

    _, events, _ = _deadline_run(repo, write=write)
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["stale_index_lock_removed"] is True
    assert _git(repo, "show", f"{_node_branch(repo)}:a.txt") == "partial work"


def test_an_uncommitted_rename_keeps_both_halves(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        (cwd / "old.txt").rename(cwd / "a.txt")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "a.txt", "old.txt"),), write=write)
    [row] = events.of("checkpoint", "a")
    assert sorted(row["files"]) == ["a.txt", "old.txt"]
    assert "old.txt" not in _git(repo, "ls-tree", "--name-only", _node_branch(repo)).split()


def test_an_owned_path_git_would_quote_is_checkpointed(repo: Path) -> None:
    name = 'q"uote\tab.txt'  # git C-quotes a double quote and a tab even with quotepath off

    def write(nid: str, cwd: Path) -> None:
        (cwd / name).write_text("partial work\n")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", name),), write=write)
    [row] = events.of("checkpoint", "a")
    assert row["files"] == [name] and row["error"] == ""


def test_a_node_with_two_dependencies_is_not_marked_worker_committed(repo: Path) -> None:
    # c starts on a merge of a and b. Rebuilding that merge at the deadline, a second
    # later, gives another SHA, which must not read as a commit by the worker.
    def write(nid: str, cwd: Path) -> WorkerTerminal | None:
        if nid != "c":
            return _done(nid, cwd)
        time.sleep(1.1)  # the merge commit's timestamp moves on
        _write_own(nid, cwd)
        return None

    nodes = (_node("a"), _node("b"), _node("c", depends_on=("a", "b")))
    _, events, _ = _deadline_run(repo, nodes=nodes, write=write)
    [row] = events.of("checkpoint", "c")
    assert row["error"] == "" and row["worker_committed"] is False
    assert _files(repo, "c") == ["c.txt"]


def test_a_deadline_during_salvage_of_a_failed_attempt_keeps_its_work(repo: Path) -> None:
    # The worker fails, and the deadline cancels the node while the failure path is
    # listing the files to salvage. The checkout must survive for the checkpoint.
    held = False

    async def slow_first_listing(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str]:
        nonlocal held
        if "--name-only" in argv and not held:
            held = True
            await asyncio.sleep(5)  # the run loop's deadline check cancels this
        return await subprocess_runner(argv, cwd, timeout)

    def write(nid: str, cwd: Path) -> WorkerTerminal:
        _write_own(nid, cwd)
        return WorkerTerminal(ok=False, model="r1/m1", error="worker failed")

    _, events, _ = _deadline_run(repo, write=write, runner=slow_first_listing)
    assert held, "the failure path never listed files"
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and _files(repo) == ["a.txt"]


def test_a_quarantined_checkout_is_never_checkpointed(repo: Path) -> None:
    # ADR-056 (#1452): a checkout marked <worktree>.containment may still have a live
    # worker, so the checkpoint must not stage, commit or clear a lock in it.
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        (_gitdir(cwd) / "index.lock").write_text("")
        Path(f"{cwd}.containment").write_text("")

    result, events, run_dir = _deadline_run(repo, write=write)
    assert result.reason == "run deadline exceeded"
    assert events.of("checkpoint", "a") == []
    assert len(events.of("acp_worker_quarantined", "a")) == 1  # the kept checkout is recorded
    assert (_gitdir(run_dir / "worktrees" / "a-a1") / "index.lock").exists()
    (_gitdir(run_dir / "worktrees" / "a-a1") / "index.lock").unlink()
    assert _git(repo, "rev-parse", _node_branch(repo)) == _git(repo, "rev-parse", "main")
    wt = run_dir / "worktrees" / "a-a1"
    assert _git(wt, "status", "--porcelain") == "?? a.txt"


def test_a_lock_newer_than_the_deadline_is_left_and_the_failure_recorded(repo: Path) -> None:
    # A lock dated after the deadline may belong to a process that is still running.
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        lock = _gitdir(cwd) / "index.lock"
        lock.write_text("")
        later = time.time() + 3600
        os.utime(lock, (later, later))

    _, events, run_dir = _deadline_run(repo, write=write)
    [row] = events.of("checkpoint", "a")
    assert row["sha"] == "" and "index.lock" in row["error"]
    assert row["stale_index_lock_removed"] is False
    assert (_gitdir(run_dir / "worktrees" / "a-a1") / "index.lock").exists()


def test_a_removed_stale_lock_is_recorded_even_with_nothing_to_save(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        (_gitdir(cwd) / "index.lock").write_text("")

    _, events, _ = _deadline_run(repo, write=write)
    [row] = events.of("checkpoint", "a")
    assert row["stale_index_lock_removed"] is True and row["sha"] == "" and row["error"] == ""


def test_a_change_list_longer_than_the_git_output_limit_is_checkpointed_whole(repo: Path) -> None:
    # The git runner keeps only the last 4000 characters, so a long list is cut.
    names = [f"many/{'n' * 60}{i:03d}.txt" for i in range(100)]

    def write(nid: str, cwd: Path) -> None:
        (cwd / "many").mkdir()
        for name in names:
            (cwd / name).write_text("partial work\n")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "many"),), write=write)
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["evidence_truncated"] is True
    tree = _git(repo, "ls-tree", "-r", "--name-only", _node_branch(repo), "many").splitlines()
    assert sorted(tree) == names


def test_a_lock_left_by_a_git_the_cancel_killed_is_removed(repo: Path) -> None:
    # The cancel lands after the deadline instant, so a git it kills may have taken
    # index.lock after that instant. Its lock is still stale once every task has ended.
    def take_lock(nid: str, cwd: Path) -> None:
        time.sleep(0.05)
        (_gitdir(cwd) / "index.lock").write_text("")

    _, events, _ = _deadline_run(repo, on_cancel=take_lock)
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["stale_index_lock_removed"] is True
    assert _git(repo, "show", f"{_node_branch(repo)}:a.txt") == "partial work"


def test_a_list_cut_exactly_at_an_entry_boundary_is_still_counted_whole(repo: Path) -> None:
    # 48 names of 92 characters, each followed by a NUL: 4464 characters, so the
    # runner's last 4000 start right on a NUL and hold 43 whole names.
    names = [f"many/{'n' * 80}{i:03d}.txt" for i in range(48)]

    def write(nid: str, cwd: Path) -> None:
        (cwd / "many").mkdir()
        for name in names:
            (cwd / name).write_text("partial work\n")

    _, events, _ = _deadline_run(repo, nodes=(_node("a", "many"),), write=write)
    [row] = events.of("checkpoint", "a")
    assert row["error"] == "" and row["file_count"] == 48
    assert row["evidence_truncated"] is True
    assert set(row["files"]) <= set(names)


def test_unowned_churn_does_not_push_the_owned_files_out_of_the_event(repo: Path) -> None:
    def write(nid: str, cwd: Path) -> None:
        _write_own(nid, cwd)
        (cwd / "junk").mkdir()
        for i in range(200):
            (cwd / "junk" / f"{'j' * 40}{i:03d}.txt").write_text("noise\n")

    _, events, _ = _deadline_run(repo, write=write)
    [row] = events.of("checkpoint", "a")
    assert row["files"] == ["a.txt"] and row["file_count"] == 1
    assert row["evidence_truncated"] is False
    assert _files(repo) == ["a.txt"]
