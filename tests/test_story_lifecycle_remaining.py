"""Remaining named lifecycle cases for readiness, drift, risk and effect identity."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_story_lifecycle_replay import (
    HEAD,
    PR_URL,
    FakeIntake,
    _init_repo,
    _production_deps,
    _write_ready_evidence,
)
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.effects import EFFECT_RETRY_SAFETY, Effect, EffectGate
from verdict.story_lifecycle.github_surface import command_is_allowed
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_lifecycle.plan_stage import _fresh_approval
from verdict.story_lifecycle.readiness import git_diff_digest, recompute_ready
from verdict.story_lifecycle.repair_lineage import lookalike_without_intent, walk_repair_lineage
from verdict.story_run import make_ready_port, make_wait_checks_port


def test_effect_classes_keep_deterministic_identity(tmp_path: Path) -> None:
    lease = StoryLease.acquire(StageLedger(tmp_path, "story-wrap-id"), ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    for kind, safety in EFFECT_RETRY_SAFETY.items():
        effect = Effect("STAGE", kind, "target", 0, {"run_id": "story"}, safety)  # type: ignore[arg-type]
        identity = gate.intent(effect)
        assert identity["effect_id"] == gate.effect_id(effect)
        assert identity["repository"] == "owner/repo"
        assert identity["issue"] == 42
    lease.release()


def test_delayed_completion_adopts_without_second_create(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-delayed")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    effect = Effect("SPECIFY", "design_pr", "branch", 0, {"base": "main"}, "none")
    identity = gate.intent(effect)
    reads = {"n": 0}

    def read(requested: dict[str, Any]) -> dict[str, Any] | None:
        reads["n"] += 1
        if reads["n"] == 1:
            return None
        return {"identity": requested, "state": "OPEN"}

    first = gate.run(effect, lambda _i: (_ for _ in ()).throw(AssertionError("retry")), read)
    assert first is None
    adopted = gate.reconcile(effect, lambda requested: {"identity": requested, "state": "OPEN"})
    assert adopted is not None
    assert adopted["identity"]["effect_id"] == identity["effect_id"]
    lease.release()


def test_intervening_closure_adopts_closed_match(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-closed-late")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    gate = EffectGate(lease, "owner/repo", 42)
    effect = Effect("DELIVER", "deliver_publish", "story", 0, {"base": "main"}, "none")
    gate.intent(effect)
    sent: list[Any] = []
    adopted = gate.run(
        effect,
        lambda identity: sent.append(identity),
        lambda identity: {"identity": identity, "state": "MERGED"},
    )
    assert adopted is not None and adopted["state"] == "MERGED"
    assert sent == []
    lease.release()


def _ready_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Any]:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)
    evidence = tmp_path / "closeout.md"
    evidence.write_text("accepted\n", encoding="utf-8")
    shared = _production_deps(repo, home, evidence)

    def specify(ctx: Any) -> StageResult:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        return StageResult(
            StoryEvent.DESIGN_APPROVED,
            {
                "merge_sha": "d" * 40,
                "design_digest": "e" * 64,
                "spec_revision_digest": "f" * 64,
                "tasks_fingerprint": (("1.1", False, "a" * 64),),
                "risk_tier": "low",
            },
        )

    from verdict.story_run import (
        make_deliver_port,
        make_execute_port,
        make_plan_port,
        make_verify_port,
        make_wait_merge_port,
    )

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda story_id: (
            (home / "repos" / identity.key / "runs" / story_id).mkdir(parents=True, exist_ok=True)
            or SimpleNamespace(outcome="RESERVED", reason="reserved")
        ),
        resolver=resolve_repository,
        specify=specify,
        stages={
            StoryState.WAIT_APPROVAL: specify,
            StoryState.PLAN: make_plan_port(root=repo, home=home, issue=42, deps=shared),
            StoryState.EXECUTE: make_execute_port(root=repo, home=home, issue=42, deps=shared),
            StoryState.VERIFY: make_verify_port(root=repo, home=home, issue=42, deps=shared),
            StoryState.DELIVER: make_deliver_port(root=repo, home=home, issue=42, deps=shared),
            StoryState.WAIT_CHECKS: make_wait_checks_port(
                root=repo, home=home, issue=42, deps=shared
            ),
            StoryState.READY: make_ready_port(root=repo, home=home, issue=42, deps=shared),
            StoryState.WAIT_MERGE: make_wait_merge_port(
                root=repo, home=home, issue=42, deps=shared
            ),
        },
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    result = None
    for _ in range(16):
        result = advance(repo, 42, ports=ports)
        if result.state in {StoryState.READY, StoryState.BLOCKED, StoryState.FAILED}:
            break
    assert result is not None
    run_dir = home / "repos" / identity.key / "runs" / result.story_id
    return repo, home, run_dir, identity


def test_ready_missing_coverage_is_unverified(tmp_path: Path) -> None:
    repo, home, run_dir, identity = _ready_fixture(tmp_path)
    _write_ready_evidence(run_dir, identity.repository)
    (run_dir / "review-raw.json").unlink()
    raw = json.loads((run_dir / "delivery-ready-evidence.json").read_text(encoding="utf-8"))
    raw.pop("raw_ref", None)
    (run_dir / "delivery-ready-evidence.json").write_text(json.dumps(raw) + "\n", encoding="utf-8")
    shared = _production_deps(repo, home, tmp_path / "closeout.md")
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=shared)
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda _s: (_ for _ in ()).throw(AssertionError("resume")),
        resolver=resolve_repository,
        stages={StoryState.READY: ready_port},
    )
    result = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "review_coverage_unverified"


_APPROVAL_EVIDENCE: dict[str, Any] = {
    "merge_sha": "d" * 40,
    "design_digest": "e" * 64,
    "spec_revision_digest": "f" * 64,
    "tasks_fingerprint": (("1.1", False, "a" * 64),),
    "risk_tier": "low",
}


def _approval_ports(tmp_path: Path, evidence: dict[str, Any]) -> tuple[Path, Ports]:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)

    def specify(ctx: Any) -> StageResult:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        return StageResult(StoryEvent.DESIGN_APPROVED, dict(evidence))

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda story_id: (
            (home / "repos" / identity.key / "runs" / story_id).mkdir(parents=True, exist_ok=True)
            or SimpleNamespace(outcome="RESERVED", reason="reserved")
        ),
        resolver=resolve_repository,
        specify=specify,
        stages={StoryState.WAIT_APPROVAL: specify},
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    return repo, ports


def _advance_until_approval(repo: Path, ports: Ports) -> Any:
    result = None
    for _ in range(8):
        result = advance(repo, 42, ports=ports)
        if result.state in {StoryState.PLAN, StoryState.BLOCKED}:
            break
    return result


def _approval_ledger(tmp_path: Path, repo: Path) -> StageLedger:
    identity = resolve_repository(repo)
    return StageLedger(
        tmp_path / "home" / "repos" / identity.key / "lifecycle", f"story-42-{'b' * 12}"
    )


def test_design_approved_records_validated_evidence(tmp_path: Path) -> None:
    repo, ports = _approval_ports(tmp_path, dict(_APPROVAL_EVIDENCE))
    result = _advance_until_approval(repo, ports)
    assert result is not None and result.state is StoryState.PLAN
    approved = next(
        entry
        for entry in _approval_ledger(tmp_path, repo).fold()
        if entry.kind == "design_approved"
    )
    assert approved.fields == {
        "design_digest": "e" * 64,
        "spec_revision_digest": "f" * 64,
        "tasks_fingerprint": [["1.1", False, "a" * 64]],
        "risk": "low",
        "merge_sha": "d" * 40,
    }


def test_design_approved_accepts_legacy_risk_key_and_list_fingerprint(tmp_path: Path) -> None:
    evidence = {
        "merge_sha": "d" * 40,
        "design_digest": "e" * 64,
        "spec_revision_digest": "f" * 64,
        "tasks_fingerprint": [["1.1", False, "a" * 64]],
        "risk": "medium",
    }
    repo, ports = _approval_ports(tmp_path, evidence)
    result = _advance_until_approval(repo, ports)
    assert result is not None and result.state is StoryState.PLAN
    approved = next(
        entry
        for entry in _approval_ledger(tmp_path, repo).fold()
        if entry.kind == "design_approved"
    )
    assert approved.fields["risk"] == "medium"
    assert approved.fields["tasks_fingerprint"] == [["1.1", False, "a" * 64]]


@pytest.mark.parametrize(
    ("risk_tier", "expected"),
    [("low", "low"), (None, "risk_undeclared"), ("nope", "risk_undeclared")],
)
def test_design_approved_records_declared_absent_and_unparseable_risk(
    tmp_path: Path, risk_tier: str | None, expected: str
) -> None:
    evidence: dict[str, Any] = {"merge_sha": "d" * 40, "design_digest": "e" * 64}
    if risk_tier is not None:
        evidence["risk_tier"] = risk_tier
    repo, ports = _approval_ports(tmp_path, evidence)
    result = _advance_until_approval(repo, ports)
    assert result is not None and result.state is StoryState.PLAN
    approved = next(
        entry
        for entry in _approval_ledger(tmp_path, repo).fold()
        if entry.kind == "design_approved"
    )
    assert approved.fields["risk"] == expected


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e.update(design_digest=64),
        lambda e: e.update(spec_revision_digest=["f" * 64]),
        lambda e: e.update(merge_sha=40),
        lambda e: e.update(tasks_fingerprint="1.1"),
        lambda e: e.update(tasks_fingerprint=7),
        lambda e: e.update(tasks_fingerprint=[("1.1", False)]),
        lambda e: e.update(tasks_fingerprint=[("1.1", "no", "a" * 64)]),
        lambda e: e.update(tasks_fingerprint=[(1, False, "a" * 64)]),
        lambda e: e.update(tasks_fingerprint=[("1.1", False, 7)]),
        lambda e: e.update(risk_tier="low", risk="high"),
    ],
)
def test_design_approved_rejects_malformed_evidence_types(tmp_path: Path, mutate: Any) -> None:
    evidence = dict(_APPROVAL_EVIDENCE)
    mutate(evidence)
    repo, ports = _approval_ports(tmp_path, evidence)
    with pytest.raises(ValueError):
        _advance_until_approval(repo, ports)
    entries = _approval_ledger(tmp_path, repo).fold()
    assert not any(entry.kind == "design_approved" for entry in entries)
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "design_approved"
        for entry in entries
    )


def test_design_changed_problem_maps_from_checker(tmp_path: Path) -> None:
    class Ctx:
        story_id = "story-42-" + "b" * 12
        ledger = StageLedger(tmp_path, story_id)

        class Identity:
            repository = "Acme/Project"

        identity = Identity()

    approval, reason = _fresh_approval(
        Ctx(),  # type: ignore[arg-type]
        root=tmp_path,
        home=tmp_path,
        issue=42,
        deps={
            "change_id": "issue-42-widget",
            "design_checker": lambda **_k: (
                None,
                type("P", (), {"status": "design_changed", "detail": ""})(),
            ),
        },
    )
    assert approval is None
    assert reason == "design_changed"


def test_checkbox_only_fingerprint_is_stable() -> None:
    from verdict.orchestration.spec_draft import _task_item_fingerprints

    before = "- [ ] 1.1 wire READY\n"
    after = "- [x] 1.1 wire READY\nEvidence: done\n"
    assert _task_item_fingerprints(before) == _task_item_fingerprints(after)
    changed = "- [ ] 1.1 wire MERGE\n"
    assert _task_item_fingerprints(before) != _task_item_fingerprints(changed)


def test_lookalike_repair_without_lineage_is_rejected(tmp_path: Path) -> None:
    assert walk_repair_lineage(tmp_path, delivery_head="1" * 40, target_head="2" * 40) is None
    assert lookalike_without_intent(tmp_path, delivery_head="1" * 40, target_head="2" * 40)


def test_missing_label_and_merge_are_forbidden() -> None:
    assert not command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "bug"])
    assert not command_is_allowed(["gh", "pr", "edit", "1", "-l", "bug"])
    assert not command_is_allowed(["gh", "pr", "merge", "1"])
    assert command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "wip"])


def test_pipeline_autofix_head_is_not_adopted(tmp_path: Path) -> None:
    delivery = "1" * 40
    repaired = "2" * 40
    record = {
        "schema": "verdict.ci-repair/v1",
        "head_sha": repaired,
        "attempts": 1,
        "attempts_cap": 2,
        "attempt_state": "idle",
        "reruns": 0,
        "reruns_cap": 2,
        "deadline": "2026-12-28T00:00:00Z",
        "records": [
            {
                "head": delivery,
                "parent": "",
                "origin": "delivery",
                "tree_digest": "sha256:" + ("a" * 64),
                "attempt": 0,
                "state": "observed",
            },
            {
                "head": repaired,
                "parent": delivery,
                "origin": "pipeline_autofix",
                "tree_digest": "sha256:" + ("b" * 64),
                "attempt": 1,
                "state": "observed",
            },
        ],
    }
    raw = (json.dumps(record, sort_keys=True) + "\n").encode()
    (tmp_path / "ci_repair.json").write_bytes(raw)
    (tmp_path / "ci_repair.sha256").write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )
    assert walk_repair_lineage(tmp_path, delivery_head=delivery, target_head=repaired) is None


def test_git_diff_digest_hashes_real_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (repo / "note.txt").write_text("change\n", encoding="utf-8")
    subprocess.run(["git", "add", "note.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "head",
        ],
        cwd=repo,
        check=True,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    digest = git_diff_digest(repo, base, head)
    raw = subprocess.check_output(
        ["git", "diff", "--no-color", "--no-ext-diff", f"{base}...{head}"], cwd=repo
    )
    assert digest == "sha256:" + hashlib.sha256(raw).hexdigest()


def _drive_ready_block(tmp_path: Path, mutate) -> tuple[Any, StageLedger]:
    repo, home, run_dir, identity = _ready_fixture(tmp_path)
    mutate(run_dir, identity)
    shared = _production_deps(repo, home, tmp_path / "closeout.md")
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=shared)
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda _s: (_ for _ in ()).throw(AssertionError("resume")),
        resolver=resolve_repository,
        stages={StoryState.READY: ready_port},
    )
    result = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_hand_readied_pr_after_failed_checks(tmp_path: Path) -> None:
    from verdict.story_lifecycle.github_surface import assert_lifecycle_surface

    repo, home, _run_dir, identity = _ready_fixture(tmp_path)
    recorded: list[list[str]] = []

    def _recording_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="c" * 40 + "\n", stderr="")

    shared = _production_deps(repo, home, tmp_path / "closeout.md")
    shared["pr_reader"] = lambda _url: {
        "state": "OPEN",
        "head_sha": HEAD,
        "url": PR_URL,
        "is_draft": False,
    }
    shared["check_reader"] = lambda _head: {"state": "red", "head_sha": HEAD, "checks": []}
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=shared)
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda _s: (_ for _ in ()).throw(AssertionError("resume")),
        resolver=resolve_repository,
        stages={StoryState.READY: ready_port},
        runner=_recording_runner,
    )
    result = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "checks_not_green"
    assert_lifecycle_surface(recorded)
    assert not any(argv[:2] == ["gh", "issue"] for argv in recorded)
    assert not any(
        argv[:3] == ["gh", "pr", "edit"] and "--add-label" in argv and "wip" not in argv
        for argv in recorded
    )


def test_receipt_substitution_blocks(tmp_path: Path) -> None:
    def mutate(run_dir: Path, identity: Any) -> None:
        delivery = json.loads((run_dir / "delivery.json").read_text(encoding="utf-8"))
        delivery["receipt_digest"] = "sha256:" + ("0" * 64)
        raw = (json.dumps(delivery, sort_keys=True) + "\n").encode()
        (run_dir / "delivery.json").write_bytes(raw)
        (run_dir / "delivery.sha256").write_text(
            "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "receipt_mismatch"


def test_reviewer_fixer_overlap_blocks(tmp_path: Path) -> None:
    repo, home, _run_dir, identity = _ready_fixture(tmp_path)
    shared = _production_deps(repo, home, tmp_path / "closeout.md")
    shared["fixer_families"] = ["other"]
    ready_port = make_ready_port(root=repo, home=home, issue=42, deps=shared)
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda _s: (_ for _ in ()).throw(AssertionError("resume")),
        resolver=resolve_repository,
        stages={StoryState.READY: ready_port},
    )
    result = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "review_not_passed"


def test_head_movement_during_review_blocks(tmp_path: Path) -> None:
    def mutate(run_dir: Path, _identity: Any) -> None:
        raw = json.loads((run_dir / "delivery-ready-evidence.json").read_text(encoding="utf-8"))
        raw["head_at_end"] = "a" * 40
        (run_dir / "delivery-ready-evidence.json").write_text(
            json.dumps(raw) + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "review_not_passed"


def test_intake_replaced_by_refusal_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)
    intake = FakeIntake(identity.repository)
    ports = Ports(
        intake,
        home,
        lambda story_id: (
            (home / "repos" / identity.key / "runs" / story_id).mkdir(parents=True, exist_ok=True)
            or SimpleNamespace(outcome="RESERVED", reason="reserved")
        ),
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    first = advance(repo, 42, ports=ports)
    assert first.state is StoryState.RESEARCH
    intake.refuse = True
    try:
        advance(repo, 42, ports=ports)
    except ValueError as exc:
        assert "intake" in str(exc) or "superseded" in str(exc) or "not_accepted" in str(exc)
    else:
        ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
        latest = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
        assert latest.fields.get("to") == "BLOCKED"
        assert "intake" in str(latest.fields.get("reason") or "")


def test_same_content_newer_acceptance_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)
    intake = FakeIntake(identity.repository)
    ports = Ports(
        intake,
        home,
        lambda story_id: (
            (home / "repos" / identity.key / "runs" / story_id).mkdir(parents=True, exist_ok=True)
            or SimpleNamespace(outcome="RESERVED", reason="reserved")
        ),
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    first = advance(repo, 42, ports=ports)
    intake.newer = True
    try:
        advance(repo, 42, ports=ports)
    except ValueError as exc:
        assert "superseded" in str(exc) or "newer" in str(exc)
    else:
        ledger = StageLedger(home / "repos" / identity.key / "lifecycle", first.story_id)
        latest = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
        assert latest.fields.get("to") == "BLOCKED"
        assert "intake" in str(latest.fields.get("reason") or "")


def test_recompute_ready_requires_coverage_and_pass(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-ready")
    ledger.append(
        "run_sealed",
        {
            "integration_commit": HEAD,
            "receipt_digest": "sha256:" + ("c" * 64),
            "events_digest": "sha256:" + ("d" * 64),
        },
        fence=1,
    )
    ready, reason = recompute_ready(
        ledger=ledger,
        run_dir=tmp_path,
        repository="acme/widgets",
        live_head=HEAD,
        checks={"state": "green", "head_sha": HEAD},
    )
    assert ready is False
    assert reason == "evidence_missing"


def test_ready_stage_blocks_raw_ref_outside_run_dir(tmp_path: Path) -> None:
    def mutate(run_dir: Path, _identity: Any) -> None:
        evidence = json.loads(
            (run_dir / "delivery-ready-evidence.json").read_text(encoding="utf-8")
        )
        outside = run_dir.parent / "escape-raw.json"
        outside.write_bytes((run_dir / "review-raw.json").read_bytes())
        evidence["raw_ref"] = str(outside)
        (run_dir / "delivery-ready-evidence.json").write_text(
            json.dumps(evidence) + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    entries = ledger.fold()
    block = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "review_coverage_unverified"
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in entries
    )


def test_ready_stage_blocks_symlinked_raw_ref(tmp_path: Path) -> None:
    def mutate(run_dir: Path, _identity: Any) -> None:
        evidence = json.loads(
            (run_dir / "delivery-ready-evidence.json").read_text(encoding="utf-8")
        )
        link = run_dir / "link-raw.json"
        link.symlink_to(run_dir / "review-raw.json")
        evidence["raw_ref"] = str(link)
        (run_dir / "delivery-ready-evidence.json").write_text(
            json.dumps(evidence) + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    entries = ledger.fold()
    block = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "review_coverage_unverified"
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in entries
    )


@pytest.mark.parametrize("value", ["2", -1, 1.5, True, [1]])
def test_ready_stage_blocks_malformed_finding_counts(tmp_path: Path, value: Any) -> None:
    def mutate(run_dir: Path, _identity: Any) -> None:
        raw = json.loads((run_dir / "delivery-ready-evidence.json").read_text(encoding="utf-8"))
        raw["findings_lost"] = value
        (run_dir / "delivery-ready-evidence.json").write_text(
            json.dumps(raw) + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    entries = ledger.fold()
    block = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "evidence_malformed"
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in entries
    )


def test_ready_stage_blocks_non_strict_integration_commit(tmp_path: Path) -> None:
    def mutate(run_dir: Path, _identity: Any) -> None:
        delivery = json.loads((run_dir / "delivery.json").read_text(encoding="utf-8"))
        delivery["integration_commit"] = "0x" + ("f" * 38)
        raw = (json.dumps(delivery, sort_keys=True) + "\n").encode()
        (run_dir / "delivery.json").write_bytes(raw)
        (run_dir / "delivery.sha256").write_text(
            "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
        )

    result, ledger = _drive_ready_block(tmp_path, mutate)
    entries = ledger.fold()
    block = next(entry for entry in reversed(entries) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "evidence_missing"
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_wait_started"
        for entry in entries
    )


def test_repaired_head_without_a_recorded_fixer_blocks(tmp_path: Path) -> None:
    """A pushed repair whose transition was lost has no fixer family to exclude."""
    repo, home, run_dir, identity = _ready_fixture(tmp_path)
    repaired = "a" * 40
    links = [
        {"head": HEAD, "parent": "", "origin": "delivery", "attempt": 0},
        {"head": repaired, "parent": HEAD, "origin": "loop_fix", "attempt": 1},
    ]
    links.insert(1, links[1] | {"state": "intended"})
    record = {
        "schema": "verdict.ci-repair/v1",
        "head_sha": repaired,
        "attempts": 1,
        "attempts_cap": 2,
        "attempt_state": "idle",
        "reruns": 0,
        "reruns_cap": 2,
        "deadline": "2026-12-28T00:00:00Z",
        "records": [
            {"state": "observed", "tree_digest": "sha256:" + ("b" * 64)} | link for link in links
        ],
    }
    raw = (json.dumps(record, sort_keys=True) + "\n").encode()
    (run_dir / "ci_repair.json").write_bytes(raw)
    (run_dir / "ci_repair.sha256").write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )
    path = run_dir / "delivery-ready-evidence.json"
    evidence = json.loads(path.read_bytes())
    evidence |= {"head_sha": repaired, "head_at_start": repaired, "head_at_end": repaired}
    # The review itself is sound for the repaired head; only the fixer is unknown.
    review = Path(evidence["raw_ref"])
    review = review if review.is_absolute() else run_dir / review
    body = json.loads(review.read_bytes()) | {"head": repaired}
    review.write_text(json.dumps(body), encoding="utf-8")
    evidence["review_digest"] = "sha256:" + hashlib.sha256(review.read_bytes()).hexdigest()
    path.write_text(json.dumps(evidence), encoding="utf-8")
    shared = _production_deps(repo, home, tmp_path / "closeout.md")
    shared["pr_reader"] = lambda _url: {
        "state": "OPEN",
        "head_sha": repaired,
        "url": PR_URL,
        "is_draft": True,
    }
    shared["check_reader"] = lambda head: {"state": "green", "head_sha": head, "checks": []}
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda _s: (_ for _ in ()).throw(AssertionError("resume")),
        resolver=resolve_repository,
        stages={StoryState.READY: make_ready_port(root=repo, home=home, issue=42, deps=shared)},
    )
    result = advance(repo, 42, ports=ports)
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert result.state is StoryState.BLOCKED
    assert block.fields["reason"] == "no_cross_family_reviewer"
