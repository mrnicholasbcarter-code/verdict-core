"""VERIFY stage wiring: receipt integrity, lineage, and sealed completion."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import signal
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from story_run_helpers import completed_events, reviewed_events, run_event
from test_orch_runtime import Classifier, Executor, Reviewer, Selector

from verdict.orchestration.contracts import WorkerTerminal, WorkGraph, WorkNode
from verdict.orchestration.deliver import DeliverPlan, plan_delivery
from verdict.orchestration.deliver_publish import CommandResult, run_command
from verdict.orchestration.deliver_service import deliver_run
from verdict.orchestration.receipt import (
    _read_bytes_nofollow,
    verify_run_receipt,
    verify_run_receipt_from_bytes,
    write_run_receipt,
)
from verdict.orchestration.run import GoldenRunResult, run_golden_path
from verdict.orchestration.runtime import RuntimePolicy
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import (
    build_ports,
    make_deliver_port,
    make_execute_port,
    make_plan_port,
    make_verify_port,
)

DIGEST = "b" * 64
APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "wire VERIFY"),),
)


def _graph() -> WorkGraph:
    return WorkGraph(
        goal="implement the approved widget story",
        nodes=(
            WorkNode(
                "widget",
                "Implement the approved widget change",
                owned_files=("pkg/widget.py",),
                verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
            ),
        ),
    )


def _init_repo(path: Path) -> None:
    path.mkdir()
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/acme/widgets.git"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)


class FakeIntake:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
            "labels": [],
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        authorize()
        return {"status": "accepted"}


def _plan_deps() -> dict[str, Any]:
    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "planner": lambda _ctx: _graph(),
    }


def _execute_deps() -> dict[str, Any]:
    def _runner(**kwargs: Any) -> GoldenRunResult:
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        events_path = run_dir / "events.jsonl"
        receipt_path = run_dir / "receipt.json"
        events_path.write_text(completed_events("f" * 40))
        receipt_path.write_text(
            json.dumps(
                {
                    "schema": "verdict.receipt.v1",
                    "run_id": kwargs["run_id"],
                    "claimed_outcome": "COMPLETE",
                    "events_digest": "sha256:" + ("c" * 64),
                    "integration": {"ok": True},
                    "review": {"status": "PASS"},
                }
            )
        )
        return GoldenRunResult(run_dir, "COMPLETE", "ok", receipt_path)

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "runner": _runner,
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }


def _verify_deps(**overrides: Any) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "receipt_verifier": lambda *_args: [],
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }
    deps.update(overrides)
    return deps


def _drive(
    repo: Path,
    home: Path,
    *,
    verify_port: Any | None = None,
    stop_at: StoryState = StoryState.VERIFY,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps())
    execute_port = make_execute_port(root=repo, home=home, issue=42, deps=_execute_deps())

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

    def dispatch(ctx: Any) -> StageResult | None:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        if ctx.state is StoryState.WAIT_APPROVAL:
            return StageResult(
                StoryEvent.DESIGN_APPROVED,
                {"merge_sha": APPROVAL.merge_sha, "design_digest": APPROVAL.design_digest},
            )
        if ctx.state is StoryState.PLAN:
            return plan_port(ctx)
        if ctx.state is StoryState.EXECUTE:
            return execute_port(ctx)
        if ctx.state is StoryState.VERIFY and verify_port is not None:
            return verify_port(ctx)
        return None

    stages: dict[StoryState, Any] = {
        StoryState.WAIT_APPROVAL: dispatch,
        StoryState.PLAN: dispatch,
        StoryState.EXECUTE: dispatch,
    }
    if verify_port is not None:
        stages[StoryState.VERIFY] = dispatch
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(10):
        result = advance(repo, 42, ports=ports)
        if result.state in {stop_at, StoryState.BLOCKED, StoryState.FAILED, StoryState.DELIVER}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_verify_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    verify = ports.stage(StoryState.VERIFY)
    assert not isinstance(verify, NotInstalled)
    assert callable(verify)


def test_verify_seals_matching_complete_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.DELIVER)
    assert result.state is StoryState.DELIVER
    sealed = next(entry for entry in ledger.fold() if entry.kind == "run_sealed")
    assert sealed.fields["integration_commit"] == "f" * 40
    assert sealed.fields["receipt_digest"].startswith("sha256:")
    assert sealed.fields["events_digest"].startswith("sha256:")


def test_verify_restart_does_not_reseal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, ledger = _drive(repo, home, stop_at=StoryState.VERIFY)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    receipt_digest = "sha256:" + hashlib.sha256((run_dir / "receipt.json").read_bytes()).hexdigest()
    events_digest = "sha256:" + hashlib.sha256((run_dir / "events.jsonl").read_bytes()).hexdigest()
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        lease.append(
            "run_sealed",
            {
                "integration_commit": "f" * 40,
                "receipt_digest": receipt_digest,
                "events_digest": events_digest,
            },
        )
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    second, ledger2 = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.DELIVER)
    assert first.story_id == second.story_id
    assert second.state is StoryState.DELIVER
    assert len([entry for entry in ledger2.fold() if entry.kind == "run_sealed"]) == 1


def test_verify_rejects_tampered_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    verify_port = make_verify_port(
        root=repo,
        home=home,
        issue=42,
        deps=_verify_deps(receipt_verifier=lambda *_args: ["events_digest mismatch"]),
    )
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "receipt_mismatch"
    assert not any(entry.kind == "run_sealed" for entry in ledger.fold())


def test_verify_rejects_incomplete_or_unrelated_receipt(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    verify_port = make_verify_port(
        root=repo,
        home=home,
        issue=42,
        deps=_verify_deps(
            completion_checker=lambda _receipt: ("BLOCKED", "cached unrelated result")
        ),
    )
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "verification_incomplete"


def test_verify_stale_approval_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    stale = SimpleNamespace(**{**APPROVAL.__dict__, "content_digest": "0" * 64})
    verify_port = make_verify_port(
        root=repo,
        home=home,
        issue=42,
        deps=_verify_deps(design_checker=lambda **_kwargs: (stale, None)),
    )
    result, _ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED


async def _write_widget(_prompt: str, *, route_id: str, cwd: Path, **_kw: Any) -> WorkerTerminal:
    (cwd / "pkg").mkdir(exist_ok=True)
    (cwd / "pkg/widget.py").write_text("")
    return WorkerTerminal(ok=True, output="RESULT: DONE", model=route_id, stop_reason="stop")


def _real_run(**kwargs: Any) -> GoldenRunResult:
    """The real orchestrator, git, event log and receipt; only the models are scripted."""
    kwargs.pop("execution_base")
    executor = Executor({})
    executor.run = _write_widget  # type: ignore[method-assign, assignment]
    return asyncio.run(
        run_golden_path(
            **kwargs,
            selector=Selector(["cc/worker"]),
            executor=executor,
            classifier=Classifier(),
            reviewer=Reviewer(),
            policy=RuntimePolicy(require_review=True),
        )
    )


@pytest.mark.parametrize("resumed", [False, True])
def test_a_real_run_passes_verify_with_the_commit_delivery_will_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resumed: bool
) -> None:
    """With the real receipt verifier, even when both files change after VERIFY read them."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.org")
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    _init_repo(repo)
    graph = _graph()
    node = replace(graph.nodes[0], verification_command=("test", "-f", "pkg/widget.py"))
    approved = {"design_checker": lambda **_kw: (APPROVAL, None), "change_id": APPROVAL.change_id}
    monkeypatch.setattr(f"{__name__}._graph", lambda: replace(graph, nodes=(node,)))
    monkeypatch.setattr(f"{__name__}._execute_deps", lambda: approved | {"runner": _real_run})
    snapshots: list[bytes] = []
    receipts: list[bytes] = []

    def read_then_resume(path: Path) -> bytes:
        raw = path.read_bytes()
        if path.name == "events.jsonl":
            snapshots.append(raw)
            if resumed:
                path.write_bytes(raw + _finished(10**6, "a" * 40))
        else:
            receipts.append(raw)
            if resumed:
                path.write_bytes(b"{}")
        return raw

    monkeypatch.setattr(
        "verdict.story_lifecycle.verify_stage._read_bytes_nofollow", read_then_resume
    )
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=approved)
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.DELIVER)
    assert result.state is StoryState.DELIVER
    sealed = next(e.fields for e in ledger.fold() if e.kind == "run_sealed")
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / result.story_id
    assert (len(snapshots), len(receipts)) == (1, 1)
    assert sealed["receipt_digest"] == "sha256:" + hashlib.sha256(receipts[0]).hexdigest()
    (run_dir / "receipt.json").write_bytes(receipts[0])
    assert sealed["events_digest"] == "sha256:" + hashlib.sha256(snapshots[0]).hexdigest()
    (run_dir / "events.jsonl").write_bytes(snapshots[0])
    pushes: list[str] = []

    def publish(argv: Any, cwd: Any = None, **_kwargs: Any) -> CommandResult:
        """Real local git; nothing leaves the machine, and the push is refused."""
        if argv[0] == "gh" or "ls-remote" in argv:
            return CommandResult(0, "[]" if argv[0] == "gh" else "")
        if "push" in argv:
            pushes.append(argv[-1])
            return CommandResult(1, "", "push refused")
        return run_command(argv, cwd)

    publish.holds_push_lock = True  # type: ignore[attr-defined]

    # A commit DELIVER could check out, so only the seal stops it from being pushed.
    other = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert other != sealed["integration_commit"]

    planned: list[Any] = []

    def plan_then_resume(request: Any) -> Any:
        plan = plan_delivery(request)
        later = _integrated(10**6, other) + _finished(10**6 + 1, other)
        (run_dir / "events.jsonl").write_bytes(snapshots[0] + later)
        write_run_receipt(run_dir)
        changed = plan_delivery(request)
        planned.extend([plan, changed])
        return plan

    if resumed:
        monkeypatch.setattr("verdict.story_lifecycle.deliver_stage.plan_delivery", plan_then_resume)
    deliver_port = make_deliver_port(
        root=repo,
        home=home,
        issue=42,
        deps=approved
        | {"deliverer": functools.partial(deliver_run, runner=publish), "reviewer": object()},
    )
    ports = Ports(
        FakeIntake(resolve_repository(repo).repository),
        home,
        lambda _story_id: None,
        resolver=resolve_repository,
        stages={StoryState.DELIVER: deliver_port},
    )
    assert advance(repo, 42, ports=ports).state is StoryState.BLOCKED
    block = next(e for e in reversed(ledger.fold()) if e.kind == "transition")
    if resumed:
        # DELIVER swallows errors from its first plan, so check the race setup out here.
        assert all(isinstance(plan, DeliverPlan) for plan in planned)
        commits = [plan.integration_commit for plan in planned]
        assert commits == [sealed["integration_commit"], other]
        assert block.fields["reason"] == "receipt_mismatch"
        assert pushes == []
        return
    assert block.fields["reason"] == "push_failed"
    assert [spec.split(":")[0] for spec in pushes] == [sealed["integration_commit"]]
    git = ["git", "cat-file", "-t", sealed["integration_commit"]]
    assert subprocess.check_output(git, cwd=repo, text=True) == "commit\n"


def test_verify_checks_a_real_receipt_against_its_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXECUTE recorded these very files, so only the receipt check can see the mismatch."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.org")
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    _init_repo(repo)
    graph = _graph()
    node = replace(graph.nodes[0], verification_command=("test", "-f", "pkg/widget.py"))
    approved = {"design_checker": lambda **_kw: (APPROVAL, None), "change_id": APPROVAL.change_id}

    def run_then_forge(**kwargs: Any) -> GoldenRunResult:
        done = _real_run(**kwargs)
        receipt = json.loads((done.run_dir / "receipt.json").read_bytes())
        receipt["nodes"][0]["attempts"] = []
        (done.run_dir / "receipt.json").write_text(json.dumps(receipt))
        return done

    monkeypatch.setattr(f"{__name__}._graph", lambda: replace(graph, nodes=(node,)))
    monkeypatch.setattr(f"{__name__}._execute_deps", lambda: approved | {"runner": run_then_forge})
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=approved)
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(e for e in reversed(ledger.fold()) if e.kind == "transition")
    assert (block.fields["from"], block.fields["reason"]) == ("VERIFY", "receipt_mismatch")
    assert not any(e.kind == "run_sealed" for e in ledger.fold())


# Each step below takes ten sequence numbers, so an integration has room for its checks.
def _finished(seq: int, commit: str | None, outcome: str = "COMPLETE") -> bytes:
    data = {"outcome": outcome} | ({"integration_ref": commit} if commit else {})
    return run_event(seq * 10, "run_finished", **data).encode()


def _started(seq: int, run_id: str = "") -> bytes:
    return run_event(seq * 10, "run_started", **({"run_id": run_id} if run_id else {})).encode()


def _integrated(seq: int, commit: Any = "f" * 40) -> bytes:
    return reviewed_events(seq * 10, commit).encode()


def _checked(*steps: tuple[str, dict[str, Any]]) -> bytes:
    """A COMPLETE finish after exactly these events, the integration included."""
    log = "".join(run_event(seq, kind, **data) for seq, (kind, data) in enumerate(steps, 1))
    return log.encode() + _finished(9, "f" * 40)


_MERGE = ("integrate", {"ok": True, "commit": "f" * 40})
_BARRIER = ("barrier", {"name": "integration", "ok": True})
_REVIEW = ("review", {"status": "PASS", "blocking": 0})


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(_finished(1, None), id="only-in-receipt"),
        pytest.param(_finished(1, "f" * 40), id="not-integrated"),
        pytest.param(_integrated(1, "not-a-commit") + _finished(2, None), id="not-a-commit"),
        pytest.param(
            _integrated(1) + _finished(2, "REF").replace(b'"REF"', b'{"commit": "x"}'),
            id="malformed-finish",
        ),
        pytest.param(_integrated(1) + _finished(2, "a" * 40), id="finished-with-another-commit"),
        *(
            pytest.param(
                _integrated(1) + _integrated(2, commit) + _finished(3, None),
                id=f"last-integration-{commit!r}",
            )
            for commit in (" ", None, 7)
        ),
        pytest.param(_integrated(1), id="never-finished"),
        pytest.param(
            _integrated(1) + _finished(2, "f" * 40) + _integrated(3, "a" * 40),
            id="integrated-after-finish",
        ),
        pytest.param(_integrated(1) + _finished(2, "f" * 40, "BLOCKED"), id="finished-blocked"),
        pytest.param(
            _integrated(1) + _finished(2, "f" * 40) + _finished(3, "f" * 40, "BLOCKED"),
            id="blocked-after-resume",
        ),
        pytest.param(
            _integrated(1) + _finished(2, "f" * 40) + _started(3), id="resume-not-finished"
        ),
        *(
            pytest.param(
                _integrated(1) + _started(2) + _finished(3, commit),
                id=f"integrated-by-earlier-attempt-{commit is not None}",
            )
            for commit in (None, "f" * 40, "a" * 40)
        ),
        pytest.param(
            _started(1, "story") + _started(2, "other") + _integrated(3) + _finished(4, "f" * 40),
            id="resumed-as-another-run",
        ),
        pytest.param(
            _integrated(1) + _finished(2, "f" * 40).replace(b'"seq": 20', b'"seq": 1e999'),
            id="infinite-seq",
        ),
        *(
            pytest.param(
                _checked(("integrate", {"ok": ok, "commit": "f" * 40}), _BARRIER, _REVIEW),
                id=f"integration-ok-{ok!r}",
            )
            for ok in (False, None, "yes")
        ),
        pytest.param(
            _checked(("integrate", {"commit": "f" * 40}), _BARRIER, _REVIEW),
            id="integration-ok-missing",
        ),
        pytest.param(_checked(_MERGE, _REVIEW), id="no-barrier"),
        pytest.param(_checked(_MERGE, _BARRIER), id="no-review"),
        pytest.param(_checked(_BARRIER, _MERGE, _REVIEW), id="barrier-before-integration"),
        pytest.param(_checked(_MERGE, _REVIEW, _BARRIER), id="review-before-barrier"),
        pytest.param(
            _checked(_MERGE, _BARRIER, _REVIEW, _MERGE), id="integrated-again-without-checks"
        ),
        pytest.param(
            _checked(_MERGE, ("barrier", {"name": "no_change", "ok": True}), _REVIEW),
            id="another-barrier",
        ),
        *(
            pytest.param(
                _checked(_MERGE, _BARRIER, ("barrier", {"name": "integration", "ok": ok}), _REVIEW),
                id=f"last-barrier-{ok!r}",
            )
            for ok in (False, None, "yes")
        ),
        *(
            pytest.param(
                _checked(_MERGE, _BARRIER, _REVIEW, ("review", last)), id=f"last-review-{name}"
            )
            for name, last in (
                ("error", {"status": "ERROR", "blocking": 0}),
                ("blocking", {"status": "PASS", "blocking": 1}),
                ("no-status", {"blocking": 0}),
                ("no-count", {"status": "PASS"}),
                ("null-count", {"status": "PASS", "blocking": None}),
                ("false-count", {"status": "PASS", "blocking": False}),
                ("float-count", {"status": "PASS", "blocking": 0.0}),
            )
        ),
        pytest.param(
            _integrated(1)
            + _finished(2, "f" * 40)[:-3]
            + b', "deep": '
            + b"[" * 10**5
            + b"]" * 10**5
            + b"}}\n",
            id="deep-event",
        ),
    ],
)
def test_verify_blocks_a_run_without_a_completed_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: bytes
) -> None:
    """DELIVER publishes only the commit of a COMPLETE finish, so VERIFY seals nothing else."""
    deps = _execute_deps()
    write_run = deps["runner"]

    def runner(**kwargs: Any) -> GoldenRunResult:
        done = write_run(**kwargs)
        (done.run_dir / "events.jsonl").write_bytes(events)
        receipt_path = done.run_dir / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["integration"]["commit"] = "f" * 40
        receipt_path.write_text(json.dumps(receipt))
        return done

    monkeypatch.setattr(f"{__name__}._execute_deps", lambda: deps | {"runner": runner})
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "verification_incomplete"
    assert not any(entry.kind == "run_sealed" for entry in ledger.fold())


@pytest.mark.parametrize("dropped", ["barrier", "review"])
def test_verify_needs_the_checks_of_a_real_run_in_its_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dropped: str
) -> None:
    """The log lost a check before EXECUTE recorded it, and the rebuilt receipt verifies."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.org")
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    _init_repo(repo)
    graph = _graph()
    node = replace(graph.nodes[0], verification_command=("test", "-f", "pkg/widget.py"))
    approved = {"design_checker": lambda **_kw: (APPROVAL, None), "change_id": APPROVAL.change_id}
    problems: list[list[str]] = []

    def run_then_drop(**kwargs: Any) -> GoldenRunResult:
        done = _real_run(**kwargs)
        log = done.run_dir / "events.jsonl"
        lines = log.read_text().splitlines(keepends=True)
        kept = [
            line
            for line in lines
            if json.loads(line)["type"] != dropped
            or json.loads(line)["data"].get("name", "integration") != "integration"
        ]
        assert len(kept) == len(lines) - 1
        log.write_text("".join(kept))
        write_run_receipt(done.run_dir)
        problems.append(verify_run_receipt(done.run_dir, repair=False))
        return done

    monkeypatch.setattr(f"{__name__}._graph", lambda: replace(graph, nodes=(node,)))
    monkeypatch.setattr(f"{__name__}._execute_deps", lambda: approved | {"runner": run_then_drop})
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=approved)
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert problems == [[]]
    assert result.state is StoryState.BLOCKED
    block = next(e for e in reversed(ledger.fold()) if e.kind == "transition")
    assert (block.fields["from"], block.fields["reason"]) == ("VERIFY", "verification_incomplete")
    assert not any(e.kind == "run_sealed" for e in ledger.fold())


def test_verify_blocks_an_event_payload_the_receipt_cannot_be_rebuilt_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the real verifier: every digest matches, but rebuilding the receipt raises."""
    deps = _execute_deps()
    write_run = deps["runner"]
    withdrawn = {"seq": 1, "at": "t", "type": "pack_withdraw", "data": {"item_ids": 7}}
    events = json.dumps(withdrawn).encode() + b"\n" + _finished(2, "f" * 40)

    def runner(**kwargs: Any) -> GoldenRunResult:
        done = write_run(**kwargs)
        (done.run_dir / "events.jsonl").write_bytes(events)
        receipt_path = done.run_dir / "receipt.json"
        digest = "sha256:" + hashlib.sha256(events).hexdigest()
        receipt = json.loads(receipt_path.read_text()) | {"events_digest": digest}
        receipt_path.write_text(json.dumps(receipt))
        return done

    monkeypatch.setattr(f"{__name__}._execute_deps", lambda: deps | {"runner": runner})
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    verify_deps = _verify_deps()
    del verify_deps["receipt_verifier"]
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=verify_deps)
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "receipt_unverifiable"
    assert not any(entry.kind == "run_sealed" for entry in ledger.fold())


def test_verify_says_when_the_check_itself_failed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)

    def broken(*_args: Any) -> list[str]:
        raise OSError("disk")

    verify_port = make_verify_port(
        root=repo, home=home, issue=42, deps=_verify_deps(receipt_verifier=broken)
    )
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "receipt_unverifiable"
    assert "raised OSError" in caplog.text


@pytest.mark.parametrize("name", ["graph.json", "review.json"])
def test_receipt_check_does_not_hang_on_a_fifo_beside_the_log(tmp_path: Path, name: str) -> None:
    os.mkfifo(tmp_path / name)
    events = _finished(1, None, "BLOCKED")  # A run without a plan still reads both files.
    receipt = json.dumps({"schema": "verdict.receipt.v1"}).encode()

    def hung(*_args: Any) -> None:
        raise AssertionError("the receipt check hung on a FIFO")

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(20)
    try:
        problems = verify_run_receipt_from_bytes(receipt, events, tmp_path)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert any(f"cannot read {name}: not a regular file" in problem for problem in problems)


def test_verify_blocks_a_receipt_nested_too_deep_to_parse(tmp_path: Path) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    first, _ledger = _drive(repo, home)
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / first.story_id
    deep = b'{"nodes": ' + b"[" * 10**5 + b"]" * 10**5 + b"}"
    (run_dir / "receipt.json").write_bytes(deep)
    events = (run_dir / "events.jsonl").read_bytes()
    problems = verify_run_receipt_from_bytes(deep, events, run_dir)
    assert len(problems) == 1 and problems[0].startswith("cannot read receipt.json")
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "verification_incomplete"


def test_verify_hands_an_override_the_bytes_it_seals(tmp_path: Path) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    checked: list[str] = []

    def verifier(receipt: bytes, events: bytes, run_dir: Path) -> list[str]:
        with (run_dir / "events.jsonl").open("ab") as stream:
            stream.write(_finished(2, "a" * 40))
        with (run_dir / "receipt.json").open("ab") as stream:
            stream.write(b"\n")
        checked.extend("sha256:" + hashlib.sha256(raw).hexdigest() for raw in (receipt, events))
        return []

    verify_port = make_verify_port(
        root=repo, home=home, issue=42, deps=_verify_deps(receipt_verifier=verifier)
    )
    result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.DELIVER)
    assert result.state is StoryState.DELIVER
    sealed = next(entry.fields for entry in ledger.fold() if entry.kind == "run_sealed")
    assert sealed["integration_commit"] == "f" * 40
    assert [sealed["receipt_digest"], sealed["events_digest"]] == checked


@pytest.mark.parametrize("name", ["receipt.json", "events.jsonl"])
def test_verify_does_not_hang_on_a_fifo_swapped_in_before_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    first, _ledger = _drive(repo, home)
    artifact = home / "repos" / resolve_repository(repo).key / "runs" / first.story_id / name

    swapped: list[Path] = []

    def swap_then_read(path: Path) -> bytes:
        if path == artifact:
            artifact.unlink()
            os.mkfifo(artifact)
            swapped.append(path)
        return _read_bytes_nofollow(path)

    monkeypatch.setattr("verdict.story_lifecycle.verify_stage._read_bytes_nofollow", swap_then_read)

    def hung(*_args: Any) -> None:
        raise AssertionError("VERIFY hung on a FIFO")

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(20)
    try:
        verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
        result, ledger = _drive(repo, home, verify_port=verify_port, stop_at=StoryState.BLOCKED)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert swapped == [artifact]
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "verification_incomplete"
