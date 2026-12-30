"""Exercise OCR output through delivery finalization and the production READY port."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from tests.test_deliver_review import _real_git_repo_with_two_commits
from tests.test_deliver_service import ReadyGhRunner
from tests.test_orch_review import FakeRunner, FakeSelector, _load_fixture, _run, _verdict
from tests.test_story_ready_stage import BRANCH, DIGEST, PR_URL, _observe_deps
from verdict.orchestration import deliver_service as ds
from verdict.orchestration.deliver import DeliverPlan, ReviewEvidence
from verdict.orchestration.receipt import EventLog
from verdict.orchestration.review import OcrRun, OpenCodeReviewer
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import StageContext
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_lifecycle.ready_stage import make_ready_port


@pytest.mark.parametrize("symlinked", [False, True])
def test_ready_consumes_finalized_ocr_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlinked: bool
) -> None:
    repo, base, head = _real_git_repo_with_two_commits(tmp_path)
    subprocess.run(["git", "branch", "widget"], cwd=repo, check=True)
    subprocess.run(["git", "switch", "-q", "widget"], cwd=repo, check=True)
    subprocess.run(["git", "branch", "-f", "main", base], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "set-url", "origin", "https://github.com/acme/widgets.git"],
        cwd=repo,
        check=True,
    )
    identity = resolve_repository(repo)
    home = tmp_path / "home"
    if symlinked:
        (tmp_path / "real-home").mkdir()
        home.symlink_to(tmp_path / "real-home")
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.setenv("TEST_OCR_KEY", "fixture")
    story = "story-42"
    run = home / "repos" / identity.key / "runs" / story
    payload = json.loads(_load_fixture("sample-clean.json"))
    payload["manifest"]["input"].update(
        requested_from=base,
        requested_head=head,
        resolved_base=base,
        resolved_head=head,
        exact_range=f"{base}..{head}",
    )
    for key in ("selected", "completed"):
        payload["manifest"]["coverage"][key][0]["path"] = "b.py"
    reviewer = OpenCodeReviewer(
        cast(Any, FakeSelector(_verdict())),
        out_dir=run / "review",
        api_key_env="TEST_OCR_KEY",
        runner=FakeRunner(OcrRun(0), review_payload=json.dumps(payload)),
    )
    review = _run(reviewer, repo=repo, base_ref=base, head_ref=head)
    assert review.passed
    log = EventLog(run / "events.jsonl")
    for number, attempt in enumerate(review.attempts, 1):
        log.emit("review_attempt", attempt=number, **attempt)
    log.emit(
        "review",
        status=review.status,
        route_id=review.route_id,
        raw_ref=review.raw_ref,
        findings=len(review.findings),
        blocking=0,
    )
    events_digest = "sha256:" + hashlib.sha256(log.path.read_bytes()).hexdigest()
    plan = DeliverPlan(
        story,
        "widget",
        42,
        "main",
        BRANCH,
        head,
        run / "receipt.json",
        "sha256:" + "c" * 64,
        events_digest,
        None,
        (),
        ReviewEvidence(
            "PASS", review.reviewer, review.route_id, 0, "family", ("claude",), "gpt", head_sha=head
        ),
        identity.repository,
    )
    runner = ReadyGhRunner(
        head=head,
        repo_slug=identity.repository,
        snapshot_overrides={"number": 99, "url": PR_URL, "headRefName": BRANCH},
    )
    outcome = ds._gate_and_mark_draft(
        plan,
        ds.DeliverRunRequest(run, 42),
        pr_url=PR_URL,
        branch=BRANCH,
        head_sha=head,
        created_flag=True,
        binding_status="bound",
        origin_root=repo,
        home=home,
        origin_repo=identity.repository,
        identity_key=identity.key,
        reviewer=None,
        active_runner=runner,
        deadline_s=10,
        clock=None,
        holder_scan=None,
        run_gate=True,
    )
    assert outcome.ready, outcome
    evidence = ds.read_ready_evidence(run)
    assert evidence is not None
    raw = Path(review.raw_ref)
    assert (run / evidence["raw_ref"]).resolve() == raw.resolve()
    assert evidence["review_digest"] == "sha256:" + hashlib.sha256(raw.read_bytes()).hexdigest()
    assert evidence["head_at_start"] == evidence["head_at_end"] == head
    assert "findings_lost" in evidence
    assert "unresolved_findings" in evidence
    assert evidence["findings_lost"] == evidence["unresolved_findings"] == 0

    ledger = StageLedger(home / "lifecycle", story)
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    try:
        lease.append(
            "transition", {"event": "intake_accepted", "evidence": {"content_digest": DIGEST}}
        )
        lease.append(
            "run_sealed",
            {
                "integration_commit": head,
                "receipt_digest": plan.receipt_digest,
                "events_digest": events_digest,
            },
        )
        ctx = StageContext(repo, identity, 42, story, StoryState.READY, ledger, lease, None, None)
        deps = _observe_deps(
            pr_reader=lambda _: {"state": "OPEN", "head_sha": head},
            check_reader=lambda _: {"state": "green", "head_sha": head},
        )
        deps.pop("diff_digest_reader")
        port = make_ready_port(root=repo, home=home, issue=42, deps=deps)
        # Caller-supplied defaults must not conceal counters missing from the
        # persisted review evidence.
        deps.update({"findings_lost": 0, "unresolved_findings": 0})
        port = make_ready_port(root=repo, home=home, issue=42, deps=deps)
        original = raw.read_bytes()
        port = make_ready_port(root=repo, home=home, issue=42, deps=deps)
        delivery = ds.read_delivery_record(run)
        assert delivery is not None
        for field in ("findings_lost", "unresolved_findings"):
            original_evidence = ds.read_ready_evidence(run)
            assert original_evidence is not None
            for missing in (True, False):
                review_fields: dict[str, Any] = {
                    key: original_evidence[key]
                    for key in (
                        "raw_ref",
                        "head_at_start",
                        "head_at_end",
                        "diff_digest",
                        "findings_lost",
                        "unresolved_findings",
                    )
                    if key in original_evidence and key != field
                }
                if not missing:
                    review_fields[field] = None
                ds._write_delivery_evidence(
                    run,
                    ds._DeliveryEvidence(
                        repository=identity.repository,
                        pr_url=PR_URL,
                        head_sha=head,
                        reviewer_route=review.route_id,
                        reviewer_family="gpt",
                        review_status="PASS",
                        review_digest=original_evidence["review_digest"],
                        checks=tuple(original_evidence["checks"]),
                        collected_at=original_evidence["collected_at"],
                        ci_polls=1,
                        producer_families=tuple(original_evidence["producer_families"]),
                        fixer_families=tuple(original_evidence["fixer_families"]),
                        review_fields=review_fields,
                    ),
                )
                changed = ds.read_ready_evidence(run)
                assert changed is not None
                ds.write_delivery_record(
                    run,
                    dataclasses.replace(
                        delivery,
                        ready_evidence_digest=ds._digest(
                            json.dumps(changed, sort_keys=True).encode()
                        ),
                    ),
                )
                result = port(ctx)
                assert result and result.event is StoryEvent.BLOCK
                assert result.evidence["reason"] == "evidence_malformed"
        assert evidence["producer_families"] == ["claude"]
        assert evidence["fixer_families"] == []
        valid = ds._DeliveryEvidence(
            repository=identity.repository,
            pr_url=PR_URL,
            head_sha=head,
            reviewer_route=review.route_id,
            reviewer_family="gpt",
            review_status="PASS",
            review_digest=evidence["review_digest"],
            checks=tuple(evidence["checks"]),
            collected_at=evidence["collected_at"],
            ci_polls=1,
            producer_families=tuple(evidence["producer_families"]),
            fixer_families=tuple(evidence["fixer_families"]),
            review_fields={
                key: evidence[key]
                for key in (
                    "raw_ref",
                    "head_at_start",
                    "head_at_end",
                    "diff_digest",
                    "findings_lost",
                    "unresolved_findings",
                )
            },
        )
        ds._write_delivery_evidence(run, valid)
        changed = ds.read_ready_evidence(run)
        assert changed is not None
        ds.write_delivery_record(
            run,
            dataclasses.replace(
                delivery,
                ready_evidence_digest=ds._digest(json.dumps(changed, sort_keys=True).encode()),
            ),
        )
        assert changed["producer_families"] == ["claude"]
        assert changed["fixer_families"] == []
        for reviewer_family, producers, fixers in (
            ("claude", ["claude"], []),
            ("gpt", [], ["gpt"]),
        ):
            colliding = dataclasses.replace(
                valid,
                reviewer_family=reviewer_family,
                producer_families=tuple(producers),
                fixer_families=tuple(fixers),
            )
            ds._write_delivery_evidence(run, colliding)
            collision_evidence = ds.read_ready_evidence(run)
            assert collision_evidence is not None
            ds.write_delivery_record(
                run,
                dataclasses.replace(
                    delivery,
                    ready_evidence_digest=ds._digest(
                        json.dumps(collision_evidence, sort_keys=True).encode()
                    ),
                ),
            )
            result = port(ctx)
            assert result and result.event is StoryEvent.BLOCK
            assert result.evidence["reason"] == "review_not_passed"
        ds._write_delivery_evidence(run, valid)
        changed = ds.read_ready_evidence(run)
        assert changed is not None
        ds.write_delivery_record(
            run,
            dataclasses.replace(
                delivery,
                ready_evidence_digest=ds._digest(json.dumps(changed, sort_keys=True).encode()),
            ),
        )
        original = raw.read_bytes()
        for bad in (original + b" ", original + b" " * (2 * 1024 * 1024), None):
            if bad is None:
                raw.unlink()
            else:
                raw.write_bytes(bad)
            result = port(ctx)
            assert result and result.event is StoryEvent.BLOCK
        raw.write_bytes(original)
        result = port(ctx)
        assert result and result.event is StoryEvent.MERGE_WAIT_STARTED
    finally:
        lease.release()
