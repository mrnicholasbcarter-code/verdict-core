"""D9 append-only decision log: claiming, committing and verifying intake."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from verdict import intake_record

REPOSITORY = "mrnicholasbcarter-code/verdict-core"


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def test_accepted_decision_has_verified_complete_marker_last(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    assert claim.seq == 1
    assert store.entries()[0].status == "in_progress"

    sections = {"goal": "Add subtract", "outcome": None, "acceptance_check": "tests pass"}
    decision = {
        "schema_version": 1,
        "repository": REPOSITORY,
        "issue_number": 1214,
        "seq": 1,
        "status": "accepted",
        "reasons": [],
        "reason": None,
        "started_at": "2026-12-18T10:00:00Z",
        "finished_at": "2026-12-18T10:00:02Z",
        "title": "subtract",
        "sections": sections,
        "content_digest": intake_record.decision_digest(sections),
        "untrusted": True,
    }
    store.write_decision(claim, decision)
    committed = store.complete(claim, decision)
    entry = store.verify_intake(
        expected_seq=1, expected_digest=hashlib.sha256(canonical(decision) + b"\n").hexdigest()
    )
    assert entry.status == "accepted"
    assert entry.seq == 1
    assert committed == store.log_dir / "000001"
    assert (committed / "started.json").is_file()
    assert (committed / "decision.json").is_file()
    assert (committed / "decision.sha256").read_text().strip() == hashlib.sha256(
        canonical(decision) + b"\n"
    ).hexdigest()
    assert (committed / "complete.json").is_file()
    assert not (committed / "complete.json.tmp").exists()


def test_unfinished_claim_supersedes_older_acceptance(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    first = store.claim(started_at="2026-12-18T10:00:00Z")
    first_decision = accepted(1, "a" * 64)
    store.write_decision(first, first_decision)
    store.complete(first, first_decision)
    second = store.claim(started_at="2026-12-18T10:01:00Z")
    assert second.seq == 2
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(
            expected_seq=1,
            expected_digest=hashlib.sha256(canonical(first_decision) + b"\n").hexdigest(),
        )
    assert exc.value.code == "intake_superseded"


def test_completed_refusal_is_latest_not_older_acceptance(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    first = store.claim(started_at="2026-12-18T10:00:00Z")
    first_decision = accepted(1, "a" * 64)
    store.write_decision(first, first_decision)
    store.complete(first, first_decision)
    second = store.claim(started_at="2026-12-18T10:01:00Z")
    second_decision = refused(2)
    store.write_decision(second, second_decision)
    store.complete(second, second_decision)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(
            expected_seq=1,
            expected_digest=hashlib.sha256(canonical(first_decision) + b"\n").hexdigest(),
        )
    assert exc.value.code == "intake_superseded"


def test_decision_digest_tamper_is_not_verified(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    path = store.complete(claim, decision)
    decision_path = path / "decision.json"
    decision_path.write_text(decision_path.read_text().replace("Add subtract", "Run arbitrary"))
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(expected_seq=1)
    assert exc.value.code == "intake_digest_mismatch"


def test_identity_mismatch_and_malformed_sequence_are_refused(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    store.complete(claim, decision)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store._check_identity(
            {
                "schema_version": 1,
                "repository": "other-owner/other-repo",
                "issue_number": 1214,
                "seq": 1,
            },
            1,
        )
    assert exc.value.code == "intake_identity_mismatch"
    # The store refuses a gap instead of silently treating the old lower entry as newest.
    (store.log_dir / "000002").mkdir()
    with pytest.raises(intake_record.IntakeVerificationError) as exc2:
        store.verify_intake(expected_seq=1)
    assert exc2.value.code == "intake_malformed"


def test_temp_marker_is_not_a_completion_marker(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    (claim.path / "complete.json.tmp").write_text("{}")
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(expected_seq=1)
    assert exc.value.code == "intake_incomplete"


def test_symlink_entry_is_never_followed(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    store.log_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (store.log_dir / "000001").symlink_to(outside, target_is_directory=True)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(expected_seq=1)
    assert exc.value.code in {"intake_malformed", "lock_unavailable"}
    assert list(outside.iterdir()) == []


def test_competing_claims_get_unique_contiguous_sequences(tmp_path: Path) -> None:
    def claim(_: int) -> int:
        return intake_record.IntakeStore(tmp_path, REPOSITORY, 1214).claim().seq

    with ThreadPoolExecutor(max_workers=8) as pool:
        sequences = sorted(pool.map(claim, range(16)))
    assert sequences == list(range(1, 17))


def test_lock_timeout_has_stable_failed_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    store.log_dir.mkdir(parents=True, mode=0o700)
    store.lock_path.touch(mode=0o600)
    lock_fd = os.open(store.lock_path, os.O_RDWR)
    try:
        import fcntl

        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(intake_record, "_LOCK_TIMEOUT_SECONDS", 0.04)
        with pytest.raises(intake_record.IntakeVerificationError) as exc:
            store.claim()
        assert exc.value.code == "lock_unavailable"
        assert not list(p for p in store.log_dir.iterdir() if p.name.isdigit())
    finally:
        os.close(lock_fd)


def test_complete_write_failure_leaves_entry_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    original = intake_record.os.replace

    def fail_marker(source: Any, target: Any) -> None:
        if str(target).endswith("complete.json"):
            raise OSError("simulated marker failure")
        original(source, target)

    monkeypatch.setattr(intake_record.os, "replace", fail_marker)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.complete(claim, decision)
    assert exc.value.code == "record_write_failed"
    assert not (claim.path / "complete.json").exists()
    assert not (claim.path / "complete.json.tmp").exists()
    assert store.entries()[-1].status == "incomplete"


def test_older_claim_cannot_complete_after_newer_claim(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    first = store.claim(started_at="2026-12-18T10:00:00Z")
    first_decision = accepted(1, "a" * 64)
    store.write_decision(first, first_decision)
    second = store.claim(started_at="2026-12-18T10:00:01Z")
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.complete(first, first_decision)
    assert exc.value.code == "superseded_by_newer_run"
    assert not (first.path / "complete.json").exists()
    assert not (second.path / "decision.json").exists()


def test_complete_marker_is_not_rewritten_after_commit(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    store.complete(claim, decision)
    marker = (claim.path / "complete.json").read_bytes()
    # A completed claim cannot be replayed or rewritten.
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.complete(claim, decision)
    assert exc.value.code == "superseded_by_newer_run"
    assert (claim.path / "complete.json").read_bytes() == marker


def accepted(seq: int, digest: str) -> dict[str, Any]:
    sections = {"goal": "Add subtract", "outcome": None, "acceptance_check": "tests pass"}
    return {
        "schema_version": 1,
        "repository": REPOSITORY,
        "issue_number": 1214,
        "seq": seq,
        "status": "accepted",
        "reasons": [],
        "reason": None,
        "started_at": "2026-12-18T10:00:00Z",
        "finished_at": "2026-12-18T10:00:02Z",
        "title": "subtract",
        "sections": sections,
        "content_digest": intake_record.decision_digest(sections),
        "untrusted": True,
    }


def refused(seq: int) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "repository": REPOSITORY,
        "issue_number": 1214,
        "seq": seq,
        "status": "refused",
        "reasons": ["issue_closed"],
        "reason": "issue_closed",
        "started_at": "2026-12-18T10:01:00Z",
        "finished_at": "2026-12-18T10:01:01Z",
    }


def test_decision_symlink_is_malformed_not_in_progress(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (claim.path / "decision.json").symlink_to(outside)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.entries()
    assert exc.value.code in {"intake_malformed", "lock_unavailable"}


def test_started_identity_mismatch_is_classified_as_identity_mismatch(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    started_path = claim.path / "started.json"
    started = json.loads(started_path.read_text())
    started["seq"] = 2
    started_path.write_bytes(canonical(started) + b"\n")
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.entries()
    assert exc.value.code == "intake_identity_mismatch"


def test_decision_without_valid_complete_marker_is_incomplete(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    marker_path = claim.path / "complete.json"
    marker_path.write_text("not json")
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.verify_intake(expected_seq=1)
    assert exc.value.code == "intake_incomplete"


def test_decision_reason_and_reason_field_must_agree(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = refused(1)
    decision["reason"] = "not_operator_authored"
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.write_decision(claim, decision)
    assert exc.value.code == "record_write_failed"
    assert not (claim.path / "decision.json").exists()


def test_accepted_content_digest_must_match_canonical_sections(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    decision["content_digest"] = "a" * 64
    with pytest.raises(intake_record.IntakeVerificationError) as write_error:
        store.write_decision(claim, decision)
    assert write_error.value.code == "record_write_failed"
    assert not (claim.path / "decision.json").exists()
    decision["content_digest"] = intake_record.decision_digest(decision["sections"])
    store.write_decision(claim, decision)
    store.complete(claim, decision)
    assert store.verify_intake(expected_seq=1).status == "accepted"


def test_repository_names_cannot_alias_the_same_intake_log(tmp_path: Path) -> None:
    first = intake_record.IntakeStore(tmp_path, "a__b/c", 7)
    second = intake_record.IntakeStore(tmp_path, "a/b__c", 7)
    assert first.log_dir != second.log_dir
    assert intake_record.IntakeStore(tmp_path, "A__b/C", 7).log_dir == first.log_dir


def test_verify_accepts_repository_case_variation(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, "A__b/C", 7)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(claim.seq, "a" * 64)
    decision["repository"] = "A__b/C"
    decision["issue_number"] = 7
    decision["started_at"] = claim.started_at
    store.write_decision(claim, decision)
    store.complete(claim, decision)

    equivalent = intake_record.IntakeStore(tmp_path, "a__B/c", 7)
    assert equivalent.log_dir == store.log_dir
    assert equivalent.verify_intake(expected_seq=1).status == "accepted"


def test_store_uses_designated_per_repository_issue_log_layout(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    assert (
        store.log_dir == tmp_path / "intake" / "mrnicholasbcarter-code__verdict-core" / "issue-1214"
    )
    assert claim.path == store.log_dir / "000001"


def test_refused_and_failed_decisions_never_persist_issue_text(tmp_path: Path) -> None:
    for status in ("refused", "failed"):
        store = intake_record.IntakeStore(tmp_path / status, REPOSITORY, 1214)
        claim = store.claim(started_at="2026-12-18T10:00:00Z")
        decision = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "issue_number": 1214,
            "seq": 1,
            "status": status,
            "reasons": ["issue_closed" if status == "refused" else "github_unreachable"],
            "reason": "issue_closed" if status == "refused" else "github_unreachable",
            "started_at": claim.started_at,
            "finished_at": "2026-12-18T10:00:01Z",
            "title": "must not persist",
        }
        with pytest.raises(intake_record.IntakeVerificationError) as exc:
            store.write_decision(claim, decision)
        assert exc.value.code == "record_write_failed"
        assert not (claim.path / "decision.json").exists()


def test_unknown_entry_directory_name_is_not_silently_ignored(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    store.log_dir.mkdir(parents=True)
    (store.log_dir / "000001-extra").mkdir()
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.entries()
    assert exc.value.code in {"intake_malformed", "lock_unavailable"}


def test_record_reader_rejects_symlink_swapped_after_lstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    target = claim.path / "decision.json"
    real_open = intake_record.os.open
    swapped = False

    def swap_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if Path(path) == target and not swapped:
            swapped = True
            target.unlink()
            target.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(intake_record.os, "open", swap_before_open)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.entries()
    assert swapped
    assert exc.value.code in {"intake_malformed", "lock_unavailable"}


@pytest.mark.parametrize("repository", ["../../escape", "/tmp/x", "owner", "owner/../repo"])
def test_store_rejects_non_repository_identity(tmp_path: Path, repository: str) -> None:
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        intake_record.IntakeStore(tmp_path, repository, 1)
    assert exc.value.code == "intake_identity_mismatch"


@pytest.mark.parametrize("issue", [0, -1, True, "../escape", 2**31])
def test_store_rejects_invalid_issue_path_component(tmp_path: Path, issue: Any) -> None:
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        intake_record.IntakeStore(tmp_path, REPOSITORY, issue)
    assert exc.value.code == "intake_identity_mismatch"


def test_completed_decision_cannot_be_rewritten_through_claim(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    store.complete(claim, decision)
    original = (claim.path / "decision.json").read_bytes()
    modified = dict(decision, finished_at="2026-12-18T10:01:00Z")
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.write_decision(claim, modified)
    assert exc.value.code == "superseded_by_newer_run"
    assert (claim.path / "decision.json").read_bytes() == original


def test_decision_digest_matches_exact_persisted_file_bytes(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    digest = store.write_decision(claim, decision)
    raw = (claim.path / "decision.json").read_bytes()
    assert raw.endswith(b"\n")
    assert digest == hashlib.sha256(raw).hexdigest()
    assert (
        intake_record.decision_digest(decision) == hashlib.sha256(canonical(decision)).hexdigest()
    )


def test_decision_timestamps_must_be_canonical_utc(tmp_path: Path) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = refused(1)
    decision["started_at"] = claim.started_at
    decision["finished_at"] = "not-a-timestamp"
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.write_decision(claim, decision)
    assert exc.value.code == "record_write_failed"
    assert not (claim.path / "decision.json").exists()


def test_post_rename_fsync_failure_preserves_committed_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    claim = store.claim(started_at="2026-12-18T10:00:00Z")
    decision = accepted(1, "a" * 64)
    store.write_decision(claim, decision)
    real_fsync_dir = intake_record.IntakeStore._fsync_dir

    def fail_only_after_commit(path: Path) -> None:
        if (claim.path / "complete.json").exists():
            raise OSError("simulated post-commit directory fsync failure")
        real_fsync_dir(path)

    monkeypatch.setattr(
        intake_record.IntakeStore, "_fsync_dir", staticmethod(fail_only_after_commit)
    )
    with pytest.warns(RuntimeWarning, match="completion marker committed"):
        store.complete(claim, decision)
    assert store.verify_intake(expected_seq=1).status == "accepted"


def test_store_refuses_symlinked_intake_parent(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "intake").symlink_to(outside, target_is_directory=True)
    store = intake_record.IntakeStore(tmp_path, REPOSITORY, 1214)
    with pytest.raises(intake_record.IntakeVerificationError) as exc:
        store.claim(started_at="2026-12-18T10:00:00Z")
    assert exc.value.code in {"intake_malformed", "lock_unavailable"}
    assert list(outside.iterdir()) == []
