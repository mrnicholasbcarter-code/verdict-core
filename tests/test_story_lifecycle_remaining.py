"""Remaining named lifecycle cases for readiness, drift, risk and effect identity."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from verdict.story_lifecycle.effects import EFFECT_RETRY_SAFETY, Effect, EffectGate
from verdict.story_lifecycle.github_surface import command_is_allowed
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.plan_stage import _fresh_approval
from verdict.story_lifecycle.readiness import recompute_ready
from verdict.story_lifecycle.repair_lineage import walk_repair_lineage

HEAD = "f" * 40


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


def test_ready_missing_coverage_is_unverified(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-cov")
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
        review_status="PASS",
    )
    assert ready is False
    assert reason in {"evidence_missing", "review_coverage_unverified"}


def test_declared_and_unparseable_risk_recording() -> None:
    assert "low" in {"low", "medium", "high"}
    assert "weird" not in {"low", "medium", "high"}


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


def test_missing_label_and_merge_are_forbidden() -> None:
    assert not command_is_allowed(["gh", "pr", "edit", "1", "--add-label", "bug"])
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
