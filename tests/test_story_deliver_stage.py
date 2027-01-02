"""DELIVER stage wiring: sealed binding, effect intent, and hands-off publication."""

from __future__ import annotations

import fcntl
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from story_run_helpers import completed_events

from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    DELIVERY_SCHEMA,
    DeliverOutcome,
    DeliverStatus,
    read_delivery_record,
)
from verdict.orchestration.run import GoldenRunResult
from verdict.paths import verdict_home
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance, clear_block
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState, transition
from verdict.story_lifecycle.recovery import pending_intents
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
    tasks_fingerprint=(("1.1", False, "wire DELIVER"),),
)
PR_URL = "https://github.com/acme/widgets/pull/99"
BRANCH = "verdict/issue-42"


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


def _write_delivery(
    run_dir: Path, *, story_id: str, issue: int = 42, ready: bool = False, **changed: Any
) -> None:
    payload = {
        "schema": DELIVERY_SCHEMA,
        "run_id": story_id,
        "issue_number": issue,
        "pr_url": PR_URL,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": "f" * 40,
        "receipt_digest": "sha256:"
        + hashlib.sha256((run_dir / "receipt.json").read_bytes()).hexdigest(),
        "events_digest": "sha256:"
        + hashlib.sha256((run_dir / "events.jsonl").read_bytes()).hexdigest(),
        "delivered_at": "2026-12-25T00:00:00Z",
        "created": True,
        "ready": ready,
        "binding": "bound",
        "repository": "acme/widgets",
    } | changed
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    (run_dir / DELIVERY_FILE).write_bytes(raw)
    (run_dir / DELIVERY_DIGEST_FILE).write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )


def _deliver_deps(calls: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    def _deliverer(request: Any, *, read_run_binding: Any, reviewer: Any = None) -> DeliverOutcome:
        binding = read_run_binding(Path(request.run_dir).name)
        calls.append(
            {
                "run_dir": Path(request.run_dir),
                "issue_number": request.issue_number,
                "repository": request.repository,
                "content_digest": request.content_digest,
                "run_ready_gate": request.run_ready_gate,
                "manual_unbound": request.manual_unbound,
                "sealed_run": request.sealed_run,
                "binding": binding,
                "reviewer": reviewer,
            }
        )
        if binding is None:
            return DeliverOutcome(
                DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
            )
        _write_delivery(Path(request.run_dir), story_id=Path(request.run_dir).name, ready=True)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            pr_url=PR_URL,
            branch=BRANCH,
            integration_commit="f" * 40,
            run_id=Path(request.run_dir).name,
            created=True,
            ready=True,
        )

    deps: dict[str, Any] = {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "deliverer": _deliverer,
    }
    deps.update(overrides)
    return deps


def _drive(
    repo: Path,
    home: Path,
    *,
    deliver_port: Any | None = None,
    stop_at: StoryState = StoryState.DELIVER,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps())
    execute_port = make_execute_port(root=repo, home=home, issue=42, deps=_execute_deps())
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())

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
        if ctx.state is StoryState.VERIFY:
            return verify_port(ctx)
        if ctx.state is StoryState.DELIVER and deliver_port is not None:
            return deliver_port(ctx)
        return None

    stages: dict[StoryState, Any] = {
        StoryState.WAIT_APPROVAL: dispatch,
        StoryState.PLAN: dispatch,
        StoryState.EXECUTE: dispatch,
        StoryState.VERIFY: dispatch,
    }
    if deliver_port is not None:
        stages[StoryState.DELIVER] = dispatch
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(12):
        result = advance(repo, 42, ports=ports)
        if result.state in {stop_at, StoryState.BLOCKED, StoryState.FAILED, StoryState.WAIT_CHECKS}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_deliver_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    deliver = ports.stage(StoryState.DELIVER)
    assert not isinstance(deliver, NotInstalled)
    assert callable(deliver)


def test_deliver_publishes_bound_run_and_records_intent(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    deliver_port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    result, ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert len(calls) == 1
    assert calls[0]["binding"] is not None
    assert calls[0]["binding"]["run_id"] == result.story_id
    assert calls[0]["content_digest"] == DIGEST
    assert calls[0]["run_ready_gate"] is True
    assert calls[0]["manual_unbound"] is False
    seal = next(entry.fields for entry in ledger.fold() if entry.kind == "run_sealed")
    assert calls[0]["sealed_run"] == (
        seal["integration_commit"],
        seal["receipt_digest"],
        seal["events_digest"],
    )
    kinds = [entry.kind for entry in ledger.fold()]
    assert "intent" in kinds
    intent = next(
        entry
        for entry in ledger.fold()
        if entry.kind == "intent" and entry.fields.get("effect_kind") == "deliver_publish"
    )
    assert intent.fields["retry_safety"] == "local-proven-by-death"
    published = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "delivery_published"
    )
    assert published.fields["evidence"]["pr_url"] == PR_URL


def test_deliver_stage_supplies_cross_family_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.story_lifecycle import deliver_stage

    plan = SimpleNamespace(review=SimpleNamespace(level="route", implementer_families=("claude",)))
    monkeypatch.setattr(deliver_stage, "DeliverPlan", SimpleNamespace)
    monkeypatch.setattr(deliver_stage, "plan_delivery", lambda _request: plan)
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    reviewer = object()
    deliver_port = build_ports(
        42,
        root=repo,
        home=home,
        live_specify=True,
        live_deps_override={},
        deliver_deps_override=_deliver_deps(calls, reviewer=reviewer),
    ).stage(StoryState.DELIVER)
    result, _ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert calls[0]["reviewer"] is reviewer


def test_deliver_stage_missing_reviewer_blocks_before_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.story_lifecycle import deliver_stage

    plan = SimpleNamespace(review=SimpleNamespace(level="route", implementer_families=("claude",)))
    monkeypatch.setattr(deliver_stage, "DeliverPlan", SimpleNamespace)
    monkeypatch.setattr(deliver_stage, "plan_delivery", lambda _request: plan)
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    deliver_port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(calls, reviewer=None)
    )
    result, _ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    assert calls == []


def test_deliver_ready_gate_failure_blocks_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []

    def _gate_failure(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        calls.append({"run_ready_gate": request.run_ready_gate})
        _write_delivery(Path(request.run_dir), story_id=Path(request.run_dir).name)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            reason="",
            ready=False,
            ready_reason="ci_red",
            pr_url=PR_URL,
            branch=BRANCH,
            integration_commit="f" * 40,
            run_id=Path(request.run_dir).name,
        )

    deliver_port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(calls, deliverer=_gate_failure)
    )
    result, ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.BLOCKED)

    assert result.state is StoryState.BLOCKED
    assert calls == [{"run_ready_gate": True}]
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "ci_red"


def test_deliver_restart_does_not_republish(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    deliver_port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    first, _ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.WAIT_CHECKS)
    identity = resolve_repository(repo)

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        stages={StoryState.DELIVER: deliver_port, StoryState.WAIT_CHECKS: lambda _ctx: None},
    )
    second = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
    assert first.story_id == second.story_id
    assert first.state is StoryState.WAIT_CHECKS
    assert second.state is StoryState.WAIT_CHECKS
    assert len(calls) == 1
    assert (
        len(
            [
                entry
                for entry in ledger.fold()
                if entry.kind == "intent" and entry.fields.get("effect_kind") == "deliver_publish"
            ]
        )
        == 1
    )


def test_deliver_missing_binding_blocks_without_publication(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, ledger = _drive(repo, home, stop_at=StoryState.DELIVER)
    calls: list[dict[str, Any]] = []
    deliver_port = make_deliver_port(
        root=repo,
        home=home,
        issue=42,
        deps=_deliver_deps(calls, binding_reader=lambda _run_id: None),
    )
    result, ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.BLOCKED)
    assert first.state is StoryState.DELIVER
    assert result.state is StoryState.BLOCKED
    assert calls == []
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "run_binding_missing"


def test_deliver_stale_approval_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    stale = SimpleNamespace(**{**APPROVAL.__dict__, "content_digest": "0" * 64})
    deliver_port = make_deliver_port(
        root=repo,
        home=home,
        issue=42,
        deps=_deliver_deps(calls, design_checker=lambda **_kwargs: (stale, None)),
    )
    result, _ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    assert calls == []


def _crash_after_intent(tmp_path: Path) -> tuple[Path, Path]:
    """A DELIVER whose intent is on the ledger and whose dispatch never returned."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.DELIVER)
    assert first.state is StoryState.DELIVER

    def _crash(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        raise RuntimeError("crash_after_intent")

    crashing = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps([], deliverer=_crash)
    )
    with pytest.raises(RuntimeError, match="crash_after_intent"):
        _drive(repo, home, deliver_port=crashing, stop_at=StoryState.WAIT_CHECKS)
    return repo, home


def _intents(ledger: StageLedger) -> int:
    return sum(
        entry.kind == "intent" and entry.fields.get("effect_kind") == "deliver_publish"
        for entry in ledger.fold()
    )


def _push_lock(repo: Path, ledger_story: str) -> Any:
    """Hold the delivery run lock, as a push that outlived its launcher does."""
    directory = verdict_home().resolve() / "repos" / resolve_repository(repo).key / "deliver"
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / f"{ledger_story}.lock").open("a+b")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return handle


@pytest.mark.parametrize("dead_lease", [False, True])
def test_deliver_retries_once_when_the_earlier_push_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dead_lease: bool
) -> None:
    if dead_lease:  # a killed launcher never records its lease release
        with monkeypatch.context() as killed:
            killed.setattr(StoryLease, "release", lambda self: self._lock_file.close())
            repo, home = _crash_after_intent(tmp_path)
    else:
        repo, home = _crash_after_intent(tmp_path)
    calls: list[dict[str, Any]] = []
    port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert len(calls) == 1
    assert _intents(ledger) == 2
    assert dead_lease is any(e.fields.get("action") == "takeover" for e in ledger.fold())


def test_deliver_blocks_while_the_earlier_push_may_live_then_recovers(tmp_path: Path) -> None:
    repo, home = _crash_after_intent(tmp_path)
    story = f"story-42-{DIGEST[:12]}"
    calls: list[dict[str, Any]] = []
    port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    with _push_lock(repo, story):
        result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    assert calls == []
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "effect_unconfirmed"

    ports = Ports(
        FakeIntake(resolve_repository(repo).repository),
        home,
        lambda _story: None,
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        stages={},
    )
    clear_block(repo, 42, reason="push settled", ports=ports)
    result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert len(calls) == 1
    assert _intents(ledger) == 2


@pytest.mark.parametrize("crashed_first", [False, True])
@pytest.mark.parametrize("reason", ["delivery_in_progress", "delivery_protection_unavailable"])
def test_deliver_refused_before_publishing_is_not_recorded_as_done(
    tmp_path: Path, crashed_first: bool, reason: str
) -> None:
    """The lock can be taken between the retry proof and the dispatch."""
    if crashed_first:
        repo, home = _crash_after_intent(tmp_path)
    else:
        repo = tmp_path / "repo"
        _init_repo(repo)
        home = tmp_path / "home"

    def _refused(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        return DeliverOutcome(DeliverStatus.REFUSED, reason=reason, message=reason)

    refusing = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps([], deliverer=_refused)
    )
    result, ledger = _drive(repo, home, deliver_port=refusing, stop_at=StoryState.BLOCKED)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert (result.state, block.fields["reason"]) == (StoryState.BLOCKED, reason)
    assert "deliver_publish" not in {
        entry.fields["effect_kind"] for entry in pending_intents(ledger.fold())
    }

    ports = Ports(
        FakeIntake(resolve_repository(repo).repository),
        home,
        lambda _story: None,
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        stages={},
    )
    clear_block(repo, 42, reason="other delivery finished", ports=ports)
    calls: list[dict[str, Any]] = []
    port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    result, _ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is StoryState.WAIT_CHECKS
    assert len(calls) == 1


def test_deliver_does_not_retry_an_intent_recorded_without_retry_safety(tmp_path: Path) -> None:
    """An older release pushed without the lock descriptor: its intent is never retried."""
    from verdict.story_lifecycle import deliver_stage

    with pytest.MonkeyPatch.context() as older:
        older.setattr(deliver_stage, "DELIVER_RETRY_SAFETY", "none")
        repo, home = _crash_after_intent(tmp_path)
    calls: list[dict[str, Any]] = []
    port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))
    result, _ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    assert calls == []


def _shown(request: Any) -> Any:
    return read_delivery_record(Path(request.run_dir))


def _not_shown(_request: Any) -> None:
    return None


def _unreachable(_request: Any) -> None:
    raise OSError("GitHub did not answer")


@pytest.mark.parametrize(
    ("changed", "live"),
    [
        pytest.param({}, _shown, id="sealed-run"),
        pytest.param(None, _shown, id="another-receipt"),
        pytest.param({"branch": BRANCH + "0"}, _shown, id="another-branch"),
        pytest.param({"branch": ""}, _shown, id="no-branch"),
        pytest.param(
            {"pr_url": "https://github.com/acme/other/pull/99"}, _shown, id="another-repository"
        ),
        pytest.param({"pr_url": PR_URL + "/files"}, _shown, id="not-a-pr-url"),
        # The record matches in every field, but GitHub does not show it.
        pytest.param({}, _not_shown, id="not-shown-live"),
        pytest.param({}, _unreachable, id="github-unreachable"),
    ],
)
def test_deliver_crash_after_publication_adopts_only_the_sealed_run(
    tmp_path: Path, changed: dict[str, Any] | None, live: Any
) -> None:
    adopted = changed == {} and live is _shown
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, ledger = _drive(repo, home, stop_at=StoryState.DELIVER)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    calls: list[dict[str, Any]] = []

    def _publish_then_crash(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        calls.append({"run_dir": Path(request.run_dir)})
        if changed is None:
            (run_dir / "receipt.json").write_text("{}")
        _write_delivery(
            Path(request.run_dir), story_id=first.story_id, ready=True, **(changed or {})
        )
        raise RuntimeError("crash_after_publish")

    crashing = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(calls, deliverer=_publish_then_crash)
    )
    with pytest.raises(RuntimeError, match="crash_after_publish"):
        _drive(repo, home, deliver_port=crashing, stop_at=StoryState.WAIT_CHECKS)
    assert (run_dir / DELIVERY_FILE).is_file()
    recovered_calls: list[dict[str, Any]] = []
    recovered = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(recovered_calls, live_check=live)
    )
    result, ledger = _drive(repo, home, deliver_port=recovered, stop_at=StoryState.WAIT_CHECKS)
    assert recovered_calls == []
    if not adopted:
        assert result.state is StoryState.BLOCKED
        block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
        assert block.fields["reason"] == "effect_unconfirmed"
        return
    assert result.state is StoryState.WAIT_CHECKS
    published = next(
        entry
        for entry in reversed(ledger.fold())
        if entry.kind == "transition" and entry.fields.get("event") == "delivery_published"
    )
    assert published.fields["evidence"]["pr_url"] == PR_URL
    assert published.fields["evidence"]["ready"] is True


@pytest.mark.parametrize("replaced", [False, True])
def test_deliver_recovery_adopts_the_record_the_live_check_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool
) -> None:
    """Through the production check, with the record replaced right after GitHub confirmed it."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    first, _ledger = _drive(repo, home, stop_at=StoryState.DELIVER)
    requests: list[Any] = []

    def publish_then_crash(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        requests.append(request)
        _write_delivery(Path(request.run_dir), story_id=first.story_id, ready=True)
        raise RuntimeError("crash_after_publish")

    port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps([], deliverer=publish_then_crash)
    )
    with pytest.raises(RuntimeError, match="crash_after_publish"):
        _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)

    def confirm(request: Any) -> Any:
        requests.append(request)
        record = _shown(request)
        if replaced:
            _write_delivery(
                Path(request.run_dir), story_id=first.story_id, ready=True, pr_url=PR_URL + "0"
            )
        return record

    monkeypatch.setattr("verdict.story_lifecycle.deliver_stage.delivery_shown_live", confirm)
    result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert len(requests) == 2 and requests[0] == requests[1]
    assert requests[1].sealed_run[0] == "f" * 40
    adopted = [e for e in ledger.fold() if e.fields.get("status") == "adopted"]
    assert [entry.fields["result"]["pr_url"] for entry in adopted] == [PR_URL]
    if not replaced:
        assert result.state is StoryState.WAIT_CHECKS
        return
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "delivery_failed"


@pytest.mark.parametrize(
    "changed",
    [
        None,
        "integration_commit",
        "receipt_digest",
        "events_digest",
        "pr_url",
        "branch",
        "base_branch",
        "repository",
        "ready",
        "missing",
    ],
)
def test_deliver_checks_the_record_when_a_finished_publish_is_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str | None
) -> None:
    """The owner died after the publish finished but before the story advanced."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    calls: list[dict[str, Any]] = []
    port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps(calls))

    def die(state: StoryState, event: StoryEvent, *args: Any, **kwargs: Any) -> StoryState:
        if event is StoryEvent.DELIVERY_PUBLISHED:
            raise RuntimeError("died before the transition")
        return transition(state, event, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("verdict.story_lifecycle.controller.transition", die)
        with pytest.raises(RuntimeError, match="died before"):
            _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    record = calls[0]["run_dir"] / DELIVERY_FILE
    if changed == "missing":
        record.unlink()
        (record.parent / DELIVERY_DIGEST_FILE).unlink()
    elif changed:
        values = {
            "pr_url": PR_URL + "0",
            "branch": BRANCH + "0",
            "base_branch": "release",
            "repository": "acme/other",
            "ready": False,
            "integration_commit": "0" * 40,
            "receipt_digest": "sha256:" + "0" * 64,
            "events_digest": "sha256:" + "0" * 64,
        }
        raw = json.dumps(
            json.loads(record.read_bytes()) | {changed: values[changed]}, sort_keys=True
        ).encode()
        record.write_bytes(raw)
        digest = "sha256:" + hashlib.sha256(raw).hexdigest() + "\n"
        (record.parent / DELIVERY_DIGEST_FILE).write_text(digest)
    result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert len(calls) == 1
    if changed is None:
        assert result.state is StoryState.WAIT_CHECKS
        return
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "delivery_failed"


@pytest.mark.parametrize(
    ("ready", "returned", "recorded", "state"),
    [
        (False, "ci_red", "ci_red", StoryState.WAIT_CHECKS),
        (True, "ci_red", "ci_red", StoryState.WAIT_CHECKS),
        (True, "ci_red", "head_moved", StoryState.BLOCKED),
        (True, "", "ci_red", StoryState.BLOCKED),
    ],
)
def test_deliver_hands_a_draft_to_ci_repair_only_when_its_record_says_red(
    tmp_path: Path, ready: bool, returned: str, recorded: str, state: StoryState
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)

    def deliverer(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        run_dir = Path(request.run_dir)
        _write_delivery(run_dir, story_id=run_dir.name)
        record = json.loads((run_dir / DELIVERY_FILE).read_bytes()) | {"ready_reason": recorded}
        raw = json.dumps(record, sort_keys=True).encode()
        (run_dir / DELIVERY_FILE).write_bytes(raw)
        digest = "sha256:" + hashlib.sha256(raw).hexdigest() + "\n"
        (run_dir / DELIVERY_DIGEST_FILE).write_text(digest)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            pr_url=PR_URL,
            branch=BRANCH,
            run_id=run_dir.name,
            ready=ready,
            ready_reason=returned,
        )

    port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps([], deliverer=deliverer)
    )
    result, ledger = _drive(repo, home, deliver_port=port, stop_at=StoryState.WAIT_CHECKS)
    assert result.state is state
    if state is StoryState.BLOCKED:
        block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
        assert block.fields["reason"] == "delivery_failed"


def test_deliver_refusal_blocks_with_service_reason(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []

    def _refuse(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        calls.append({"run_dir": Path(request.run_dir)})
        return DeliverOutcome(DeliverStatus.FAILED, reason="head_moved", message="head_moved")

    deliver_port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(calls, deliverer=_refuse)
    )
    result, ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    assert len(calls) == 1
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "head_moved"


def test_deliver_cancelled_outcome_cancels_story(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []

    def _cancel(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        calls.append({"run_dir": Path(request.run_dir)})
        return DeliverOutcome(DeliverStatus.FAILED, reason="cancelled", message="cancelled")

    deliver_port = make_deliver_port(
        root=repo, home=home, issue=42, deps=_deliver_deps(calls, deliverer=_cancel)
    )
    result, _ledger = _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.CANCELLED)
    assert result.state is StoryState.CANCELLED
    assert len(calls) == 1


@pytest.mark.parametrize("capacity", [(), ("subscription",)])
def test_deliver_stage_threads_capacity_to_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: tuple[str, ...]
) -> None:
    from verdict.orchestration.deliver import DeliverPlan, ReviewEvidence
    from verdict.story_lifecycle import deliver_stage as deliver_stage_module

    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    calls: list[dict[str, Any]] = []
    reviewer_calls: list[dict[str, Any]] = []

    def fake_plan_delivery(request: Any) -> DeliverPlan:
        return DeliverPlan(
            run_id=Path(request.run_dir).name,
            goal="Ship",
            issue_number=42,
            base_branch="main",
            head_branch="verdict/issue-42",
            integration_commit="f" * 40,
            receipt_path=Path(request.run_dir) / "receipt.json",
            receipt_digest="sha256:receipt",
            events_digest="sha256:events",
            openspec_change=None,
            nodes=(),
            review=ReviewEvidence(
                status="PASS",
                reviewer="open-code-review",
                route_id="cx/gpt-5",
                blocking=0,
                level="route",
                implementer_families=("claude",),
                reviewer_family="claude",
            ),
            repository=request.repository,
        )

    def fake_make_reviewer(**kwargs: Any) -> Any:
        reviewer_calls.append(kwargs)
        return lambda _req: None

    monkeypatch.setattr(deliver_stage_module, "plan_delivery", fake_plan_delivery)
    monkeypatch.setattr(deliver_stage_module, "make_cross_family_reviewer", fake_make_reviewer)
    port_kwargs: dict[str, Any] = {
        "root": repo,
        "home": home,
        "issue": 42,
        "deps": _deliver_deps(calls),
    }
    if capacity:
        port_kwargs["capacity"] = capacity
    deliver_port = make_deliver_port(**port_kwargs)
    _drive(repo, home, deliver_port=deliver_port, stop_at=StoryState.WAIT_CHECKS)
    assert len(reviewer_calls) == 1
    assert reviewer_calls[0].get("capacity") == capacity
