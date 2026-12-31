"""DagRuntime: parallel fan-out, same-node reassignment, isolation, barriers, review."""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from verdict.orchestration.contracts import (
    CapacityClass,
    EligibilityStage,
    FailureClassification,
    NodeKind,
    NodeState,
    ReviewFinding,
    ReviewResult,
    RouteVerdict,
    RunOutcome,
    TaskRequirements,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
    route_family,
)
from verdict.orchestration.runtime import DagRuntime, RuntimePolicy


# D36: "cc" and "kr" are fake test providers with oauth auth and positive prices; without
# an overlay they fall through to UNKNOWN and trigger the agentic-probe gate,
# blocking tests that only test runtime and eligibility logic.
@pytest.fixture(autouse=True)
def _subscription_overlay(billing_overlay_subscription) -> None:  # type: ignore[no-untyped-def]
    billing_overlay_subscription([("cc", "oauth"), ("kr", "oauth")])


NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


class Events:
    def __init__(self, log_path: Path | None = None) -> None:
        from verdict.orchestration.receipt import EventLog

        self.log = EventLog(log_path) if log_path is not None else None
        self.rows: list[dict[str, Any]] = []

    def emit(self, type: str, node_id: str = "", **data: Any) -> None:
        if self.log is not None:
            self.log.emit(type, node_id, **data)
        json.dumps(data, default=str)
        self.rows.append({"type": type, "node_id": node_id, **data})

    def of(self, type: str, node_id: str | None = None) -> list[dict[str, Any]]:
        return [
            r
            for r in self.rows
            if r["type"] == type and (node_id is None or r["node_id"] == node_id)
        ]


class Selector:
    """Pool with cooldowns; mirrors the ModelSelector contract."""

    def __init__(self, routes: list[str]) -> None:
        self.routes = routes
        self.cool: dict[str, float] = {}
        self.successes: list[str] = []

    def evaluate(
        self, requirements: TaskRequirements, *, now: datetime
    ) -> tuple[RouteVerdict, ...]:
        return self.select(requirements, now=now)[1]

    def select(
        self, requirements: TaskRequirements, *, now: datetime
    ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
        verdicts = []
        chosen = None
        for rank, route in enumerate(self.routes, 1):
            provider = route.split("/")[0]
            if route in requirements.exclude_routes:
                verdicts.append(
                    RouteVerdict(
                        route,
                        provider,
                        EligibilityStage.AVAILABLE,
                        EligibilityStage.TASK_ELIGIBLE,
                        "excluded",
                    )
                )
                continue
            if (
                self.cool.get(route, 0) > now.timestamp()
                or self.cool.get(provider, 0) > now.timestamp()
            ):
                verdicts.append(
                    RouteVerdict(
                        route,
                        provider,
                        EligibilityStage.HEALTHY,
                        EligibilityStage.AVAILABLE,
                        "cooldown",
                    )
                )
                continue
            v = RouteVerdict(
                route,
                provider,
                EligibilityStage.SELECTED,
                None,
                "ok",
                CapacityClass.SUBSCRIPTION,
                rank=rank,
            )
            verdicts.append(v)
            if chosen is None:
                chosen = v
        return chosen, tuple(verdicts)

    def record_failure(
        self, route_id: str, failure: FailureClassification, *, now: datetime
    ) -> None:
        key = route_id.split("/")[0] if failure.scope == "provider" else route_id
        self.cool[key] = now.timestamp() + failure.cooldown_seconds

    def record_success(self, route_id: str, *, now: datetime) -> None:
        self.successes.append(route_id)


class Classifier:
    def classify(self, terminal: WorkerTerminal, *, now: datetime) -> FailureClassification:
        if terminal.status_code == 429:
            return FailureClassification(
                "quota_exhausted", "REROUTE", 3600, "provider", terminal.error
            )
        if terminal.error.startswith("verification_failed"):
            return FailureClassification(
                "verification_failed", "CORRECT_IMPLEMENTATION", 0, "none", terminal.error
            )
        if terminal.error.startswith("ownership_violation"):
            return FailureClassification(
                "ownership_violation", "REHYDRATE", 0, "none", terminal.error
            )
        return FailureClassification("unknown", "REROUTE", 120, "route", terminal.error)


class Executor:
    """Writes the owned file per a behaviour table keyed by (node, route)."""

    preflight_test_double = True

    def __init__(self, behaviour: dict[tuple[str, str], str], delay: float = 0.05) -> None:
        self.behaviour = behaviour
        self.delay = delay
        self.calls: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        node = prompt.split(":", 1)[0]
        self.calls.append((node, route_id))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            kind = self.behaviour.get((node, route_id), self.behaviour.get((node, "*"), "ok"))
            if kind == "quota":
                return WorkerTerminal(
                    ok=False, model=route_id, status_code=429, error="usage limit"
                )
            if kind == "hang":
                await asyncio.sleep(timeout_seconds + 60)
            if kind == "crash":
                raise RuntimeError("executor exploded")
            if kind == "outside":
                (cwd / "not_owned.txt").write_text("x")
                return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id)
            if kind == "byproducts":
                (cwd / f"{node}.txt").write_text(f"{node} by {route_id}\n")
                (cwd / ".serena").mkdir(parents=True, exist_ok=True)
                (cwd / ".serena" / "project.yml").write_text("x")
                (cwd / "venv" / "lib").mkdir(parents=True, exist_ok=True)
                (cwd / "venv" / "lib" / "x.py").write_text("x")
                return WorkerTerminal(
                    ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop"
                )
            if kind == "owned_under_venv":
                # The node's single owned_files entry is itself under venv/, an
                # otherwise-excluded byproduct prefix. A worker-created byproduct
                # sibling (venv/lib/x.py, not owned) must still be ignored.
                owned_path = cwd / f"venv/src/{node}.txt"
                owned_path.parent.mkdir(parents=True, exist_ok=True)
                owned_path.write_text(f"{node} by {route_id}\n")
                (cwd / "venv" / "lib").mkdir(parents=True, exist_ok=True)
                (cwd / "venv" / "lib" / "x.py").write_text("byproduct")
                return WorkerTerminal(
                    ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop"
                )
            if kind == "badcode":
                (cwd / f"{node}.txt").write_text("FAIL")
                return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id)
            (cwd / f"{node}.txt").write_text(f"{node} by {route_id}\n")
            return WorkerTerminal(
                ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop"
            )
        finally:
            self.active -= 1


class Reviewer:
    def __init__(self, status: str = "PASS", blocking: bool = False) -> None:
        self.status, self.blocking = status, blocking
        self.calls: list[dict[str, Any]] = []

    async def review(self, **kwargs: Any) -> ReviewResult:
        self.calls.append(kwargs)
        findings = (ReviewFinding("high", "bug", "a.txt", 1, "bad"),) if self.blocking else ()
        return ReviewResult(self.status, "fake-ocr", "cx/reviewer", findings)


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


def node(
    nid: str,
    deps: tuple[str, ...] = (),
    kind: NodeKind = NodeKind.IMPLEMENT,
    owned_files: tuple[str, ...] | None = None,
) -> WorkNode:
    owned = owned_files if owned_files is not None else (f"{nid}.txt",)
    target = owned[0]
    check = ["sh", "-c", f"test -f {target} && ! grep -q FAIL {target}"]
    return WorkNode(
        nid,
        f"write {nid}",
        kind=kind,
        depends_on=deps,
        owned_files=owned,
        verification_command=tuple(check),
    )


def make(
    repo: Path,
    graph: WorkGraph,
    executor: Executor,
    routes: list[str],
    reviewer: Reviewer | None = None,
    **policy: Any,
) -> tuple[DagRuntime, Events, Selector]:
    events, selector = Events(), Selector(routes)
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=selector,
        executor=executor,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=reviewer if reviewer is not None else Reviewer(),
        policy=RuntimePolicy(**policy),
        now=lambda: NOW,
    )
    return runtime, events, selector


async def test_independent_nodes_run_concurrently_and_complete(repo: Path) -> None:
    graph = WorkGraph(
        "g", (node("a"), node("b"), node("c"), node("d", ("a", "b", "c"))), max_parallel=3
    )
    met = asyncio.Event()

    class MeetingExecutor(Executor):
        """a, b and c each wait until all three are running, however slow the machine is."""

        waiting = 0

        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            if not prompt.startswith("d"):
                self.waiting += 1
                if self.waiting == 3:
                    met.set()
                try:
                    await asyncio.wait_for(met.wait(), 10)
                finally:
                    self.waiting -= 1
            return await super().run(
                prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
            )

    ex = MeetingExecutor({}, delay=0)
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert met.is_set(), "a, b and c never ran at the same time"
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert all(r.state is NodeState.VALIDATED for r in result.nodes.values())
    # d was built on top of a, b and c
    out = subprocess.run(
        ["git", "show", f"{result.integration_ref}:a.txt"], cwd=repo, capture_output=True, text=True
    )
    assert out.returncode == 0
    assert ev.of("run_finished")[0]["outcome"] == "COMPLETE"
    # Custom adapters without a provenance marker fail closed, not as legacy live.
    assert all(e["executor_kind"] == "" for e in ev.of("terminal"))


@pytest.mark.parametrize(
    "adapter", ["live", "unknown", "scripted", "fault-live", "fault-scripted", "fault-unknown"]
)
async def test_terminal_records_actual_executor_kind(
    repo: Path, monkeypatch: pytest.MonkeyPatch, adapter: str
) -> None:
    from verdict.orchestration import executors
    from verdict.orchestration.contracts import WorkerExecutor
    from verdict.orchestration.executors import FaultInjectingExecutor, ScriptedExecutor

    worker = Executor({}, delay=0)
    expected = "" if "unknown" in adapter else "scripted" if "scripted" in adapter else "live"

    async def script(prompt: str, route: str, cwd: Path) -> WorkerTerminal:
        return await worker.run(prompt, route_id=route, cwd=cwd, timeout_seconds=1)

    class TerminalExecutor:
        preflight_test_double = True

        # Runtime must read the terminal, never this executor-level attribute.
        executor_kind = "misleading-adapter-marker"

        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            terminal = await script(prompt, route_id, cwd)
            terminal = replace(terminal, session_ref="fault-injected:opaque-session")
            return replace(terminal, executor_kind=expected) if expected else terminal

    executor: WorkerExecutor
    executor = ScriptedExecutor(script) if "scripted" in adapter else TerminalExecutor()
    kinds = [expected]
    fault_flags = [False]
    if adapter.startswith("fault-"):
        fault_terminal = executors._fault_terminal

        def renamed_fault(kind: str, route_id: str, session_ref: str) -> WorkerTerminal:
            return replace(
                fault_terminal(kind, route_id, session_ref), session_ref="renamed-session"
            )

        monkeypatch.setattr(executors, "_fault_terminal", renamed_fault)
        executor = FaultInjectingExecutor(executor, {"cc/s": ["rate_limit"]})
        kinds.insert(0, "fault-injected")
        fault_flags.insert(0, True)
    runtime, events, _ = make(repo, WorkGraph("g", (node("a"),)), worker, ["cc/s", "cx/g"])
    runtime.executor = executor
    result = await runtime.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert [e["executor_kind"] for e in events.of("terminal")] == kinds
    assert [e["fault_injected"] for e in events.of("terminal")] == fault_flags
    if adapter.startswith("fault-"):
        assert events.of("terminal")[0]["session_ref"] == "renamed-session"
        assert events.of("failure")[0]["fault_injected"] is True
        assert result.nodes["a"].history[0]["fault_injected"] is True


async def test_quota_failure_reassigns_same_node_to_other_provider(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"), node("b")))
    ex = Executor({("a", "cc/s"): "quota"})
    rt, ev, _sel = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    reassign = ev.of("reassign", "a")
    assert reassign and reassign[0]["from_route"] == "cc/s" and reassign[0]["to_route"] == "cx/g"
    assert ev.of("cooldown", "a")[0]["scope"] == "pool"
    assert ev.of("cooldown", "a")[0]["key"] == "claude"
    assert result.nodes["a"].history[0]["outcome"] == "quota_exhausted"
    # prompt (contract) was identical across attempts
    assert [c for c in ex.calls if c[0] == "a"] == [("a", "cc/s"), ("a", "cx/g")]


async def test_failed_node_does_not_cancel_healthy_sibling(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"), node("b"), node("c", ("a",))))
    ex = Executor({("a", "*"): "quota"})
    rt, _ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"], max_attempts_per_node=2)
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED
    assert result.nodes["b"].state is NodeState.VALIDATED
    assert result.nodes["a"].state is NodeState.BLOCKED
    assert result.nodes["c"].state is NodeState.BLOCKED
    assert "dependency blocked" in result.nodes["c"].reason


async def test_pool_exhaustion_fails_closed_explicitly(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "*"): "quota"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cc/o"])
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED
    fails = ev.of("failure", "a")
    assert fails[-1]["action"] == "FAIL_CLOSED" and fails[-1]["category"] == "pool_exhausted"


async def test_executor_crash_is_isolated_and_reassigned(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "cc/s"): "crash"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    assert "transport" in ev.of("failure", "a")[0]["evidence"]


async def test_hung_worker_is_timed_out_and_reassigned(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "cc/s"): "hang"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"], attempt_timeout_seconds=0.2)
    rt.policy = RuntimePolicy(attempt_timeout_seconds=0.2)
    # bounded_executor_call bounds the whole executor call at attempt_timeout_seconds
    # (0.2s here), so the hang is cancelled without any watchdog patch. Patching
    # asyncio.wait_for globally would also shrink subprocess_runner's git timeout
    # and make unrelated git calls flaky under load.
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert "timeout" in ev.of("failure", "a")[0]["evidence"]


async def test_ownership_violation_rejected_and_reassigned(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "cc/s"): "outside"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    barrier = ev.of("barrier", "a")[0]
    assert barrier["name"] == "ownership" and barrier["ok"] is False
    assert any(r["state"] == "REJECTED" for r in ev.of("node_state", "a"))


async def test_tool_byproducts_are_not_ownership_violations(repo: Path) -> None:
    """A worker creating .serena/ and venv/ alongside the owned file must not trip the
    ownership barrier: tool byproducts are not deliverables (BYPRODUCT_EXCLUDES)."""
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "cc/s"): "byproducts"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    barrier = ev.of("barrier", "a")[0]
    assert barrier["name"] == "ownership" and barrier["ok"] is True
    assert all(r.state is NodeState.VALIDATED for r in result.nodes.values())


def test_byproduct_excludes_no_longer_name_the_opencode_context_file(repo: Path) -> None:
    """The OpenCode worker's task is delivered in its own temp config directory, so the
    worktree never holds a Verdict-written file and nothing needs to hide one (#1327)."""
    from verdict.orchestration.runtime import BYPRODUCT_EXCLUDES, _ensure_local_excludes

    assert ".verdict-context.md" not in BYPRODUCT_EXCLUDES
    assert not any("verdict-context" in pattern for pattern in BYPRODUCT_EXCLUDES)
    _ensure_local_excludes(repo)
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert "verdict-context" not in exclude
    assert "__pycache__/" in exclude, "the other byproduct patterns must still be written"


async def test_owned_path_under_byproduct_prefix_stays_a_deliverable(repo: Path) -> None:
    """A node that genuinely owns a path under venv/ must still see it as its
    deliverable: the byproduct exclude must never hide an owned path, only a
    worker-created sibling the node does not own."""
    graph = WorkGraph("g", (node("a", owned_files=("venv/src/a.txt",)),))
    ex = Executor({("a", "cc/s"): "owned_under_venv"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    barrier = ev.of("barrier", "a")[0]
    assert barrier["name"] == "ownership" and barrier["ok"] is True
    assert all(r.state is NodeState.VALIDATED for r in result.nodes.values())
    out = subprocess.run(
        ["git", "show", f"{result.integration_ref}:venv/src/a.txt"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0 and "a by cc/s" in out.stdout


async def test_owned_deletion_under_byproduct_prefix_is_staged(repo: Path) -> None:
    """A tracked owned file under venv/ that the node deletes must show up as a
    deletion in changed_files, not disappear because it no longer exists on disk."""
    from verdict.orchestration.runtime import Git

    (repo / "venv" / "src").mkdir(parents=True)
    (repo / "venv" / "src" / "module.py").write_text("tracked\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "track venv/src/module.py"], cwd=repo, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    (repo / "venv" / "src" / "module.py").unlink()
    (repo / "venv" / "lib").mkdir(parents=True)
    (repo / "venv" / "lib" / "byproduct.py").write_text("x\n")

    git = Git(repo)
    changed = await git.changed_files(repo, base, owned_files=("venv/src/module.py",))

    assert changed == ["venv/src/module.py"]
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert "D  venv/src/module.py" in status
    assert "venv/lib" not in status.replace("??", "").strip() or "?? venv/" in status


async def test_owned_path_with_pathspec_magic_name_is_staged_literally(repo: Path) -> None:
    """An owned path containing a git pathspec wildcard character (``*``) must
    be matched literally, so a worker's unowned sibling under the same
    byproduct-excluded directory is never swept in by accidental glob magic."""
    from verdict.orchestration.runtime import Git

    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    (repo / "venv" / "src").mkdir(parents=True)
    owned_literal_name = ":(glob)x.py"
    (repo / "venv" / "src" / owned_literal_name).write_text("owned\n")
    (repo / "venv" / "src" / "unowned_sibling.py").write_text("not owned\n")
    weird_name = f"venv/src/{owned_literal_name}"

    git = Git(repo)
    changed = await git.changed_files(repo, base, owned_files=(weird_name,))

    assert changed == [weird_name]


async def test_owned_path_with_wildcard_character_is_not_expanded_as_a_glob(repo: Path) -> None:
    """A node's declared owned_files entry whose exact name contains a pathspec
    wildcard character (``*``) must be matched literally: deleting that exact
    tracked path must never, via glob expansion, also sweep in and stage an
    unrelated unowned sibling that happens to match the same glob pattern.
    """
    from verdict.orchestration.runtime import Git

    (repo / "venv" / "src").mkdir(parents=True)
    owned_path = "venv/src/x*y.py"
    (repo / owned_path).write_text("tracked owned file with a literal '*' in its name\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "track owned glob-named file"], cwd=repo, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    (repo / owned_path).unlink()
    unowned_sibling = repo / "venv" / "src" / "xzzzy.py"  # matches the glob "x*y.py"
    unowned_sibling.write_text("unowned sibling that happens to match the glob pattern\n")

    git = Git(repo)
    changed = await git.changed_files(repo, base, owned_files=(owned_path,))

    assert changed == [owned_path]
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert f"D  {owned_path}" in status
    assert "xzzzy.py" not in status.split("\n", 1)[0]
    assert "A  venv/src/xzzzy.py" not in status


async def test_owned_add_real_failure_raises_not_silently_omitted(repo: Path) -> None:
    """A real git failure (index lock, permission, ...) on the owned force-add
    must raise OrchestrationError, not be swallowed into a silently incomplete
    changed_files() result that drops a real deliverable."""
    from verdict.orchestration.contracts import OrchestrationError
    from verdict.orchestration.runtime import Git, subprocess_runner

    (repo / "venv" / "src").mkdir(parents=True)
    (repo / "venv" / "src" / "module.py").write_text("owned\n")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    async def failing_runner(argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        if "add" in argv and "-f" in argv:
            return 128, "fatal: Unable to create '.git/index.lock': File exists."
        return await subprocess_runner(argv, cwd, timeout)

    git = Git(repo, runner=failing_runner)
    with pytest.raises(OrchestrationError, match=r"index\.lock"):
        await git.changed_files(repo, base, owned_files=("venv/src/module.py",))


async def test_owned_path_untracked_and_absent_is_skipped_without_error(repo: Path) -> None:
    """An owned path that is neither tracked by git nor present on disk (e.g.
    the worker never created it) must be skipped silently: there is nothing
    for this node to stage, and that is not an error."""
    from verdict.orchestration.runtime import Git

    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    git = Git(repo)
    changed = await git.changed_files(repo, base, owned_files=("venv/src/never_created.py",))

    assert changed == []


async def test_verification_failure_is_rejected_not_validated(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({("a", "cc/s"): "badcode"})
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    verifies = ev.of("verify", "a")
    assert verifies[0]["ok"] is False and verifies[-1]["ok"] is True


async def test_admission_is_not_success_lifecycle_order(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    rt, ev, _ = make(repo, graph, Executor({}), ["cc/s"])
    await rt.run()
    states = [r["state"] for r in ev.of("node_state", "a")]
    assert states == ["ADMITTED", "DISPATCHED", "RUNNING", "TERMINAL_SUCCESS", "VALIDATED"]


async def test_review_failure_blocks_completion(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    rt, _ev, _ = make(repo, graph, Executor({}), ["cc/s"], reviewer=Reviewer("FAIL", blocking=True))
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED and "review" in result.reason


async def test_review_error_fails_closed(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    rt, _ev, _ = make(repo, graph, Executor({}), ["cc/s"], reviewer=Reviewer("ERROR"))
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED


async def test_runtime_review_evidence_order_is_stable(repo: Path, tmp_path: Path) -> None:
    findings = (
        ReviewFinding("low", "style", "b.py", 9, "nit"),
        ReviewFinding("critical", "bug", "a.py", 2, "boom"),
        ReviewFinding("high", "bug", "a.py", 2, "also"),
    )
    attempts = (
        {
            "route_id": "cx/a",
            "status": "ERROR",
            "category": "timeout",
            "scope": "route",
            "detail": "timed out",
            "duration_seconds": 1.0,
        },
        {
            "route_id": "cc/b",
            "status": "PASS",
            "category": "",
            "scope": "none",
            "detail": "",
            "duration_seconds": 2.0,
        },
        {
            "route_id": "cx/c",
            "status": "ERROR",
            "category": "quota",
            "scope": "none",
            "detail": "quota exhausted",
            "duration_seconds": 3.0,
        },
    )

    class _ShuffledReviewer:
        def __init__(self, order: tuple[int, ...]) -> None:
            self.order = order

        async def review(self, **kwargs: Any) -> ReviewResult:
            return ReviewResult(
                "FAIL",
                "fake-ocr",
                "cx/reviewer",
                findings=tuple(findings[i] for i in self.order),
                attempts=tuple(attempts[i] for i in self.order),
            )

    runs = []
    for label, order in (("one", (0, 1, 2)), ("two", (2, 0, 1))):
        dest = tmp_path / label / "repo"
        shutil.copytree(repo, dest)
        rt, events, _ = make(
            dest,
            WorkGraph("g", (node("a"),)),
            Executor({}),
            ["cc/s"],
            reviewer=_ShuffledReviewer(order),  # type: ignore[arg-type]
        )
        result = await rt.run()
        runs.append((result, events))
    (result1, events1), (result2, events2) = runs
    assert result1.outcome is result2.outcome is RunOutcome.BLOCKED
    assert result1.review is not None and result2.review is not None
    assert result1.review.findings == result2.review.findings
    assert [f.severity for f in result1.review.findings] == ["critical", "high", "low"]
    assert events1.of("review_attempt") == events2.of("review_attempt")
    assert [e["route_id"] for e in events1.of("review_attempt")] == ["cc/b", "cx/c", "cx/a"]


async def test_reviewer_excludes_implementer_routes(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"), node("b")))
    reviewer = Reviewer()
    rt, _, _ = make(repo, graph, Executor({}), ["cc/s", "cx/g"], reviewer=reviewer)
    await rt.run()
    assert "cc/s" in reviewer.calls[0]["exclude_routes"]


async def test_worker_reported_blocked_is_a_failure(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))

    class Blocked(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            if route_id == "cc/s":
                return WorkerTerminal(ok=True, output="RESULT: BLOCKED cannot", model=route_id)
            return await super().run(
                prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
            )

    rt, ev, _ = make(repo, graph, Blocked({}), ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    assert "worker_blocked" in ev.of("failure", "a")[0]["evidence"]


async def test_no_eligible_model_blocks_with_reason(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    rt, _ev, sel = make(repo, graph, Executor({}), ["cc/s"])
    sel.cool["cc"] = (NOW + timedelta(hours=1)).timestamp()
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED and "no eligible model" in result.reason


async def test_concurrent_selection_spreads_load_across_routes(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"), node("b"), node("c")), max_parallel=3)
    inflight: dict[str, str] = {}

    class Spreading(Selector):
        def __init__(self, routes: list[str]) -> None:
            super().__init__(routes)
            self._lock = threading.Lock()
            # BOD-341: select() now runs via asyncio.to_thread and can execute
            # concurrently for sibling nodes, so DagRuntime.inflight is not
            # necessarily updated between one call finishing and the next
            # starting (unlike the old inline-on-the-loop selection, which was
            # implicitly serialized). Track reservations made inside this
            # selector so concurrent calls still see each other's choice.
            self._reserved: dict[str, int] = {r: 0 for r in routes}

        def select(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
            with self._lock:
                load = {
                    r: self._reserved[r] + sum(1 for v in inflight.values() if v == r)
                    for r in self.routes
                }
                ordered = sorted(self.routes, key=lambda r: (load[r], self.routes.index(r)))
                original, self.routes = self.routes, ordered
                try:
                    choice, considered = super().select(requirements, now=now)
                finally:
                    self.routes = original
                if choice is not None:
                    self._reserved[choice.route_id] += 1
                return choice, considered

    events = Events()
    ex = Executor({}, delay=0.2)
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=Spreading(["cc/s", "cc/o", "cx/g"]),
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        now=lambda: NOW,
        inflight=inflight,
    )
    await rt.run()
    assert {r for _, r in ex.calls} == {"cc/s", "cc/o", "cx/g"}


async def test_worktrees_are_cleaned_after_success(repo: Path) -> None:
    integrate = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a", "b"),
        verification_command=("sh", "-c", "test -f a.txt && test -f b.txt"),
    )
    graph = WorkGraph("g", (node("a"), node("b"), integrate))
    rt, _, _ = make(repo, graph, Executor({}), ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    listed = subprocess.run(
        ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert len(listed.strip().splitlines()) == 1


async def test_already_satisfied_node_validates_when_check_passes(repo: Path) -> None:
    (repo / "a.txt").write_text("present\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "a"], cwd=repo, check=True)

    class Noop(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            return WorkerTerminal(ok=True, output="RESULT: DONE already present", model=route_id)

    rt, ev, _ = make(repo, WorkGraph("g", (node("a"),)), Noop({}), ["cc/s"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert any(b["name"] == "no_change" for b in ev.of("barrier", "a"))


async def test_no_change_with_failing_check_is_rejected(repo: Path) -> None:
    class Noop(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id)

    rt, ev, _ = make(
        repo, WorkGraph("g", (node("a"),)), Noop({}), ["cc/s"], max_attempts_per_node=1
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED
    assert ev.of("verify", "a")[0]["ok"] is False


async def test_review_falls_back_to_route_independence_when_no_other_family(repo: Path) -> None:
    class FamilyStrict(Reviewer):
        async def review(self, **kwargs: Any) -> ReviewResult:
            self.calls.append(kwargs)
            if kwargs["exclude_families"]:
                return ReviewResult(
                    "ERROR", "fake-ocr", "", detail="no independent reviewer eligible"
                )
            return ReviewResult("PASS", "fake-ocr", "cc/other")

    reviewer = FamilyStrict()
    rt, ev, _ = make(repo, WorkGraph("g", (node("a"),)), Executor({}), ["cc/s"], reviewer=reviewer)
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    assert [c["exclude_families"] for c in reviewer.calls][-1] == frozenset()
    assert all("cc/s" in c["exclude_routes"] for c in reviewer.calls)
    levels = [e["level"] for e in ev.of("controller") if e.get("state") == "REVIEW_INDEPENDENCE"]
    assert levels == ["family", "route"]


async def test_a_worker_blocked_report_as_its_final_line_is_task_feedback(repo: Path) -> None:
    """Live finding 2026-10-12: RESULT: BLOCKED after an explanation was missed."""
    from verdict.orchestration.recovery import FailureIntelligence

    class Explains(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            return WorkerTerminal(
                ok=True,
                output="The file is truncated.\n\nRESULT: BLOCKED a.txt truncated",
                model=route_id,
            )

    rt, ev, _ = make(
        repo, WorkGraph("g", (node("a"),)), Explains({}), ["cc/s", "cx/g"], max_attempts_per_node=1
    )
    rt.classifier = FailureIntelligence()
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED
    failure = ev.of("failure", "a")[0]
    assert failure["category"] == "worker_blocked"
    assert not ev.of("cooldown", "a")


async def test_reviewer_excludes_the_family_of_a_failed_replaced_attempt(repo: Path) -> None:
    """Live finding 2026-10-12: a failed agy/gemini attempt was replaced by cc/claude,
    then agy/gemini reviewed; independence was not shown. Every attempted route counts."""
    reviewer = Reviewer()
    rt, _, _ = make(
        repo,
        WorkGraph("g", (node("a"),)),
        Executor({("a", "agy/gem"): "quota"}),
        ["agy/gem", "cc/s"],
        reviewer=reviewer,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    first = reviewer.calls[0]
    assert {"agy/gem", "cc/s"} <= first["exclude_routes"]
    assert {route_family("agy/gem"), route_family("cc/s")} <= first["exclude_families"]


# Cooldown wait tests
@pytest.mark.asyncio
async def test_short_cooldown_wait(repo: Path) -> None:
    """When all routes are in short cooldown, wait once and retry."""
    from unittest.mock import AsyncMock, patch

    from verdict.orchestration import runtime

    # Create a selector that first returns no choice (all in cooldown),
    # then returns a valid choice on second call
    class CooldownSelector:
        def __init__(self) -> None:
            self.call_count = 0

        def select(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
            self.call_count += 1

            if self.call_count == 1:
                # First call: all routes in cooldown (30s from now)
                cooldown_time = NOW + timedelta(seconds=30)
                verdicts = (
                    RouteVerdict(
                        "provider-a/model-x",
                        "provider-a",
                        EligibilityStage.HEALTHY,
                        EligibilityStage.AVAILABLE,
                        "cooldown",
                        cooldown_until=cooldown_time.isoformat(),
                    ),
                )
                return None, verdicts
            else:
                # Second call: route available
                verdict = RouteVerdict(
                    "provider-a/model-x",
                    "provider-a",
                    EligibilityStage.SELECTED,
                    None,
                    "ok",
                    CapacityClass.SUBSCRIPTION,
                    rank=1,
                )
                return verdict, (verdict,)

        def evaluate(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict, ...]:
            return self.select(requirements, now=now)[1]

        def record_failure(
            self, route_id: str, failure: FailureClassification, *, now: datetime
        ) -> None:
            pass

        def record_success(self, route_id: str, *, now: datetime) -> None:
            pass

    selector = CooldownSelector()
    executor = Executor({("n1", "*"): "ok"}, delay=0.01)
    events = Events()

    graph = WorkGraph("g", (node("n1"),))

    # Mock _sleep to track calls
    sleep_mock = AsyncMock()

    with patch.object(runtime, "_sleep", sleep_mock):
        rt = DagRuntime(
            repo=repo,
            run_dir=repo.parent / "run1",
            graph=graph,
            selector=selector,
            executor=executor,
            classifier=Classifier(),
            events=events,
            prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
            reviewer=Reviewer(),
            policy=RuntimePolicy(max_parallel=1, max_cooldown_wait_seconds=120.0),
            now=lambda: NOW,
        )
        result = await rt.run()

    # Verify we waited
    sleep_mock.assert_called_once()
    call_args = sleep_mock.call_args[0][0]
    assert 30 <= call_args <= 32  # 30s cooldown + 1s buffer

    # Verify we got a cooldown event
    cooldown_events = events.of("cooldown", "n1")
    assert len(cooldown_events) == 1
    assert cooldown_events[0]["category"] == "waiting_for_capacity"

    # Verify run completed successfully
    assert result.outcome == RunOutcome.COMPLETE


@pytest.mark.asyncio
async def test_long_cooldown_no_wait(repo: Path) -> None:
    """When cooldown is too long, fail closed immediately without waiting."""
    from unittest.mock import AsyncMock, patch

    from verdict.orchestration import runtime

    # Create a selector that returns a long cooldown (2 hours)
    class LongCooldownSelector:
        def select(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
            cooldown_time = NOW + timedelta(hours=2)
            verdicts = (
                RouteVerdict(
                    "provider-a/model-x",
                    "provider-a",
                    EligibilityStage.HEALTHY,
                    EligibilityStage.AVAILABLE,
                    "cooldown",
                    cooldown_until=cooldown_time.isoformat(),
                ),
            )
            return None, verdicts

        def evaluate(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict, ...]:
            return self.select(requirements, now=now)[1]

        def record_failure(
            self, route_id: str, failure: FailureClassification, *, now: datetime
        ) -> None:
            pass

        def record_success(self, route_id: str, *, now: datetime) -> None:
            pass

    selector = LongCooldownSelector()
    executor = Executor({("n1", "*"): "ok"}, delay=0.01)
    events = Events()

    graph = WorkGraph("g", (node("n1"),))

    # Mock _sleep to verify it's never called
    sleep_mock = AsyncMock()

    with patch.object(runtime, "_sleep", sleep_mock):
        rt = DagRuntime(
            repo=repo,
            run_dir=repo.parent / "run1",
            graph=graph,
            selector=selector,
            executor=executor,
            classifier=Classifier(),
            events=events,
            prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
            reviewer=Reviewer(),
            policy=RuntimePolicy(max_parallel=1, max_cooldown_wait_seconds=120.0),
            now=lambda: NOW,
        )
        result = await rt.run()

    # Verify we never waited
    sleep_mock.assert_not_called()

    # Verify no cooldown wait event
    cooldown_events = events.of("cooldown", "n1")
    assert len(cooldown_events) == 0

    # Verify run blocked
    assert result.outcome == RunOutcome.BLOCKED


@pytest.mark.asyncio
async def test_second_exhaustion_no_second_wait(repo: Path) -> None:
    """After waiting once, if pool exhausts again, fail closed without a second wait."""
    from unittest.mock import AsyncMock, patch

    from verdict.orchestration import runtime

    # Create a selector that:
    # 1. First call: short cooldown
    # 2. Second call: returns a route
    # 3. Third call (after failure): short cooldown again
    class DoubleExhaustSelector:
        def __init__(self) -> None:
            self.call_count = 0

        def select(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
            self.call_count += 1

            if self.call_count == 1:
                # First: short cooldown
                cooldown_time = NOW + timedelta(seconds=30)
                verdicts = (
                    RouteVerdict(
                        "provider-a/model-x",
                        "provider-a",
                        EligibilityStage.HEALTHY,
                        EligibilityStage.AVAILABLE,
                        "cooldown",
                        cooldown_until=cooldown_time.isoformat(),
                    ),
                )
                return None, verdicts
            elif self.call_count == 2:
                # Second: route available
                verdict = RouteVerdict(
                    "provider-a/model-x",
                    "provider-a",
                    EligibilityStage.SELECTED,
                    None,
                    "ok",
                    CapacityClass.SUBSCRIPTION,
                    rank=1,
                )
                return verdict, (verdict,)
            else:
                # Third: short cooldown again, but already waited once
                # The route should be in tried set, so we need a different route
                cooldown_time = NOW + timedelta(seconds=30)
                verdicts = (
                    RouteVerdict(
                        "provider-a/model-x",
                        "provider-a",
                        EligibilityStage.TASK_ELIGIBLE,
                        None,
                        "excluded",
                    ),
                    RouteVerdict(
                        "provider-b/model-y",
                        "provider-b",
                        EligibilityStage.HEALTHY,
                        EligibilityStage.AVAILABLE,
                        "cooldown",
                        cooldown_until=cooldown_time.isoformat(),
                    ),
                )
                return None, verdicts

        def evaluate(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict, ...]:
            return self.select(requirements, now=now)[1]

        def record_failure(
            self, route_id: str, failure: FailureClassification, *, now: datetime
        ) -> None:
            pass

        def record_success(self, route_id: str, *, now: datetime) -> None:
            pass

    selector = DoubleExhaustSelector()
    # Make the first attempt fail with verification error
    executor = Executor({("n1", "provider-a/model-x"): "badcode"}, delay=0.01)
    events = Events()

    graph = WorkGraph("g", (node("n1"),))

    # Mock _sleep to track calls
    sleep_mock = AsyncMock()

    with patch.object(runtime, "_sleep", sleep_mock):
        rt = DagRuntime(
            repo=repo,
            run_dir=repo.parent / "run1",
            graph=graph,
            selector=selector,
            executor=executor,
            classifier=Classifier(),
            events=events,
            prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
            reviewer=Reviewer(),
            policy=RuntimePolicy(max_parallel=1, max_cooldown_wait_seconds=120.0),
            now=lambda: NOW,
        )
        result = await rt.run()

    # Verify we only waited once (first exhaustion)
    assert sleep_mock.call_count == 1

    # Verify only one cooldown event
    cooldown_events = events.of("cooldown", "n1")
    assert len(cooldown_events) == 1

    # Verify run blocked (second exhaustion)
    assert result.outcome == RunOutcome.BLOCKED


async def test_worktree_admin_operations_are_serialized() -> None:
    """Regression: worktree add/remove must be serialized to prevent concurrent .git/worktrees/* corruption."""
    import tempfile

    from verdict.orchestration.runtime import Git, subprocess_runner

    # Track overlapping calls
    admin_active = 0
    admin_max_overlap = 0
    non_admin_active = 0
    non_admin_max_overlap = 0

    # Wrap the runner to track overlap
    async def tracking_runner(argv: tuple[str, ...], cwd: Path, timeout: float) -> tuple[int, str]:
        nonlocal admin_active, admin_max_overlap, non_admin_active, non_admin_max_overlap

        # Detect admin operations
        is_admin = (
            len(argv) >= 3 and argv[1] == "worktree" and argv[2] in ("add", "remove", "prune")
        )

        if is_admin:
            admin_active += 1
            admin_max_overlap = max(admin_max_overlap, admin_active)
            await asyncio.sleep(0.05)  # Brief delay to increase chance of overlap
        else:
            non_admin_active += 1
            non_admin_max_overlap = max(non_admin_max_overlap, non_admin_active)
            await asyncio.sleep(0.01)

        result = await subprocess_runner(argv, cwd, timeout)

        if is_admin:
            admin_active -= 1
        else:
            non_admin_active -= 1

        return result

    # Create a temporary git repo
    with tempfile.TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir) / "test-repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        (repo / "README").write_text("test")
        subprocess.run(["git", "add", "README"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        git = Git(repo, tracking_runner)

        # Test: concurrent add_worktree calls should be serialized (max_overlap == 1)
        wt_dir = repo.parent / "worktrees"
        wt_dir.mkdir(exist_ok=True)

        paths = [wt_dir / f"wt{i}" for i in range(5)]

        # Run concurrent add_worktree operations
        admin_active = admin_max_overlap = 0
        await asyncio.gather(
            *[git.add_worktree(p, f"branch{i}", "HEAD") for i, p in enumerate(paths)]
        )

        # Admin operations must be serialized
        assert admin_max_overlap == 1, f"Expected admin overlap=1, got {admin_max_overlap}"

        # Clean up worktrees
        await asyncio.gather(*[git.remove_worktree(p) for p in paths])

        # Test: non-admin operations (rev-parse) should still run in parallel
        admin_active = admin_max_overlap = non_admin_active = non_admin_max_overlap = 0

        # Create one worktree for the test
        test_wt = wt_dir / "test"
        await git.add_worktree(test_wt, "test-branch", "HEAD")

        # Run concurrent rev-parse (non-admin) calls
        admin_max_overlap = non_admin_max_overlap = 0
        results = await asyncio.gather(*[git.head(cwd=test_wt) for _ in range(5)])

        # Non-admin operations should overlap (parallel execution)
        assert non_admin_max_overlap > 1, (
            f"Expected non-admin overlap>1, got {non_admin_max_overlap}"
        )

        # All should return the same SHA
        assert len(set(results)) == 1

        # Cleanup
        await git.remove_worktree(test_wt)


class RacingSelector(Selector):
    """Selector whose evidence changes between selection and dispatch (BOD-223)."""

    def __init__(self, routes: list[str], cool_after_select: str) -> None:
        super().__init__(routes)
        self.cool_after_select = cool_after_select
        self.checked: list[str] = []

    def dispatch_blocker(self, route_id: str, *, now: datetime) -> str | None:
        self.checked.append(route_id)
        if route_id == self.cool_after_select:
            # Another writer cooled the provider after this route was selected.
            self.cool[route_id.split("/")[0]] = now.timestamp() + 600
        provider = route_id.split("/")[0]
        for key in (route_id, provider):
            if self.cool.get(key, 0) > now.timestamp():
                return f"provider:{provider}" if key == provider else f"route:{route_id}"
        return None


@pytest.mark.parametrize(
    "change",
    [
        "lost",
        "unavailable",
        "empty_quota",
        "unknown_quota",
        "replaced",
        "spark_lost",
        "inactive_paid",
        "unauthorized",
        "billing",
        "unchanged",
    ],
)
async def test_codex_sibling_lost_before_launch(repo: Path, change: str) -> None:
    from tests.test_dagruntime_dispatch_permits import (
        PermitSpy,
        _authority,
        _cache,
        _id,
        _make,
        _passport,
    )
    from tests.test_orch_eligibility import conn, make_ladder, row

    route = "codex/gpt-5.5"
    cooled = dict(
        conn("codex", rate_limited_until={"codex": "2099-01-01T00:00:00Z"}),
        id="a",
        quota_percent=90,
    )
    ready = dict(conn("codex"), id="b", quota_percent=60)
    accounts = [ready, cooled]
    if change == "spark_lost":
        ready["rate_limited_until"] = {"spark": "2099-01-01T00:00:00Z"}
        accounts = [ready]
    elif change == "inactive_paid":
        accounts = [ready, dict(conn("codex", auth="apikey", active=False), id="c")]
    reads = 0

    def refresh() -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        if reads == 1 or change == "unchanged":
            return accounts
        if change == "unavailable":
            raise OSError("snapshot unavailable")
        if change == "spark_lost":
            return [dict(ready, isActive=False)]
        if change == "inactive_paid":
            return [ready, dict(accounts[1], isActive=True)]
        if change == "lost":
            return [cooled]
        if change == "billing":
            return [cooled, dict(ready, authType="apikey")]
        if change == "unknown_quota":
            return [cooled, dict(ready, quota_percent=None)]
        if change == "replaced":
            return [cooled, dict(ready, id="c")]
        if change == "unauthorized":
            return [cooled, ready, dict(ready, id="c", testStatus="unauthorized")]
        return [cooled, dict(ready, quota_percent=0)]

    ladder, _ = make_ladder(repo.parent, [row(route)], accounts, refresh_connections=refresh)
    executor = PermitSpy()
    runtime, events = _make(repo, executor, [route], _authority({route: _passport(route)}))
    runtime.selector = ladder
    result = await runtime.run()
    permit = _cache().permit_for_attempt(_id(repo.parent / "run1"))
    if change == "unchanged":
        assert result.outcome is RunOutcome.COMPLETE
        assert executor.calls == [("a", route)]
        assert permit is not None
    else:
        assert result.outcome is RunOutcome.BLOCKED
        assert executor.calls == []
        assert permit is None
        assert any(event.get("revoked") == route for event in events.of("eligibility"))


async def test_route_cooled_after_selection_is_never_dispatched(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({})
    events = Events()
    selector = RacingSelector(["cc/s", "cc/t", "cx/g"], cool_after_select="cc/s")
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=selector,
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    # cc/s was selected, revoked before spawn, and its cooled sibling skipped.
    assert ex.calls == [("a", "cx/g")]
    revoked = [e for e in events.of("eligibility", "a") if e.get("revoked")]
    assert revoked and revoked[0]["revoked"] == "cc/s"
    assert "provider:cc" in revoked[0]["reason"]
    assert [e["route_id"] for e in events.of("dispatch", "a")] == ["cx/g"]


async def test_sibling_failure_cools_provider_before_waiting_node_dispatches(repo: Path) -> None:
    """BOD-223 AC5, real EligibilityLadder: two parallel nodes on one provider.

    One slot. The first node to run hits a provider-scoped 429 on ``cc``; the
    ladder records the provider cooldown. The other node was already selected
    onto ``cc`` while it waited for the slot. Its pre-dispatch recheck must see
    the fresh cooldown, never dispatch to ``cc``, and reselect ``kr/c``.
    """
    from tests.test_orch_eligibility import FakeProbe, conn
    from tests.test_orch_eligibility import row as inv_row
    from verdict.orchestration.eligibility import EligibilityLadder

    ladder = EligibilityLadder(
        [inv_row("cc/a"), inv_row("cc/b"), inv_row("kr/c")],
        [conn("cc"), conn("kr")],
        FakeProbe(),
        repo.parent / "ladder-state.json",
    )
    quota = {(n, r): "quota" for n in ("a", "b") for r in ("cc/a", "cc/b")}
    ex = Executor(quota, delay=0.2)
    events = Events()
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"), node("b")), max_parallel=1),
        selector=ladder,
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_parallel=1),
        now=lambda: NOW,
    )
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    cc_dispatches = [e for e in events.of("dispatch") if e["route_id"].startswith("cc/")]
    # Exactly one node ever reached the cooled provider; that was the failure.
    assert len(cc_dispatches) == 1
    revoked = [e for e in events.of("eligibility") if e.get("revoked")]
    assert revoked and revoked[0]["revoked"].startswith("cc/")
    # The waiting node was bound to the same cooled credential pool.
    assert "pool:claude" in revoked[0]["reason"]
    # Provider scope: the sibling route cc/b was never dispatched either.
    assert not [e for e in events.of("dispatch") if e["route_id"] == "cc/b"]
    state = json.loads((repo.parent / "ladder-state.json").read_text())
    assert "provider:cc" not in state["cooldowns"]
    assert "pool:claude" in state["cooldowns"]
    assert revoked[0]["node_id"] != cc_dispatches[0]["node_id"]
    # Both nodes complete on the other provider with the same node contract.
    assert {n: r.route_id for n, r in result.nodes.items()} == {"a": "kr/c", "b": "kr/c"}
    assert {c[0] for c in ex.calls if c[1] == "kr/c"} == {"a", "b"}


async def test_attempt_timeout_clamp_emits_controller_event_when_exceeding_max(repo: Path) -> None:
    """Attempt timeouts above 900s are clamped; the clamp must be visible, not silent."""
    from verdict.orchestration.recovery import FailureIntelligence

    events = Events()
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s"]),
        executor=Executor({}),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(attempt_timeout_seconds=1200.0),
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    clamped = [e for e in events.of("controller") if e.get("state") == "ATTEMPT_TIMEOUT_CLAMPED"]
    assert len(clamped) == 1
    assert clamped[0]["configured"] == 1200.0
    assert clamped[0]["applied"] == 900.0


async def test_attempt_timeout_within_max_emits_no_clamp_event(repo: Path) -> None:
    """Attempt timeouts within the 900s max must not emit a clamp event."""
    from verdict.orchestration.recovery import FailureIntelligence

    events = Events()
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s"]),
        executor=Executor({}),
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(attempt_timeout_seconds=300.0),
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert not [e for e in events.of("controller") if e.get("state") == "ATTEMPT_TIMEOUT_CLAMPED"]


async def test_context_overflow_repacks_and_retries_the_same_route_once(repo: Path) -> None:
    """BOD-272: an overflow shrinks the pack; the same route gets ONE smaller retry."""
    budgets: list[int] = []

    def hydrate(n: WorkNode, cwd: Path, *, context_budget_bytes: int = 60_000) -> str:
        budgets.append(context_budget_bytes)
        return f"{n.node_id}: {n.objective}"

    class Overflow(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            if len(budgets) == 1:
                self.calls.append((prompt.split(":", 1)[0], route_id))
                return WorkerTerminal(
                    ok=False, model=route_id, status_code=400, error="[400]: Input is too long."
                )
            return await super().run(
                prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
            )

    from verdict.orchestration.recovery import FailureIntelligence

    events, selector, ex = Events(), Selector(["cc/s", "cx/g"]), Overflow({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=selector,
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=hydrate,
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert budgets == [60_000, 30_000]
    assert [c[1] for c in ex.calls] == ["cc/s", "cc/s"]
    repack = events.of("repack", "a")[0]
    assert (repack["from_budget_bytes"], repack["to_budget_bytes"]) == (60_000, 30_000)
    assert [e["budget_bytes"] for e in events.of("hydrate", "a")] == [60_000, 30_000]
    assert events.of("cooldown", "a") == []


async def test_verification_failure_rehydrates_same_route_before_escalating(repo: Path) -> None:
    """BOD-272: failing verification output goes back to the same route once."""
    from verdict.orchestration.recovery import FailureIntelligence

    prompts: list[str] = []

    class FailsFirst(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            prompts.append(prompt)
            node_id = prompt.split(":", 1)[0]
            self.calls.append((node_id, route_id))
            content = "FAIL\n" if len(prompts) == 1 else "ok\n"
            (cwd / f"{node_id}.txt").write_text(content)
            return WorkerTerminal(
                ok=True, output="done\nRESULT: DONE", model=route_id, stop_reason="stop"
            )

    events, ex = Events(), FailsFirst({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    # Same (cheaper) route, not escalated to cx/g.
    assert [c[1] for c in ex.calls] == ["cc/s", "cc/s"]
    assert "PREVIOUS_ATTEMPT_FAILED_VERIFICATION" not in prompts[0]
    assert "PREVIOUS_ATTEMPT_FAILED_VERIFICATION" in prompts[1]
    rehydrate = events.of("rehydrate", "a")[0]
    assert (rehydrate["reason"], rehydrate["route_id"]) == ("verification_failed", "cc/s")


async def test_second_verification_failure_escalates(repo: Path) -> None:
    from verdict.orchestration.recovery import FailureIntelligence

    class AlwaysFailsOnCheap(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            node_id = prompt.split(":", 1)[0]
            self.calls.append((node_id, route_id))
            content = "FAIL\n" if route_id == "cc/s" else "ok\n"
            (cwd / f"{node_id}.txt").write_text(content)
            return WorkerTerminal(
                ok=True, output="done\nRESULT: DONE", model=route_id, stop_reason="stop"
            )

    events, ex = Events(), AlwaysFailsOnCheap({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert [c[1] for c in ex.calls] == ["cc/s", "cc/s", "cx/g"]


@pytest.mark.parametrize("correct_on", [2, 3])
async def test_ownership_feedback_rehydrates_then_follows_route_escalation(
    repo: Path, correct_on: int
) -> None:
    """Fresh worktrees plus concrete feedback let package-marker mistakes converge."""
    from verdict.orchestration.recovery import FailureIntelligence

    prompts: list[str] = []

    class OutsideMarkers(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            prompts.append(prompt)
            self.calls.append(("a", route_id))
            # The failed worktree was discarded, including its out-of-scope files.
            assert not (cwd / "pkg/__init__.py").exists()
            (cwd / "a.txt").write_text("ok\n")
            if len(prompts) < correct_on:
                (cwd / "IMPLEMENTATION_SUMMARY.md").write_text("unrequested summary\n")
                for path in ("pkg/__init__.py", "tests/__init__.py"):
                    marker = cwd / path
                    marker.parent.mkdir(exist_ok=True)
                    marker.write_text("# marker\n")
            return WorkerTerminal(ok=True, model=route_id, output="RESULT: DONE")

    ex, events = OutsideMarkers({}), Events()
    runtime = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await runtime.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert [call[1] for call in ex.calls] == ["cc/s", "cc/s", "cx/g"][:correct_on]
    assert "PREVIOUS_ATTEMPT_FAILED_OWNERSHIP" not in prompts[0]
    for prompt in prompts[1:]:
        assert "PREVIOUS_ATTEMPT_FAILED_OWNERSHIP" in prompt
        assert "pkg/__init__.py" in prompt
        assert "tests/__init__.py" in prompt
        assert "IMPLEMENTATION_SUMMARY.md" in prompt
        assert "must not be created or modified" in prompt
        assert "Only OWNED_FILES may change" in prompt
        assert "RESULT: BLOCKED naming the file" in prompt
    assert len(result.nodes["a"].failure_feedback) <= 2000
    assert events.of("rehydrate", "a")[0]["reason"] == "ownership_violation"
    barriers = [b for b in events.of("barrier", "a") if b["name"] == "ownership"]
    assert [b["ok"] for b in barriers] == [False] * (correct_on - 1) + [True]
    assert barriers[0]["stray_paths"] == [
        "IMPLEMENTATION_SUMMARY.md",
        "pkg/__init__.py",
        "tests/__init__.py",
    ]


def _commit_gate_pyproject(repo: Path, content: str) -> None:
    (repo / "pyproject.toml").write_text(content)
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "-m",
            "declare repo gates",
        ],
        cwd=repo,
        check=True,
    )


async def test_multigate_verification_failure_surfaces_all_newly_failing_gates(repo: Path) -> None:
    """When ruff-check and mypy both newly fail, retry feedback includes both gates."""
    from verdict.orchestration.recovery import FailureIntelligence

    _commit_gate_pyproject(
        repo, '[tool.ruff]\nline-length = 100\n\n[tool.mypy]\nfiles = ["a.txt"]\n'
    )
    prompts: list[str] = []

    class AlwaysWritesOk(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            prompts.append(prompt)
            self.calls.append(("a", route_id))
            (cwd / "a.txt").write_text("ok\n")
            return WorkerTerminal(
                ok=True, output="done\nRESULT: DONE", model=route_id, stop_reason="stop"
            )

    events, ex = Events(), AlwaysWritesOk({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-multigate",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    normal_runner = rt.runner

    async def runner(argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        name = Path(argv[0]).name
        if name == "ruff":
            if cwd.name.startswith("a-") and len(prompts) == 1 and "check" in argv:
                return 1, "a.py:1:1: F401 unused import os\n"
            return 0, ""
        if name == "mypy":
            if cwd.name.startswith("a-") and len(prompts) == 1:
                return 1, "a.py:2: error: Incompatible return value type  [return-value]\n"
            return 0, "Success: no issues found"
        return await normal_runner(argv, cwd, timeout)

    rt.runner = runner
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert len(prompts) == 2
    assert "PREVIOUS_ATTEMPT_FAILED_VERIFICATION" in prompts[1]
    assert "repo_gate_failed: ruff-check exit 1" in prompts[1]
    assert "F401 unused import os" in prompts[1]
    assert "repo_gate_failed: mypy exit 1" in prompts[1]
    assert "Incompatible return value type" in prompts[1]
    assert len(result.nodes["a"].failure_feedback) <= 2000


async def test_long_verification_gate_feedback_exceeds_300_chars_while_event_stays_truncated(
    repo: Path,
) -> None:
    """Worker retry feedback preserves >300 chars (head+tail); failure event stays <=300."""
    from verdict.orchestration.recovery import FailureIntelligence

    _commit_gate_pyproject(repo, "[tool.ruff]\nline-length = 100\n")
    prompts: list[str] = []
    long_out = (
        "FIRST_LINT_ERROR: E501 line too long in a.py:1\n"
        + ("a.py:2:1: E501 " + "x" * 70 + "\n") * 10
        + "SUMMARY_LINE: Found 12 errors.\n"
    )
    assert len(long_out) > 800

    class AlwaysWritesOk(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            prompts.append(prompt)
            self.calls.append(("a", route_id))
            (cwd / "a.txt").write_text("ok\n")
            return WorkerTerminal(
                ok=True, output="done\nRESULT: DONE", model=route_id, stop_reason="stop"
            )

    events, ex = Events(), AlwaysWritesOk({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-long-feedback",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    normal_runner = rt.runner

    async def runner(argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name == "ruff":
            if cwd.name.startswith("a-") and len(prompts) == 1 and "check" in argv:
                return 1, long_out
            return 0, ""
        return await normal_runner(argv, cwd, timeout)

    rt.runner = runner
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    feedback = result.nodes["a"].failure_feedback
    assert 300 < len(feedback) <= 2000
    assert "FIRST_LINT_ERROR" in prompts[1]
    assert "SUMMARY_LINE" in prompts[1]
    failure_event = events.of("failure", "a")[0]
    assert len(failure_event["evidence"]) <= 300


async def test_verification_gate_feedback_redacts_secrets(repo: Path) -> None:
    """Secrets in failing gate output must be redacted from retry prompts."""
    from verdict.orchestration.recovery import FailureIntelligence

    _commit_gate_pyproject(repo, "[tool.ruff]\nline-length = 100\n")
    prompts: list[str] = []
    fake_bearer = "auth" + "tok" + "1234567890"
    fake_ghp = "ghp_" + "1234567890abcdefghij1234567890"
    fake_github_pat = "github_pat_" + "11AA22BB_secret999"
    leaky_out = (
        "REAL_DIAG: F841 unused variable\n"
        "key1=sk-proj-secret1234567890abcdef\n"
        "key2=sk-abc123\n"
        f"Authorization: Bearer {fake_bearer}\n"
        "Bearer tok123\n"
        "api_key=supersecretvalue\n"
        "token=anothersecret\n"
        "secret=topsecretval\n"
        + ("a.py:9:1: E501 " + "y" * 60 + "\n") * 5
        + "late_api_key=latesecret999\n"
        + f"{fake_ghp}\n"
        + f"{fake_github_pat}\n"
    )

    class AlwaysWritesOk(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            prompts.append(prompt)
            self.calls.append(("a", route_id))
            (cwd / "a.txt").write_text("ok\n")
            return WorkerTerminal(
                ok=True, output="done\nRESULT: DONE", model=route_id, stop_reason="stop"
            )

    events, ex = Events(), AlwaysWritesOk({})
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run-redact",
        graph=WorkGraph("g", (node("a"),)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=FailureIntelligence(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    normal_runner = rt.runner

    async def runner(argv: Any, cwd: Path, timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name == "ruff":
            if cwd.name.startswith("a-") and len(prompts) == 1 and "check" in argv:
                return 1, leaky_out
            return 0, ""
        return await normal_runner(argv, cwd, timeout)

    rt.runner = runner
    result = await rt.run()

    assert result.outcome is RunOutcome.COMPLETE, result.reason
    feedback = result.nodes["a"].failure_feedback
    for secret in (
        "sk-proj-secret1234567890abcdef",
        "sk-abc123",
        fake_bearer,
        "tok123",
        "supersecretvalue",
        "anothersecret",
        "topsecretval",
        "latesecret999",
        fake_ghp,
        fake_github_pat,
    ):
        assert secret not in prompts[1], f"leaked {secret!r} into prompt"
        assert secret not in feedback, f"leaked {secret!r} into failure_feedback"
    assert "REAL_DIAG: F841 unused variable" in prompts[1]
    assert len(feedback) > 300


async def test_real_skipped_ocr_result_blocks_runtime_completion(repo: Path) -> None:
    from verdict.orchestration.review import OcrRun, OpenCodeReviewer

    raw = Path(__file__).resolve().parents[1] / "docs/proof/live-controller-run/review/ocr-raw.json"
    interpreter = object.__new__(OpenCodeReviewer)
    skipped = interpreter._interpret(OcrRun(exit_code=0), raw, "kr/gpt-5.6-terra")

    class SkippedReviewer(Reviewer):
        async def review(self, **kwargs: Any) -> ReviewResult:
            return skipped

    runtime, events, _ = make(
        repo, WorkGraph("g", (node("a"),)), Executor({}), ["cc/s"], reviewer=SkippedReviewer()
    )
    result = await runtime.run()
    assert result.outcome is RunOutcome.BLOCKED
    assert "review skipped: no items reviewed" in result.reason
    assert events.of("review")[0]["status"] == "ERROR"


# ---------------------------------------------------------------------------
# Integration verify event: command recording (bod-288-review-coverage-fail-closed)
# ---------------------------------------------------------------------------


async def test_integrate_verify_event_records_shlex_join_command_and_executed_command(
    repo: Path,
) -> None:
    """Integration verify event: command=shlex.join(original), executed_command=shlex.join(resolved) on success."""
    verify_cmd = ("sh", "-c", "test -f a.txt")  # space-containing arg exercises shlex quoting
    integrate = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a",),
        verification_command=verify_cmd,
    )
    graph = WorkGraph("g", (node("a"), integrate))
    rt, ev, _ = make(repo, graph, Executor({}), ["cc/s"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason

    [v] = ev.of("verify", "i")
    assert v["ok"] is True
    # shlex.join is used for both fields; sh is on PATH so resolved == original
    assert v["command"] == shlex.join(verify_cmd)
    assert v["executed_command"] == shlex.join(list(verify_cmd))


async def test_integrate_verify_quoting_differs_from_space_join(repo: Path) -> None:
    """Integration verify command field uses shlex quoting, not bare space-join."""
    verify_cmd = ("sh", "-c", "exit 0")  # "exit 0" has a space; shlex quotes it
    integrate = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a",),
        verification_command=verify_cmd,
    )
    graph = WorkGraph("g", (node("a"), integrate))
    rt, ev, _ = make(repo, graph, Executor({}), ["cc/s"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason

    [v] = ev.of("verify", "i")
    assert v["command"] == shlex.join(verify_cmd)  # "sh -c 'exit 0'"
    assert v["command"] != " ".join(verify_cmd)  # "sh -c exit 0" — would lose arg boundary


async def test_integrate_verify_records_resolved_argv_when_substituted(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """executed_command reflects the resolver output; command stays as original argv."""
    import verdict.orchestration.runtime as _rt_mod
    from verdict.orchestration.runtime import subprocess_runner

    original_cmd = ("python", "-m", "pytest", "-q")
    fake_interp = "/fake/python3.99"
    expected_resolved = [fake_interp, "-m", "pytest", "-q"]

    def fake_resolve(argv: tuple[str, ...]) -> tuple[list[str], str]:
        resolved = list(argv)
        resolved_argv0 = ""
        if argv and argv[0] == "python":
            resolved[0] = fake_interp
            resolved_argv0 = fake_interp
        return resolved, resolved_argv0

    monkeypatch.setattr(_rt_mod, "_resolve_verify_argv", fake_resolve)
    recorded_integration_calls: list[list[str]] = []

    async def fake_runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if argv and argv[0] == "git":
            return await subprocess_runner(argv, cwd, timeout)
        if argv and argv[0] in {"python", fake_interp}:
            recorded_integration_calls.append(list(argv))
            return 0, "ok"
        return 0, "ok"

    integrate = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a",),
        verification_command=original_cmd,
    )
    graph = WorkGraph("g", (node("a"), integrate))
    events = Events()
    selector = Selector(["cc/s"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=selector,
        executor=Executor({}),
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        runner=fake_runner,
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason

    [v] = events.of("verify", "i")
    assert recorded_integration_calls == [expected_resolved]
    assert v["command"] == shlex.join(original_cmd), "command must be shlex.join of original argv"
    assert v["executed_command"] == shlex.join(expected_resolved), (
        "executed_command must be shlex.join of resolved argv"
    )
    assert v["executed_command"] == shlex.join(recorded_integration_calls[0])
    assert v.get("resolved_argv0") == fake_interp, "resolved_argv0 retained from resolver"


async def test_integrate_verify_failed_event_records_both_command_fields(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both command fields appear on the integration verify event even when verification fails."""
    import verdict.orchestration.runtime as _rt_mod
    from verdict.orchestration.runtime import subprocess_runner

    original_cmd = ("python", "-m", "pytest")
    fake_interp = "/fake/python3.99"
    expected_resolved = [fake_interp, "-m", "pytest"]

    def fake_resolve(argv: tuple[str, ...]) -> tuple[list[str], str]:
        resolved = list(argv)
        resolved_argv0 = ""
        if argv and argv[0] == "python":
            resolved[0] = fake_interp
            resolved_argv0 = fake_interp
        return resolved, resolved_argv0

    monkeypatch.setattr(_rt_mod, "_resolve_verify_argv", fake_resolve)
    recorded_integration_calls: list[list[str]] = []

    async def fake_runner(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if argv and argv[0] == "git":
            return await subprocess_runner(argv, cwd, timeout)
        if argv and argv[0] == "sh":
            # Worker "a" verify command uses "sh"; pass it so "a" validates
            return await subprocess_runner(argv, cwd, timeout)
        if argv and argv[0] in {"python", fake_interp}:
            recorded_integration_calls.append(list(argv))
            return 1, "test suite failed"
        raise AssertionError(f"unexpected runner argv: {argv}")

    integrate = WorkNode(
        "i",
        "integrate",
        kind=NodeKind.INTEGRATE,
        depends_on=("a",),
        verification_command=original_cmd,
    )
    graph = WorkGraph("g", (node("a"), integrate))
    events = Events()
    selector = Selector(["cc/s"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=selector,
        executor=Executor({}),
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        runner=fake_runner,
        now=lambda: NOW,
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED

    [v] = events.of("verify", "i")
    assert recorded_integration_calls == [expected_resolved]
    assert v["ok"] is False
    assert v["command"] == shlex.join(original_cmd)
    assert v["executed_command"] == shlex.join(expected_resolved)
    assert v["executed_command"] == shlex.join(recorded_integration_calls[0])


# ---- Receipt compatibility: legacy events still verify ----


def test_legacy_receipt_without_executed_command_still_verifies(tmp_path: Path) -> None:
    """Historical receipts without executed_command in verify events still verify correctly."""
    from verdict.orchestration.receipt import EventLog, verify_run_receipt, write_run_receipt

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    graph = WorkGraph(
        goal="add feature",
        nodes=(
            WorkNode(
                "a",
                "build a",
                owned_files=("a.py",),
                verification_command=("pytest", "-q"),
                barrier="int",
            ),
            WorkNode("merge", "integrate", kind="integrate", depends_on=("a",)),
            WorkNode("rev", "review", kind="review", depends_on=("merge",)),
        ),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))

    def clock() -> datetime:
        return datetime(2025, 6, 1, tzinfo=timezone.utc)

    log = EventLog(run_dir / "events.jsonl", clock=clock)
    log.emit("run_started", run_id="legacy-1", goal="add feature")
    log.emit("dispatch", node_id="a", attempt=1, route_id="cc/s", capacity_class="subscription")
    log.emit("terminal", node_id="a", attempt=1, ok=True, duration_seconds=2.0)
    # Legacy verify: no executed_command field; command is a list (old emit format)
    log.emit("verify", node_id="a", ok=True, command=["pytest", "-q"], exit_code=0)
    log.emit("barrier", node_id="merge", name="int", ok=True)
    log.emit("integrate", node_id="merge", commit="abc123")
    log.emit("terminal", node_id="merge", attempt=1, ok=True, route_id="local/git")
    log.emit("verify", node_id="merge", ok=True, command=["pytest"], exit_code=0)
    (run_dir / "review.json").write_text(
        json.dumps({"status": "PASS", "reviewer": "ocr v1", "route_id": "gm/g", "findings": []})
    )
    log.emit("run_finished", outcome="COMPLETE", reason="done")

    write_run_receipt(run_dir)
    assert verify_run_receipt(run_dir) == []


def test_legacy_receipt_with_old_space_join_command_still_verifies(tmp_path: Path) -> None:
    """Historical receipts with old space-join command string (not shlex) still verify correctly."""
    from verdict.orchestration.receipt import EventLog, verify_run_receipt, write_run_receipt

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    graph = WorkGraph(
        goal="add feature",
        nodes=(
            WorkNode(
                "a",
                "build a",
                owned_files=("a.py",),
                verification_command=("pytest", "-q"),
                barrier="int",
            ),
            WorkNode(
                "merge",
                "integrate",
                kind="integrate",
                depends_on=("a",),
                verification_command=("pytest", "tests/check with spaces.py"),
            ),
            WorkNode("rev", "review", kind="review", depends_on=("merge",)),
        ),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))

    def clock() -> datetime:
        return datetime(2025, 6, 1, tzinfo=timezone.utc)

    log = EventLog(run_dir / "events.jsonl", clock=clock)
    log.emit("run_started", run_id="legacy-2", goal="add feature")
    log.emit("dispatch", node_id="a", attempt=1, route_id="cc/s", capacity_class="subscription")
    log.emit("terminal", node_id="a", attempt=1, ok=True, duration_seconds=2.0)
    # Legacy verify: old space-join command string, no executed_command
    log.emit("verify", node_id="a", ok=True, command="pytest -q", exit_code=0)
    log.emit("barrier", node_id="merge", name="int", ok=True)
    log.emit("integrate", node_id="merge", commit="abc123")
    log.emit("terminal", node_id="merge", attempt=1, ok=True, route_id="local/git")
    legacy_argv = graph.nodes[1].verification_command
    legacy_command = " ".join(legacy_argv)
    assert legacy_command == "pytest tests/check with spaces.py"
    assert legacy_command != shlex.join(legacy_argv)
    log.emit("verify", node_id="merge", ok=True, command=legacy_command, exit_code=0)
    raw_ref = "review/ocr-raw.json"
    raw_path = run_dir / raw_ref
    raw_path.parent.mkdir()
    raw_path.write_text("{}")
    (run_dir / "review.json").write_text(
        json.dumps(
            {
                "status": "PASS",
                "reviewer": "ocr v1",
                "route_id": "gm/g",
                "findings": [],
                "raw_ref": raw_ref,
            }
        )
    )
    log.emit("run_finished", outcome="COMPLETE", reason="done")

    write_run_receipt(run_dir)
    assert json.loads(raw_path.read_text()) == {}
    assert json.loads((run_dir / "review.json").read_text())["raw_ref"] == raw_ref
    assert json.loads((run_dir / "review.json").read_text())["status"] == "PASS"
    assert verify_run_receipt(run_dir) == []
    [recorded_verify] = [
        event for event in log.read() if event.type == "verify" and event.node_id == "merge"
    ]
    assert recorded_verify.data["command"] == legacy_command
    assert "executed_command" not in recorded_verify.data
    assert verify_run_receipt(run_dir) == []


def test_new_executed_command_is_bound_by_receipt_events_digest(tmp_path: Path) -> None:
    """Changing only executed_command after receipt creation invalidates event evidence."""
    from verdict.orchestration.receipt import EventLog, verify_run_receipt, write_run_receipt

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    graph = WorkGraph(
        goal="verify integration", nodes=(WorkNode("merge", "integrate", kind="integrate"),)
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id="new-command", goal=graph.goal)
    log.emit(
        "verify",
        node_id="merge",
        ok=True,
        command="python -m pytest",
        executed_command="/resolved/python -m pytest",
        exit_code=0,
    )
    log.emit("barrier", node_id="merge", name="integration", ok=True)
    log.emit("integrate", node_id="merge", commit="abc123")
    log.emit("terminal", node_id="merge", attempt=1, ok=True, route_id="local/git")
    log.emit("run_finished", outcome="COMPLETE", reason="done")
    write_run_receipt(run_dir)
    assert verify_run_receipt(run_dir) == []

    events_path = run_dir / "events.jsonl"
    rows = [json.loads(line) for line in events_path.read_text().splitlines()]
    [verify_event] = [row for row in rows if row["type"] == "verify"]
    assert verify_event["data"]["executed_command"] == "/resolved/python -m pytest"
    verify_event["data"]["executed_command"] = "/different/python -m pytest"
    events_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    assert any("events_digest" in problem for problem in verify_run_receipt(run_dir))


async def test_worker_escalation_excludes_failed_credential_pool(repo: Path):
    seen = []

    class PoolSelector(Selector):
        def select(self, requirements, *, now):
            seen.append(requirements)
            return super().select(requirements, now=now)

    runtime, _, _ = make(
        repo, WorkGraph("g", (node("a"),)), Executor({("a", "cc/s"): "quota"}), ["cc/s", "cx/g"]
    )
    runtime.selector = PoolSelector(["cc/s", "cx/g"])
    result = await runtime.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert seen[1].exclude_pools == frozenset({"claude"})


@pytest.mark.timing
async def test_slow_selector_reaches_full_concurrency_fast(repo: Path) -> None:
    """BOD-341: selection must not block the event loop. A selector whose
    select() takes 0.5s must let 4 ready nodes reach 4 concurrent dispatches
    within about 1s, not run the 4 selections back to back (~2s) while the
    rest of the runtime is frozen."""
    graph = WorkGraph("g", (node("a"), node("b"), node("c"), node("d")), max_parallel=4)

    class SlowSelector(Selector):
        def __init__(self, routes: list[str]) -> None:
            super().__init__(routes)
            self.active = 0
            self.max_active = 0
            self._lock = threading.Lock()

        def select(
            self, requirements: TaskRequirements, *, now: datetime
        ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
            with self._lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.5)
                return super().select(requirements, now=now)
            finally:
                with self._lock:
                    self.active -= 1

    events = Events()
    ex = Executor({}, delay=0.3)
    selector = SlowSelector(["cc/a"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run1",
        graph=graph,
        selector=selector,
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_parallel=4),
        now=lambda: NOW,
    )
    started = time.monotonic()
    result = await rt.run()
    elapsed = time.monotonic() - started
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert selector.max_active == 4, (
        f"expected 4 overlapping select() calls, saw max {selector.max_active} "
        "concurrently; selection is still running inline on the event loop"
    )
    assert ex.max_active == 4, f"expected 4 concurrent dispatches, saw max {ex.max_active}"
    assert elapsed < 1.5, f"expected ~1s total, took {elapsed:.2f}s"


async def test_authority_mode_denies_every_send_without_a_proof(repo: Path) -> None:
    """BOD-433: with the authority flag set and no admission proof, zero executor calls."""
    ex = Executor({})
    rt, ev, _ = make(
        repo, WorkGraph("g", (node("a"),)), ex, ["cc/s", "cx/g"], require_dispatch_permit=True
    )
    result = await rt.run()
    assert result.outcome is RunOutcome.BLOCKED
    assert ex.calls == []
    assert result.nodes["a"].state is NodeState.BLOCKED
    assert ev.of("failure", "a")[0]["category"] == "dispatch_denied"


# ---- L1g: environment failures are not route failures --------------------------------


@pytest.mark.asyncio
async def test_missing_pytest_spends_one_attempt_and_fails_closed(repo: Path) -> None:
    """Missing-pytest repro: exactly one attempt, fail-closed, no ledger or escalation.

    When python -m pytest prints "No module named pytest" (exit 1) the runtime
    must classify it as an environment_error, not a verification_failed.  The
    expected outcomes are:
    - exactly one attempt is consumed (not 4 like the real incident)
    - node ends in BLOCKED state
    - failure event category is "environment_error"
    - judged_failure_count stays 0 (no escalation)
    - no "escalation" events are emitted
    - SessionLedger has no entry for the route
    - HealthCache has no entry for the route
    """
    import sys
    from collections.abc import Sequence

    from verdict.orchestration.health_cache import HealthCache, default_cache_path
    from verdict.orchestration.runtime import subprocess_runner
    from verdict.orchestration.session_evidence import SessionLedger

    # A runner that returns "No module named pytest" on every verification call
    # (argv contains "-m") and delegates git/other commands to subprocess_runner.
    async def mock_runner(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if "-m" in list(argv):
            return (1, f"{sys.executable}: No module named pytest")
        return await subprocess_runner(argv, cwd, timeout)

    n = WorkNode(
        "impl",
        "implement something",
        kind=NodeKind.IMPLEMENT,
        owned_files=("impl.txt",),
        verification_command=("python", "-m", "pytest", "tests/impl_test.py"),
    )
    graph = WorkGraph("g", (n,))
    ex = Executor({("impl", "*"): "ok"})

    events = Events()
    selector = Selector(["cc/sonnet-3-5"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run_env",
        graph=graph,
        selector=selector,
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda nd, cwd: f"{nd.node_id}: {nd.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_attempts_per_node=4),
        now=lambda: NOW,
        runner=mock_runner,
    )
    result = await rt.run()

    node_result = result.nodes["impl"]
    assert node_result.state is NodeState.BLOCKED, f"expected BLOCKED, got {node_result.state}"
    assert node_result.attempt == 1, (
        f"expected exactly 1 attempt, got {node_result.attempt} "
        "(env errors must not burn route attempts)"
    )
    assert node_result.judged_failure_count == 0, (
        f"expected 0 judged failures (no escalation), got {node_result.judged_failure_count}"
    )

    failure_events = events.of("failure", "impl")
    assert failure_events, "no failure event emitted"
    assert failure_events[-1]["category"] == "environment_error", (
        f"expected category environment_error, got {failure_events[-1]['category']}"
    )

    escalation_events = events.of("escalation", "impl")
    assert escalation_events == [], f"expected no escalation events, got {escalation_events}"

    # No session ledger entry: env errors are not route quality evidence.
    assert SessionLedger().load() == (), "SessionLedger must be empty after an env error"

    # No health-cache entry: the route is not at fault.
    cache_path = default_cache_path()
    assert not cache_path.exists() or HealthCache(cache_path).entry("cc/sonnet-3-5") is None, (
        "HealthCache must not contain the route after an env error"
    )


@pytest.mark.asyncio
async def test_exit_127_during_verify_is_env_error(repo: Path) -> None:
    """Exit 127 during subprocess run (FileNotFoundError) classifies as environment_error.

    subprocess_runner converts a missing-binary FileNotFoundError into (127, ...).
    The classify_verify_env_error helper must catch that and return environment_error.
    When the binary is not in PATH, the pre-dispatch check catches it first (attempt=0).
    """
    import sys
    from collections.abc import Sequence

    from verdict.orchestration.runtime import subprocess_runner as _sr

    # Custom runner: returns 127 for the verification call (simulates subprocess
    # FileNotFoundError → (127, "command not found")), delegates git via real runner.
    async def exit127_runner(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if argv and str(argv[0]) == sys.executable and "-m" in list(argv):
            # Pretend the binary was found at pre-dispatch (python) but exits 127
            # at subprocess time (e.g. binary was removed between check and exec).
            return (127, f"{argv[0]}: No such file or directory")
        return await _sr(argv, cwd, timeout)

    n = WorkNode(
        "impl2",
        "implement something",
        kind=NodeKind.IMPLEMENT,
        owned_files=("impl2.txt",),
        # python passes the pre-dispatch runner check; exit 127 happens at exec time.
        verification_command=("python", "-m", "mymodule", "--check"),
    )
    graph = WorkGraph("g", (n,))
    ex = Executor({("impl2", "*"): "ok"})
    events = Events()
    selector = Selector(["cc/sonnet-3-5"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run_env2",
        graph=graph,
        selector=selector,
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda nd, cwd: f"{nd.node_id}: {nd.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_attempts_per_node=4),
        now=lambda: NOW,
        runner=exit127_runner,
    )
    result = await rt.run()

    node_result = result.nodes["impl2"]
    assert node_result.state is NodeState.BLOCKED
    # python passes pre-dispatch; env error happens during _validate (attempt=1 spent).
    assert node_result.attempt == 1
    assert node_result.judged_failure_count == 0
    failure_events = events.of("failure", "impl2")
    assert failure_events and failure_events[-1]["category"] == "environment_error"


@pytest.mark.asyncio
async def test_missing_binary_during_verify_is_env_error(repo: Path) -> None:
    """A completely missing runner (FileNotFoundError → exit 127) is classified
    as environment_error after one attempt, not verification_failed.

    This complements test_exit_127_during_verify_is_env_error (which mocks the
    runner return code) by using a real absent binary so subprocess_runner's
    FileNotFoundError → (127, ...) path is exercised end-to-end.
    """

    # Verification command uses a non-existent binary (not in PATH).
    n = WorkNode(
        "impl3",
        "implement something",
        kind=NodeKind.IMPLEMENT,
        owned_files=("impl3.txt",),
        verification_command=("__nonexistent_runner_xyzzy__", "--test"),
    )
    graph = WorkGraph("g", (n,))

    class _OkExecutor:
        preflight_test_double = True
        calls: ClassVar[list[tuple[str, str]]] = []

        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            self.calls.append((prompt.split(":")[0], route_id))
            (cwd / "impl3.txt").write_text("done\n")
            return WorkerTerminal(ok=True, output="RESULT: done", model=route_id)

    ex = _OkExecutor()
    events = Events()
    selector = Selector(["cc/sonnet-3-5"])
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / "run_env3",
        graph=graph,
        selector=selector,
        executor=ex,  # type: ignore[arg-type]
        classifier=Classifier(),
        events=events,
        prompt_for=lambda nd, cwd: f"{nd.node_id}: {nd.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_attempts_per_node=4),
        now=lambda: NOW,
    )
    result = await rt.run()

    node_result = result.nodes["impl3"]
    assert node_result.state is NodeState.BLOCKED
    # Exactly one attempt was made (executor ran, verify ran, missing binary → 127).
    assert node_result.attempt == 1, (
        f"expected 1 attempt (missing binary via exit 127), got {node_result.attempt}"
    )
    failure_events = events.of("failure", "impl3")
    assert failure_events, "expected at least one failure event"
    assert failure_events[-1]["category"] == "environment_error", (
        f"expected environment_error, got {failure_events[-1]['category']}"
    )
    # The executor ran (attempt was made).
    assert len(ex.calls) == 1


# ---- #1356: a verification command that cannot collect is an environment error --------

# Verify tail of run 20261126T020427Z (event seq 30): 59 collection errors, each in a test
# file the node did not own.
_COLLECTION_ERRORS_IN_UNOWNED_FILES = (
    "ts/test_security.py\n"
    "ERROR tests/test_serve_failure_feedback.py\n"
    "ERROR tests/test_serve_management_token.py\n"
    "ERROR tests/test_visual_system.py\n"
    "!!!!!!!!!!!!!!!!!!! Interrupted: 59 errors during collection !!!!!!!!!!!!!!!!!!!\n"
    "=============== 1 skipped, 14805 deselected, 59 errors in 10.92s ===============\n"
)


def _collection_runtime(
    repo: Path, verify_output: str, *, owned_files: tuple[str, ...], run_name: str
) -> tuple[DagRuntime, Events, Executor]:
    from collections.abc import Sequence

    from verdict.orchestration.runtime import subprocess_runner

    async def collecting_runner(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, str]:
        if "-m" in list(argv):
            return (2, verify_output)
        return await subprocess_runner(argv, cwd, timeout)

    n = WorkNode(
        "impl",
        "implement something",
        kind=NodeKind.IMPLEMENT,
        owned_files=owned_files,
        verification_command=("python", "-m", "pytest", "-q", "tests", "-k", "deliver"),
    )
    ex = Executor({("impl", "*"): "ok"})
    events = Events()
    rt = DagRuntime(
        repo=repo,
        run_dir=repo.parent / run_name,
        graph=WorkGraph("g", (n,)),
        selector=Selector(["cc/s", "cx/g"]),
        executor=ex,
        classifier=Classifier(),
        events=events,
        prompt_for=lambda nd, cwd: f"{nd.node_id}: {nd.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(max_attempts_per_node=4),
        now=lambda: NOW,
        runner=collecting_runner,
    )
    return rt, events, ex


@pytest.mark.asyncio
async def test_collection_errors_in_unowned_files_block_after_one_attempt(repo: Path) -> None:
    """Exit 2 with collection errors only in files the node does not own ends the node at once.

    One attempt, BLOCKED, category environment_error; with a second route available there is
    no reassignment, no cooldown, no escalation count, and no ledger or health entry.
    """
    from verdict.orchestration.health_cache import HealthCache, default_cache_path
    from verdict.orchestration.session_evidence import SessionLedger

    rt, events, ex = _collection_runtime(
        repo,
        _COLLECTION_ERRORS_IN_UNOWNED_FILES,
        owned_files=("impl.txt", "tests/test_deliver_e2e.py"),
        run_name="run_collect_env",
    )
    result = await rt.run()

    node_result = result.nodes["impl"]
    assert node_result.state is NodeState.BLOCKED
    assert node_result.attempt == 1
    assert node_result.judged_failure_count == 0
    assert len(ex.calls) == 1, "the worker must not be sent to a second route"
    failures = events.of("failure", "impl")
    assert [f["category"] for f in failures] == ["environment_error"]
    assert "python -m pytest -q tests -k deliver" in failures[0]["evidence"]
    assert "tests/test_serve_failure_feedback.py" in failures[0]["evidence"]
    assert events.of("reassign", "impl") == []
    assert events.of("cooldown", "impl") == []
    assert events.of("escalation", "impl") == []
    assert SessionLedger().load() == ()
    cache_path = default_cache_path()
    assert not cache_path.exists() or HealthCache(cache_path).entry("cc/s") is None


@pytest.mark.asyncio
async def test_a_collection_error_in_an_owned_file_is_still_corrected_and_rerouted(
    repo: Path,
) -> None:
    """The control for the test above: the worker's own broken test file is not environmental."""
    rt, events, ex = _collection_runtime(
        repo,
        "ERROR tests/test_deliver_e2e.py\n"
        "!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!\n",
        owned_files=("impl.txt", "tests/test_deliver_e2e.py"),
        run_name="run_collect_owned",
    )
    result = await rt.run()

    assert result.nodes["impl"].state is NodeState.BLOCKED
    assert len(ex.calls) > 1, "a worker-owned collection error gets another attempt"
    failures = events.of("failure", "impl")
    assert failures[0]["category"] == "verification_failed"
    assert all(f["category"] != "environment_error" for f in failures)


class IdTakingExecutor(Executor):
    """An executor that asks for the run id and the node id (``OpenCodeExecutor`` does)."""

    def __init__(self, behaviour: dict[tuple[str, str], str]) -> None:
        super().__init__(behaviour, delay=0)
        self.ids: list[tuple[str, str, str]] = []

    async def run(  # type: ignore[override]
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> WorkerTerminal:
        self.ids.append((route_id, str(run_id), str(node_id)))
        return await super().run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )


async def test_the_runtime_gives_the_executor_the_run_id_and_the_node_id(repo: Path) -> None:
    """The run id is the run directory's name, the id the run receipt and serve's receipts show."""
    graph = WorkGraph("g", (node("a"), node("b")), max_parallel=2)
    ex = IdTakingExecutor({("a", "cc/s"): "quota"})
    rt, _ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert rt.run_dir.name == "run1"
    # Node a was reassigned after its first route failed: each attempt carries the same ids.
    assert sorted(ex.ids) == [("cc/s", "run1", "a"), ("cc/s", "run1", "b"), ("cx/g", "run1", "a")]


async def test_an_executor_without_the_id_keywords_is_called_exactly_as_before(repo: Path) -> None:
    graph = WorkGraph("g", (node("a"),))
    ex = Executor({})  # a strict signature: a stray keyword would raise TypeError
    rt, _ev, _ = make(repo, graph, ex, ["cc/s"])
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert ex.calls == [("a", "cc/s")]


class AssignmentRecordingExecutor(Executor):
    """Node ``a`` is served under a waiver (its terminal says so); node ``b`` signs nothing."""

    RECORD: ClassVar[dict[str, Any]] = {
        "assignment_digest": "c" * 64,
        "serve_receipts": {
            "status": "read",
            "reason": None,
            "requests": 2,
            "requests_waived": 2,
            "requirement_waivers": [
                {"requirement": "streaming", "reason": "verified_worker_assignment"}
            ],
        },
    }

    async def run(  # type: ignore[override]
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        terminal = await super().run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )
        if prompt.startswith("a:"):
            return replace(terminal, worker_assignment=self.RECORD)
        return terminal


async def test_the_waiver_serve_recorded_reaches_the_run_receipt_for_the_node_that_had_it(
    repo: Path,
) -> None:
    """The issue's own acceptance: a node whose attempt was served under the waiver carries it in
    ``receipt.json``, and a node whose attempt was not does not.  Run through the real runtime
    and a real event log, so the terminal event, the attempt file and the receipt all agree."""
    from verdict.orchestration.receipt import EventLog, build_run_receipt

    graph = WorkGraph("g", (node("a"), node("b")), max_parallel=2)
    run_dir = repo.parent / "run1"
    run_dir.mkdir()
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id="run1", goal="g")
    runtime = DagRuntime(
        repo=repo,
        run_dir=run_dir,
        graph=graph,
        selector=Selector(["cc/s"]),
        executor=AssignmentRecordingExecutor({}, delay=0),
        classifier=Classifier(),
        events=log,
        prompt_for=lambda n, cwd: f"{n.node_id}: {n.objective}",
        reviewer=Reviewer(),
        policy=RuntimePolicy(),
        now=lambda: NOW,
    )
    result = await runtime.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason

    terminals = {e.node_id: e.data for e in log.read() if e.type == "terminal"}
    assert terminals["a"]["worker_assignment"] == AssignmentRecordingExecutor.RECORD
    assert "worker_assignment" not in terminals["b"]

    attempt_file = json.loads((run_dir / "attempts" / "a-a1.json").read_text())
    assert attempt_file["worker_assignment"] == AssignmentRecordingExecutor.RECORD
    assert "worker_assignment" not in json.loads((run_dir / "attempts" / "b-a1.json").read_text())

    receipt = build_run_receipt(run_dir)
    by_node = {n["node_id"]: n for n in receipt["nodes"]}
    (served,) = by_node["a"]["attempts"]
    (plain,) = by_node["b"]["attempts"]
    assert served["worker_assignment"] == AssignmentRecordingExecutor.RECORD
    assert served["worker_assignment"]["serve_receipts"]["requirement_waivers"] == [
        {"requirement": "streaming", "reason": "verified_worker_assignment"}
    ]
    assert "worker_assignment" not in plain


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize(
    ("message", "category"),
    [("Insufficient balance", "payment_required"), ("Unsupported model", "unsupported")],
)
async def test_provider_error_reroutes_before_verification(
    repo: Path, ok: bool, message: str, category: str
) -> None:
    from verdict.orchestration.recovery import FailureIntelligence

    routes: list[str] = []

    class ProviderError(Executor):
        async def run(
            self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
        ) -> WorkerTerminal:
            routes.append(route_id)
            if len(routes) == 1:
                return WorkerTerminal(
                    ok=ok,
                    status_code=200 if ok else None,
                    model=route_id,
                    output=message if ok else "",
                    error="" if ok else message,
                )
            return await super().run(
                prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
            )

    rt, ev, _ = make(
        repo,
        WorkGraph("g", (node("a"),)),
        ProviderError({}),
        ["cc/s", "cx/g"],
        max_attempts_per_node=2,
    )
    rt.classifier = FailureIntelligence()
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE
    assert routes == ["cc/s", "cx/g"]
    assert [f["category"] for f in ev.of("failure", "a")] == [category]


def test_provider_error_policy_status_ignores_worker_prose() -> None:
    from verdict.orchestration.recovery import provider_error_policy_status

    assert not provider_error_policy_status("Added a test for insufficient balance.")
    assert not provider_error_policy_status("Unsupported model\nRESULT: DONE")


@pytest.mark.asyncio
async def test_preflight_refusal_excludes_route_without_charging_worker(repo: Path) -> None:
    from verdict.orchestration.model_preflight import PreflightResult

    graph = WorkGraph("g", (node("a"),))
    ex = Executor({}, delay=0.01)
    rt, ev, _ = make(repo, graph, ex, ["cc/s"])

    async def refuse(*_args: Any, **_kwargs: Any) -> PreflightResult:
        return PreflightResult(
            "probe_contract_refused",
            False,
            ("required_tool_missing",),
            "cc/s",
            "2026-12-27T04:00:00Z",
            None,
        )

    import verdict.orchestration.model_preflight as preflight

    original = preflight.qualify_before_dispatch
    preflight.qualify_before_dispatch = refuse
    try:
        result = await rt.run()
    finally:
        preflight.qualify_before_dispatch = original
    assert result.outcome is RunOutcome.BLOCKED
    assert ex.calls == []
    assert result.nodes["a"].attempt == 0
    assert ev.of("preflight")[0]["route_id"] == "cc/s"
    assert (
        not list((repo.parent / "worktrees").glob("a-a*"))
        if (repo.parent / "worktrees").exists()
        else True
    )
    assert ev.of("dispatch") == []


@pytest.mark.asyncio
async def test_preflight_quota_refusal_stops_without_trying_next_route(repo: Path) -> None:
    from verdict.orchestration.model_preflight import PreflightResult

    graph = WorkGraph("g", (node("a"),))
    ex = Executor({}, delay=0.01)
    rt, _, _ = make(repo, graph, ex, ["cc/s", "cx/g"])
    result = PreflightResult(
        "probe_quota_refused",
        False,
        ("quota_reset_required",),
        "cc/s",
        "2026-12-27T04:00:00Z",
        None,
        60,
    )

    async def qualify(*_args: Any, **_kwargs: Any) -> PreflightResult:
        return result

    import verdict.orchestration.model_preflight as preflight

    original = preflight.qualify_before_dispatch
    preflight.qualify_before_dispatch = qualify
    try:
        outcome = await rt.run()
    finally:
        preflight.qualify_before_dispatch = original
    assert outcome.outcome is RunOutcome.BLOCKED
    assert ex.calls == []


@pytest.mark.asyncio
async def test_a_passing_preflight_records_its_proof_before_dispatch(repo: Path) -> None:
    rt, ev, _ = make(repo, WorkGraph("g", (node("a"),)), Executor({}, delay=0.01), ["cc/s"])
    await rt.run()
    proof = ev.of("preflight")[0]
    assert proof["passed"] is True
    assert proof["route_id"] == "cc/s"
    assert proof["contract_digest"] and proof["expires_at"] > proof["observed_at"]
    assert ev.of("dispatch")


@pytest.mark.asyncio
async def test_proof_that_expires_in_the_slot_queue_is_renewed_on_the_same_route(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.orchestration.model_preflight as preflight

    # A minute of margin plus 3 seconds: enough to start, gone after waiting for the slot.
    monkeypatch.setattr(preflight, "PREFLIGHT_TTL", timedelta(seconds=63))
    graph = WorkGraph("g", (node("a"), node("b")))
    ex = Executor({}, delay=4)
    rt, ev, _ = make(repo, graph, ex, ["cc/s", "cx/g"], max_parallel=1)
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    waited = [row for row in ev.of("preflight") if row["category"] == "qualification_expired"]
    assert waited, "the second node must have outwaited its proof"
    late = waited[0]
    assert [route for name, route in ex.calls if name == late["node_id"]] == [late["route_id"]]


def _records(events: Any, graph: WorkGraph) -> list[dict[str, Any]]:
    from types import SimpleNamespace

    from verdict.orchestration.receipt import _node_record

    return [
        _node_record(
            item.node_id,
            item.kind.value,
            [
                SimpleNamespace(
                    type=row["type"],
                    node_id=item.node_id,
                    seq=seq,
                    ts="",
                    data={k: v for k, v in row.items() if k not in ("type", "node_id")},
                )
                for seq, row in enumerate(events.rows)
                if row["node_id"] == item.node_id
            ],
        )
        for item in graph.nodes
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("refused", "research_first"), [("a", False), ("a", True), ("r", True)])
@pytest.mark.parametrize(
    ("category", "routes"),
    [
        ("probe_quota_refused", 1),
        ("harness_configuration", 1),
        ("probe_contract_refused", 1),
        ("probe_contract_refused", 8),
    ],
)
async def test_receipt_says_preflight_refused_only_when_no_worker_ran(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    category: str,
    routes: int,
    refused: str,
    research_first: bool,
) -> None:
    """The story controller voids the EXECUTE debit on that reason, so it must be true."""
    import verdict.orchestration.model_preflight as preflight
    from verdict.orchestration.receipt import RECEIPT_SCHEMA, completion_verdict

    nodes = (
        (node("r", kind=NodeKind.RESEARCH), node("a", ("r",))) if research_first else (node("a"),)
    )
    graph = WorkGraph("g", nodes)
    ex = Executor({}, delay=0.01)
    rt, ev, _ = make(repo, graph, ex, [f"cc/s{i}" for i in range(routes)])
    qualify = preflight.qualify_before_dispatch

    async def refuse(executor: Any, **kwargs: Any) -> Any:
        if kwargs["node_id"] != refused:
            return await qualify(executor, **kwargs)
        contract = preflight.contract_for_executor(
            executor, route_id=kwargs["route_id"], phase="worker", prompt="", tools=True
        )
        return preflight._fail(contract, category, preflight._clock_now(None))

    monkeypatch.setattr(preflight, "qualify_before_dispatch", refuse)
    await rt.run()
    records = _records(ev, graph)
    worker_ran = research_first and refused == "a"
    _, reason = completion_verdict(
        {"schema": RECEIPT_SCHEMA, "claimed_outcome": "BLOCKED", "nodes": records}
    )
    assert records[-1]["attempts"] == []
    assert records[-1]["final_state"] == "BLOCKED"
    assert len(ex.calls) == int(worker_ran)
    assert (reason == "preflight_refused") is not worker_ran


@pytest.mark.asyncio
async def test_a_busy_gateway_is_waited_out_on_the_same_route(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.orchestration.model_preflight as preflight
    from verdict.orchestration import runtime as runtime_mod

    graph = WorkGraph("g", (node("a"),))
    ex = Executor({}, delay=0.01)
    rt, ev, _ = make(repo, graph, ex, ["cc/s0", "cc/s1"])
    qualify = preflight.qualify_before_dispatch
    asked: list[str] = []
    waits: list[float] = []

    async def shed_once(executor: Any, **kwargs: Any) -> Any:
        asked.append(kwargs["route_id"])
        if len(asked) > 1:
            return await qualify(executor, **kwargs)
        contract = preflight.contract_for_executor(
            executor, route_id=kwargs["route_id"], phase="worker", prompt="", tools=True
        )
        response = SimpleNamespace(
            status_code=503, headers={"retry-after": "4"}, text='{"code":"chat_admission_busy"}'
        )
        answer = preflight.read_tool_reply(contract, response)
        return preflight.probe_route(contract, SimpleNamespace(probe=lambda _: answer))

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(preflight, "qualify_before_dispatch", shed_once)
    monkeypatch.setattr(runtime_mod, "_sleep", no_wait)
    await rt.run()
    assert asked[0] == asked[1]
    assert waits == [4]
    assert _records(ev, graph)[0]["final_state"] == "VALIDATED"


@pytest.mark.asyncio
async def test_a_busy_gateway_during_renewal_keeps_the_route(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.orchestration.model_preflight as preflight
    from verdict.orchestration import runtime as runtime_mod

    graph = WorkGraph("g", (node("a"),))
    ex = Executor({}, delay=0.01)
    rt, ev, _ = make(repo, graph, ex, ["cc/s0", "cx/g"])
    qualify = preflight.qualify_before_dispatch
    asked: list[str] = []
    waits: list[float] = []

    async def shed_the_renewal(executor: Any, **kwargs: Any) -> Any:
        asked.append(kwargs["route_id"])
        passed = await qualify(executor, **kwargs)
        if len(asked) == 1:
            soon = datetime.now(timezone.utc) + timedelta(seconds=30)
            return replace(passed, expires_at=preflight._iso(soon))
        if len(asked) == 2:
            contract = preflight.contract_for_executor(
                executor, route_id=kwargs["route_id"], phase="worker", prompt="", tools=True
            )
            return preflight._fail(
                contract, preflight.GATEWAY_BUSY, preflight._clock_now(None), retry_after=4
            )
        return passed

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(preflight, "qualify_before_dispatch", shed_the_renewal)
    monkeypatch.setattr(runtime_mod, "_sleep", no_wait)
    await rt.run()
    assert len(set(asked)) == 1
    assert waits == [4]
    assert [route for _, route in ex.calls] == asked[:1]
    record = _records(ev, graph)[0]
    assert (record["final_state"], len(record["attempts"])) == ("VALIDATED", 1)


def test_a_send_refused_for_stale_proof_does_not_blame_the_route() -> None:
    from verdict.orchestration.recovery import FailureIntelligence

    failure = FailureIntelligence().classify(
        WorkerTerminal(ok=False, error="preflight_refused", model="cc/s0"),
        now=datetime.now(timezone.utc),
    )
    assert (failure.category, failure.scope, failure.cooldown_seconds) == (
        "preflight_refused",
        "none",
        0,
    )
