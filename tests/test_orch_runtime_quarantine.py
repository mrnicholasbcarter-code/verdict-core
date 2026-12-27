"""ADR-056 merge 1: the runtime honours a hand-made ``<worktree>.containment`` marker.

Nothing in production writes the marker yet; every test here creates it by hand.
"""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_orch_session_ledger_outcomes import (
    LEDGER_ENV,
    NOW,
    Classifier,
    Events,
    Reviewer,
    Selector,
    node,
)
from verdict.orchestration.contracts import (
    FailureClassification,
    NodeKind,
    NodeState,
    OrchestrationError,
    RunOutcome,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.runtime import CheckoutQuarantined, DagRuntime, Git, RuntimePolicy
from verdict.orchestration.session_evidence import SessionLedger


def mark(worktree: Path) -> Path:
    marker = Path(f"{worktree}.containment")
    marker.write_text('{"v": 1, "phase": "launched"}')
    return marker


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "README.md").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)
    return root


@pytest.fixture(autouse=True)
def ledger_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "session-evidence.jsonl"
    monkeypatch.setenv(LEDGER_ENV, str(path))
    return path


class Recorder:
    """Git runner that records argv and never touches disk."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        self.calls.append(tuple(argv))
        return 1, "refused"


def _marked_dir(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "keep.txt").write_text("work")
    mark(wt)
    return wt


# ------------------------------------------------------------------ Git (1.1, 1.2)


async def test_remove_worktree_leaves_a_marked_worktree(tmp_path: Path) -> None:
    runner = Recorder()
    wt = _marked_dir(tmp_path)
    assert await Git(tmp_path, runner).remove_worktree(wt) is False
    assert (wt / "keep.txt").read_text() == "work"
    assert runner.calls == []


async def test_remove_unlocked_runs_no_git_and_no_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Recorder()
    wt = _marked_dir(tmp_path)
    monkeypatch.setattr("shutil.rmtree", lambda *a, **k: pytest.fail("rmtree on marked tree"))
    assert await Git(tmp_path, runner)._remove_worktree_unlocked(wt) is False
    assert runner.calls == []
    assert wt.exists()


async def test_add_worktree_refuses_a_marked_path_before_git_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Recorder()
    wt = _marked_dir(tmp_path)
    monkeypatch.setattr("shutil.rmtree", lambda *a, **k: pytest.fail("rmtree on marked tree"))
    with pytest.raises(CheckoutQuarantined):
        await Git(tmp_path, runner).add_worktree(wt, "b", "HEAD")
    assert runner.calls == []
    assert (wt / "keep.txt").read_text() == "work"


def test_checkout_quarantined_is_not_an_orchestration_error() -> None:
    from verdict.orchestration.contracts import OrchestrationError

    assert not issubclass(CheckoutQuarantined, OrchestrationError)


async def test_unmarked_worktree_is_still_removed(repo: Path, tmp_path: Path) -> None:
    git = Git(repo)
    wt = tmp_path / "plain"
    await git.add_worktree(wt, "plain", "HEAD")
    assert await git.remove_worktree(wt) is True
    assert not wt.exists()


# ------------------------------------------------------------------ runtime (1.1, 1.3, 1.5)


class MarkingExecutor:
    """Writes owned output, drops the marker, returns ``terminal_output``."""

    def __init__(self, output: str = "RESULT: DONE", marked: bool = True) -> None:
        self.output = output
        self.marked = marked
        self.calls = 0

    async def run(self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float):
        self.calls += 1
        nid = prompt.split(":", 1)[0]
        (cwd / f"{nid}.txt").write_text("ok")
        if self.marked and self.calls == 1:
            mark(cwd)
        return WorkerTerminal(ok=True, output=self.output, model=route_id)


def make(repo: Path, run_dir: Path, graph: WorkGraph, executor: Any, **policy: Any):
    events = Events()
    rt = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=graph,
        selector=Selector(["cc/s"]),
        executor=executor,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(**policy),
        now=lambda: NOW,
    )
    return rt, events


@pytest.mark.parametrize("output", ["RESULT: DONE", "RESULT: BLOCKED cannot proceed"])
async def test_ok_terminal_with_marker_publishes_nothing(
    repo: Path, tmp_path: Path, ledger_env: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    calls: list[Path] = []
    real = Git.commit_all

    async def spy(self: Git, cwd: Path, message: str) -> str:
        calls.append(cwd)
        return await real(self, cwd, message)

    monkeypatch.setattr(Git, "commit_all", spy)
    run_dir = tmp_path / "run"
    rt, events = make(
        repo,
        run_dir,
        WorkGraph("g", (node("a"),)),
        MarkingExecutor(output),
        max_attempts_per_node=1,
    )
    await rt.run()
    first = run_dir / "worktrees" / "a-a1"
    assert first.exists() and Path(f"{first}.containment").exists()
    assert first not in calls
    cats = [r["category"] for r in events.of("failure", "a")]
    assert cats[0] == "containment_unverified"
    assert rt.nodes["a"].history[0]["outcome"] == "containment_unverified"
    assert not [r for r in events.of("integrate") if first.name in str(r)]
    assert len(events.of("acp_worker_quarantined", "a")) == 1
    # 1.5: the quarantine never reaches the SessionLedger. The ledger only knows its fixed
    # failure classes (a containment failure would land as wrong_result), so nothing at all
    # may be written: this run has one node and one attempt.
    assert list(SessionLedger(ledger_env).load()) == []


async def test_salvage_is_not_taken_from_a_marked_worktree(repo: Path, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor())
    run = rt.nodes["a"]
    run.attempt = 2
    run.route_id = "cc/s"
    salvage = run_dir / "salvage" / "a"
    salvage.mkdir(parents=True)
    (salvage / "earlier").write_text("attempt-1")
    wt = run_dir / "worktrees" / "a-a2"
    await rt.git.add_worktree(wt, "b2", "HEAD")
    (wt / "a.txt").write_text("partial")
    mark(wt)
    run.state = NodeState.RUNNING
    terminal = WorkerTerminal(ok=False, error="timeout", model="cc/s")
    await rt._fail(run, terminal, run.failures, wt)
    assert (salvage / "earlier").read_text() == "attempt-1"
    assert not (salvage / "a.txt").exists()
    assert (wt / "a.txt").exists()


@pytest.mark.parametrize("category", ["containment_unavailable", "containment_unverified"])
async def test_fail_with_containment_category_leaves_ledger_unchanged(
    repo: Path, tmp_path: Path, ledger_env: Path, category: str
) -> None:
    rt, _ = make(repo, tmp_path / "run", WorkGraph("g", (node("a"),)), MarkingExecutor())
    rt.classifier = type(
        "C",
        (),
        {
            "classify": lambda self, t, now: FailureClassification(
                category, "BLOCK", 0, "none", t.error
            )
        },
    )()
    run = rt.nodes["a"]
    run.attempt, run.route_id, run.state = 1, "cc/s", NodeState.RUNNING
    await rt._fail(
        run,
        WorkerTerminal(ok=False, error=f"{category}: x", model="cc/s"),
        run.failures,
        tmp_path / "none",
    )
    assert list(SessionLedger(ledger_env).load()) == []


async def test_ordinary_fail_still_writes_wrong_result(
    repo: Path, tmp_path: Path, ledger_env: Path
) -> None:
    rt, _ = make(repo, tmp_path / "run", WorkGraph("g", (node("a"),)), MarkingExecutor())
    run = rt.nodes["a"]
    run.attempt, run.route_id, run.state = 1, "cc/s", NodeState.RUNNING
    await rt._fail(
        run,
        WorkerTerminal(ok=False, error="verification_failed: x", model="cc/s"),
        run.failures,
        tmp_path / "none",
    )
    assert [i.failure_class for i in SessionLedger(ledger_env).load()] == ["wrong_result"]


def test_quarantine_event_emitted_once_per_node_attempt(repo: Path, tmp_path: Path) -> None:
    rt, events = make(repo, tmp_path / "run", WorkGraph("g", (node("a"),)), MarkingExecutor())
    run = rt.nodes["a"]
    run.attempt = 1
    rt._emit_quarantined(run, tmp_path / "wt")
    rt._emit_quarantined(run, tmp_path / "wt")
    run.attempt = 2
    rt._emit_quarantined(run, tmp_path / "wt")
    assert [r["attempt"] for r in events.of("acp_worker_quarantined")] == [1, 2]


class BlockingExecutor:
    """Leaves uncommitted work in the checkout, drops the marker, then blocks."""

    def __init__(self, marked: bool) -> None:
        self.marked = marked
        self.entered = asyncio.Event()

    async def run(self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float):
        (cwd / "a.txt").write_text("partial")
        if self.marked:
            mark(cwd)
        self.entered.set()
        await asyncio.Event().wait()


def _git_state(repo: Path, wt: Path) -> tuple[str, ...]:
    """Every ref (branches and refs/stash), and the checkout's HEAD, index and status."""

    def git(cwd: Path, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
        return done.stdout

    return (
        git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        git(wt, "rev-parse", "HEAD"),
        git(wt, "ls-files", "--stage"),
        git(wt, "status", "--porcelain=v1", "--untracked-files=all"),
    )


async def test_cancel_during_executor_touches_nothing_in_a_marked_worktree(
    repo: Path, tmp_path: Path
) -> None:
    """A cancel while the executor runs leaves a marked checkout exactly as the worker left it.

    Nothing runs on this path today, with or without a marker, so the test guards what is
    added to it later: a cancel-time checkpoint or cleanup that ignores the marker (a commit,
    an add, a stash, a ref update or a removal) fails it. The present-and-absent pair runs
    on the path that does remove a checkout, in the test below.
    """
    ex = BlockingExecutor(marked=True)
    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), ex)
    run = rt.nodes["a"]
    run.attempt, run.route_id = 1, "cc/s"
    rt._base_sha = await rt.git.head()
    wt = run_dir / "worktrees" / "a-a1"
    from tests.helpers.preflight import qualified_context

    stream = qualified_context(rt.executor, route_id="cc/s", node_id="a")
    stream.__enter__()
    task = asyncio.create_task(rt._attempt(run, run.failures))
    await asyncio.wait_for(ex.entered.wait(), 10)
    before = _git_state(repo, wt)
    assert "?? a.txt" in before[3]  # the worker left uncommitted work behind
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        stream.__exit__(None, None, None)
    assert wt.exists() and Path(f"{wt}.containment").exists()
    assert (wt / "a.txt").read_text() == "partial"
    assert _git_state(repo, wt) == before


@pytest.mark.parametrize("marked", [True, False])
async def test_cancel_after_the_executor_returns_keeps_only_marked_worktree(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """A cancellation that unwinds through _attempt's outer finally (the path the guard
    protects) keeps a marked checkout and still removes an unmarked one."""
    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor(marked=marked))
    run = rt.nodes["a"]
    run.attempt, run.route_id = 1, "cc/s"
    rt._base_sha = await rt.git.head()

    def cancelled(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(rt, "_save_attempt", cancelled)
    from tests.helpers.preflight import qualified_context

    with (
        qualified_context(rt.executor, route_id="cc/s", node_id="a"),
        pytest.raises(asyncio.CancelledError),
    ):
        await rt._attempt(run, run.failures)
    assert (run_dir / "worktrees" / "a-a1").exists() is marked


async def test_a_marker_that_cannot_be_checked_counts_as_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Recorder()
    dangling = tmp_path / "dangling"
    dangling.mkdir()
    Path(f"{dangling}.containment").symlink_to(tmp_path / "gone")
    assert await Git(tmp_path, runner).remove_worktree(dangling) is False
    assert dangling.exists()

    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    real_lstat = os.lstat

    def denied(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if str(path).endswith(".containment"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", denied)
    assert await Git(tmp_path, runner).remove_worktree(unreadable) is False
    assert unreadable.exists()
    assert runner.calls == []


async def test_a_marker_name_too_long_for_the_filesystem_counts_as_absent(tmp_path: Path) -> None:
    """Node ids have no length limit. A worktree name that fits the filesystem while its
    marker name does not cannot carry a marker, so it must not read as quarantined."""
    runner = Recorder()
    name_max = os.pathconf(tmp_path, "PC_NAME_MAX")
    wt = tmp_path / ("n" * (name_max - 3) + "-a1")
    wt.mkdir()
    with pytest.raises(OSError) as too_long:
        os.lstat(f"{wt}.containment")
    assert too_long.value.errno == errno.ENAMETOOLONG
    assert await Git(tmp_path, runner).remove_worktree(wt) is True
    assert runner.calls[0][:4] == ("git", "worktree", "remove", "--force")


# ------------------------------------------------------------------ callers (1.4)


async def test_attempt_add_on_marked_path_blocks_node_cleanly(repo: Path, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    wt = run_dir / "worktrees" / "a-a1"
    wt.mkdir(parents=True)
    mark(wt)
    rt, events = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor(marked=False))
    await rt.run()
    assert rt.nodes["a"].state is NodeState.BLOCKED
    assert rt.nodes["a"].reason.startswith("quarantined:")
    assert wt.exists()
    # The driver stopped before its dispatch block: its route slot is freed, not leaked.
    assert rt.route_load("cc/s") == 0
    assert [r["worktree"] for r in events.of("acp_worker_quarantined", "a")] == [str(wt)]
    failures = [(r["category"], r["action"]) for r in events.of("failure", "a")]
    assert failures == [("containment_unverified", "BLOCK")]


async def test_post_commit_removal_of_marked_worktree_fails_node(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Git.commit_all

    async def commit_then_mark(self: Git, cwd: Path, message: str) -> str:
        sha = await real(self, cwd, message)
        mark(cwd)
        return sha

    monkeypatch.setattr(Git, "commit_all", commit_then_mark)
    run_dir = tmp_path / "run"
    rt, events = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor(marked=False))
    await rt.run()
    assert rt.nodes["a"].state is NodeState.BLOCKED
    assert rt.nodes["a"].reason.startswith("quarantined:")
    assert (run_dir / "worktrees" / "a-a1").exists()
    # The commit made before the stop is dropped, and the receipt shows why.
    assert rt.nodes["a"].commit == ""
    assert len(events.of("acp_worker_quarantined", "a")) == 1
    failures = [(r["category"], r["action"]) for r in events.of("failure", "a")]
    assert failures == [("containment_unverified", "BLOCK")]


async def test_a_quarantined_integration_checkout_still_finishes_the_run(
    repo: Path, tmp_path: Path
) -> None:
    """_conclude merges two leaves in worktrees/_integration; a marker there ends the run
    BLOCKED with run_finished, instead of escaping run()."""
    run_dir = tmp_path / "run"
    (run_dir / "worktrees").mkdir(parents=True)
    mark(run_dir / "worktrees" / "_integration")
    graph = WorkGraph("g", (node("a"), node("b")))
    rt, events = make(repo, run_dir, graph, MarkingExecutor(marked=False))
    result = await rt.run()
    assert rt.nodes["a"].state is NodeState.VALIDATED
    assert rt.nodes["b"].state is NodeState.VALIDATED
    assert result.outcome is RunOutcome.BLOCKED
    assert "quarantined" in result.reason
    assert [r["outcome"] for r in events.of("run_finished")] == ["BLOCKED"]


async def test_integrate_node_marked_worktree_blocks(repo: Path, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    integ = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        verification_command=("sh", "-c", f"touch '{run_dir}/worktrees/i-a1.containment'"),
    )
    rt, _ = make(repo, run_dir, WorkGraph("g", (integ,)), MarkingExecutor(marked=False))
    rt._base_sha = await rt.git.head()
    with pytest.raises(CheckoutQuarantined):
        await rt._integrate_node(rt.nodes["i"])
    assert (run_dir / "worktrees" / "i-a1").exists()


async def test_integrate_node_marked_worktree_blocks_the_run(repo: Path, tmp_path: Path) -> None:
    """The same stop through run(): the integrate node is blocked and recorded, the run ends."""
    run_dir = tmp_path / "run"
    integ = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a",),
        verification_command=("sh", "-c", f"touch '{run_dir}/worktrees/i-a1.containment'"),
    )
    graph = WorkGraph("g", (node("a"), integ))
    rt, events = make(repo, run_dir, graph, MarkingExecutor(marked=False))
    result = await rt.run()
    assert rt.nodes["a"].state is NodeState.VALIDATED
    assert rt.nodes["i"].state is NodeState.BLOCKED
    assert (run_dir / "worktrees" / "i-a1").exists()
    assert result.outcome is RunOutcome.BLOCKED
    assert [r["outcome"] for r in events.of("run_finished")] == ["BLOCKED"]
    assert len(events.of("acp_worker_quarantined", "i")) == 1
    assert [f.category for f in rt.nodes["i"].failures] == ["containment_unverified"]
    assert rt.nodes["i"].history[-1]["outcome"] == "containment_unverified"


async def test_merge_commits_marked_worktree_raises(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor())
    rt._base_sha = await rt.git.head()
    path = run_dir / "worktrees" / "_x"
    real = Git.head

    async def head_then_mark(self: Git, cwd: Path | None = None) -> str:
        if cwd == path:
            mark(path)
        return await real(self, cwd)

    monkeypatch.setattr(Git, "head", head_then_mark)
    with pytest.raises(CheckoutQuarantined):
        await rt._merge_commits([], label="x")
    assert path.exists()


async def test_merge_error_on_a_marked_path_is_not_replaced(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quarantined path keeps its checkout but never hides the error already propagating
    (here the failed merge that _integrate_node turns into a merge_conflict block)."""
    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor())
    rt._base_sha = await rt.git.head()
    path = run_dir / "worktrees" / "_x"
    real_add = Git.add_worktree

    async def add_then_mark(self: Git, where: Path, branch: str, base: str) -> None:
        await real_add(self, where, branch, base)
        mark(where)

    monkeypatch.setattr(Git, "add_worktree", add_then_mark)
    with pytest.raises(OrchestrationError):
        await rt._merge_commits(["0" * 40], label="x")
    assert path.exists()


async def test_cancel_in_integrate_node_is_not_replaced_by_quarantine(
    repo: Path, tmp_path: Path
) -> None:
    """A cancellation that unwinds through a quarantined checkout stays a cancellation."""
    run_dir = tmp_path / "run"
    integ = WorkNode("i", "integrate", kind=NodeKind.INTEGRATE, verification_command=("true",))
    rt, _ = make(repo, run_dir, WorkGraph("g", (integ,)), MarkingExecutor(marked=False))
    rt._base_sha = await rt.git.head()

    async def mark_then_cancel(argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        mark(cwd)
        raise asyncio.CancelledError

    rt.runner = mark_then_cancel
    with pytest.raises(asyncio.CancelledError):
        await rt._integrate_node(rt.nodes["i"])
    assert (run_dir / "worktrees" / "i-a1").exists()


@pytest.mark.parametrize("which", ["integration-base", "gate-base"])
async def test_scratch_worktree_marked_raises_not_swallowed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    from verdict.orchestration.repo_gates import RepoGate

    run_dir = tmp_path / "run"
    rt, _ = make(repo, run_dir, WorkGraph("g", (node("a"),)), MarkingExecutor())
    rt._base_sha = await rt.git.head()
    seen: list[Path] = []
    real_add = Git.add_worktree

    async def add_then_mark(self: Git, path: Path, branch: str, base: str) -> None:
        await real_add(self, path, branch, base)
        seen.append(path)
        mark(path)

    monkeypatch.setattr(Git, "add_worktree", add_then_mark)
    monkeypatch.setattr("verdict.orchestration.runtime.discover_repo_gates", lambda p: [])
    with pytest.raises(CheckoutQuarantined):
        if which == "integration-base":
            await rt._base_gate_imports(RepoGate("ruff", ("ruff",), "x"))
        else:
            await rt._gate_fails_on_base("repo_gate_failed: ruff x", rt._base_sha)
    assert seen and seen[0].exists()
