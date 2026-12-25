"""Story binding invariants."""

from __future__ import annotations

import hashlib
import inspect
from pathlib import Path

import pytest

from verdict.story_lifecycle.binding import (
    BindingConflictError,
    BindingExistsError,
    BindingStore,
    ReadRunBindingPort,
)
from verdict.story_lifecycle.ledger import StageLedger

REPO = "Acme/Project"


def binding(**extra):
    from verdict.closeout.ledger import _digest

    d = {
        "schema_version": "1.0",
        "story_id": "story-1",
        "run_id": "story-1",
        "repository": REPO,
        "issue_number": 42,
        "content_digest": "a" * 64,
        "intake_seq": 1,
        "intake_decision_sha256": "b" * 64,
        "created_at": "2026-12-22T00:00:00Z",
        "writer": {"owner": "test", "fence": 1},
    }
    d.update(extra)
    d["self_digest"] = _digest(d)
    return d


def test_binding_publish_once_readback_and_private(tmp_path):
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    got = store.publish(binding())
    assert store.read() == got
    assert store.path.stat().st_mode & 0o777 == 0o600
    assert store.directory.stat().st_mode & 0o777 == 0o700
    with pytest.raises(BindingExistsError):
        store.publish(binding(created_at="later"))
    assert store.read() == got


def test_binding_crash_at_temp_leaves_unbound_and_sweeps(tmp_path):
    def fail(stage, _path):
        if stage == "after_temp":
            raise RuntimeError("crash")

    store = BindingStore(tmp_path, REPO, 42, "a" * 64, fault=fail)
    with pytest.raises(RuntimeError):
        store.publish(binding())
    assert store.read() is None
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    store.sweep_temporary()
    assert not list(store.directory.glob(".tmp-*"))
    assert store.publish(binding())["run_id"] == "story-1"


def test_binding_crash_after_link_is_adopted_not_rewritten(tmp_path):
    def fail(stage, _path):
        if stage == "after_link":
            raise RuntimeError("crash")

    store = BindingStore(tmp_path, REPO, 42, "a" * 64, fault=fail)
    with pytest.raises(RuntimeError):
        store.publish(binding())
    recovered = BindingStore(tmp_path, REPO, 42, "a" * 64)
    assert recovered.publish_or_read(binding()) == binding()


def test_binding_readback_mismatch_refuses_rewrite(tmp_path):
    def corrupt(stage, path):
        if stage == "after_link":
            path.write_text("{}")

    store = BindingStore(tmp_path, REPO, 42, "a" * 64, fault=corrupt)
    with pytest.raises(BindingConflictError):
        store.publish(binding())
    with pytest.raises(BindingConflictError):
        store.publish(binding())


def test_run_binding_requires_matching_seal_and_read_is_read_only(tmp_path):
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    store.publish(binding())
    ledger = StageLedger(tmp_path, "story-1")
    ledger.append("story_bound", {"self_digest": binding()["self_digest"]}, fence=1)
    port = ReadRunBindingPort(REPO, tmp_path)
    assert list(inspect.signature(port.read_run_binding).parameters) == ["run_id"]
    assert port.read_run_binding("story-1") is None
    ledger.append("run_completed", {"status": "COMPLETE"}, fence=1)
    ledger.append(
        "run_sealed",
        {"integration_commit": "c" * 40, "receipt_digest": "d" * 64, "events_digest": "e" * 64},
        fence=1,
    )
    before = hashlib.sha256(store.path.read_bytes()).hexdigest()
    assert port.read_run_binding("story-1")["repository"] == REPO
    assert hashlib.sha256(store.path.read_bytes()).hexdigest() == before


def test_run_binding_reads_sealed_story_after_lease_entry(tmp_path):
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    store.publish(binding())
    ledger = StageLedger(tmp_path, "story-1")
    ledger.append("lease", {"action": "acquire", "owner": "pid:1"}, fence=1)
    ledger.append("story_bound", {"self_digest": binding()["self_digest"]}, fence=1)
    ledger.append("run_completed", {"status": "COMPLETE"}, fence=1)
    ledger.append(
        "run_sealed",
        {"integration_commit": "c" * 40, "receipt_digest": "d" * 64, "events_digest": "e" * 64},
        fence=1,
    )
    assert ReadRunBindingPort(REPO, tmp_path).read_run_binding("story-1")["run_id"] == "story-1"


def test_run_binding_rejects_foreign_repo_home_and_corrupt_chain(tmp_path):
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    store.publish(binding())
    ledger = StageLedger(tmp_path, "story-1")
    ledger.append("story_bound", {}, fence=1)
    ledger.append("run_completed", {"status": "COMPLETE"}, fence=1)
    ledger.append(
        "run_sealed",
        {"integration_commit": "c", "receipt_digest": "d", "events_digest": "e"},
        fence=1,
    )
    assert ReadRunBindingPort("Other/Project", tmp_path).read_run_binding("story-1") is None
    assert ReadRunBindingPort(REPO, tmp_path / "foreign").read_run_binding("story-1") is None
    ledger.path.write_text("{}\n")
    assert ReadRunBindingPort(REPO, tmp_path).read_run_binding("story-1") is None


def test_seal_requires_completed_story(tmp_path):
    from verdict.story_lifecycle.binding import seal_run

    ledger = StageLedger(tmp_path, "story-1")
    ledger.append("story_bound", {}, fence=1)
    with pytest.raises(ValueError, match="run_not_complete"):
        seal_run(ledger, "INCOMPLETE", "c", "d", "e", fence=1)
    ledger.append("run_completed", {"status": "COMPLETE"}, fence=1)
    assert seal_run(ledger, "COMPLETE", "c", "d", "e", fence=1).kind == "run_sealed"


def test_merge_port_denies_unbound_or_manual(tmp_path):
    from verdict.story_lifecycle.binding import MergeAuthority, MergeDeniedError

    authority = MergeAuthority(ReadRunBindingPort(REPO, tmp_path))
    with pytest.raises(MergeDeniedError, match="run_binding_missing"):
        authority.authorize("story-1", {"binding": "manual_unbound"})


def test_intake_gate_is_a_fake_port_only():
    from verdict.story_lifecycle.binding import IntakeGate

    calls = []

    class Fake:
        def verify_intake(self, repo, issue):
            calls.append("verify")
            return {"status": "intake_in_progress"}

        def recheck_eligibility(self, expected, authorize):
            calls.append("recheck")
            raise AssertionError

    with pytest.raises(ValueError, match="intake_in_progress"):
        IntakeGate(Fake()).accept(REPO, 42)
    assert calls == ["verify"]


def test_lifecycle_never_opens_intake_file():
    for path in (Path(__file__).parents[1] / "verdict/story_lifecycle").glob("*.py"):
        source = path.read_text()
        assert "decision.json" not in source and "started.json" not in source


def test_intake_recheck_never_authorizes_replaced_decision():
    from verdict.story_lifecycle.binding import IntakeGate

    class Fake:
        def __init__(self, status):
            self.status = status
            self.authorized = False

        def verify_intake(self, repo, issue):
            return {"status": "accepted", "seq": 1, "decision_sha256": "a", "content_digest": "b"}

        def recheck_eligibility(self, expected, authorize):
            return {"status": self.status, "detail": "raw:" + self.status}

    for status in (
        "newer_acceptance",
        "intake_in_progress",
        "intake_not_accepted",
        "intake_malformed",
        "permission_revoked",
        "dependency_reopened",
        "intake_lock_timeout",
    ):
        fake = Fake(status)
        gate = IntakeGate(fake)
        expected = gate.accept(REPO, 42)

        def authorize(fake: Fake = fake) -> None:
            fake.authorized = True

        with pytest.raises(ValueError):
            gate.recheck(expected, authorize)
        assert not fake.authorized


def test_first_invocation_binds_before_run_intent_and_recovers(tmp_path):
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repo, issue):
            return {
                "status": "accepted",
                "seq": 7,
                "decision_sha256": "a" * 64,
                "content_digest": "b" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    ledger = StageLedger(tmp_path, "story-42-" + "b" * 12)
    store = BindingStore(tmp_path, REPO, 42, "b" * 64)
    events = []

    def start(run_id: str) -> None:
        events.append(("run_start", run_id))

    bound = bind_first_run(
        IntakeGate(Fake()), store, ledger, repository=REPO, issue=42, fence=1, start_run=start
    )
    assert bound["story_id"] == "story-42-" + "b" * 12
    kinds = [e.kind for e in ledger.fold()]
    assert kinds.index("story_bound") < kinds.index("intent")
    assert events == [("run_start", bound["story_id"])]
    bind_first_run(
        IntakeGate(Fake()), store, ledger, repository=REPO, issue=42, fence=2, start_run=start
    )
    assert len(events) == 1


def test_failed_start_result_is_recorded_as_failed_outcome(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 1,
                "decision_sha256": "a" * 64,
                "content_digest": "d" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    ledger = StageLedger(tmp_path, "story-42-" + "d" * 12)
    store = BindingStore(tmp_path, REPO, 42, "d" * 64)
    bind_first_run(
        IntakeGate(Fake()),
        store,
        ledger,
        repository=REPO,
        issue=42,
        fence=1,
        start_run=lambda _run_id: SimpleNamespace(outcome="BLOCKED", reason="run_refused"),
    )

    outcome = next(entry for entry in ledger.fold() if entry.kind == "outcome")
    assert outcome.fields["status"] == "failed"
    assert outcome.fields["result"] == "BLOCKED"
    assert outcome.fields["reason"] == "run_refused"


def test_bind_first_run_refuses_replaced_lock_before_start(tmp_path: Path) -> None:
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run
    from verdict.story_lifecycle.lease import LockLostError, StoryLease

    class Fake:
        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 1,
                "decision_sha256": "a" * 64,
                "content_digest": "e" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    ledger = StageLedger(tmp_path, "story-42-" + "e" * 12)
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    store = BindingStore(tmp_path, REPO, 42, "e" * 64)
    lock = ledger.directory / "lock"
    lock.rename(ledger.directory / "old-lock")
    lock.touch()
    before = ledger.path.read_bytes()

    with pytest.raises(LockLostError):
        bind_first_run(
            IntakeGate(Fake()),
            store,
            ledger,
            repository=REPO,
            issue=42,
            fence=lease.fence,
            start_run=lambda _run_id: None,
            lease=lease,
        )

    assert ledger.path.read_bytes() == before
    assert not store.path.exists()
    with pytest.raises(LockLostError):
        lease.release()


def test_first_run_start_is_authorized_by_separate_intake_recheck(tmp_path: Path) -> None:
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    recheck_calls = 0

    class Fake:
        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 1,
                "decision_sha256": "a" * 64,
                "content_digest": "c" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            nonlocal recheck_calls
            recheck_calls += 1
            return {"status": "accepted", "authorized": authorize()}

    ledger = StageLedger(tmp_path, "story-42-" + "c" * 12)
    store = BindingStore(tmp_path, REPO, 42, "c" * 64)
    bind_first_run(
        IntakeGate(Fake()),
        store,
        ledger,
        repository=REPO,
        issue=42,
        fence=1,
        start_run=lambda _run_id: None,
    )

    assert recheck_calls == 2


def test_resume_after_story_bound_without_run_intent_starts_once(tmp_path: Path) -> None:
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repo, issue):
            return {
                "status": "accepted",
                "seq": 7,
                "decision_sha256": "a" * 64,
                "content_digest": "b" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    story_id = "story-42-" + "b" * 12
    ledger = StageLedger(tmp_path, story_id)
    store = BindingStore(tmp_path, REPO, 42, "b" * 64)
    body = binding(story_id=story_id, run_id=story_id, content_digest="b" * 64)
    store.publish(body)
    ledger.append("story_bound", {"self_digest": body["self_digest"]}, fence=1)
    starts = []

    result = bind_first_run(
        IntakeGate(Fake()),
        store,
        ledger,
        repository=REPO,
        issue=42,
        fence=2,
        start_run=starts.append,
    )

    assert result["story_id"] == story_id
    assert starts == [story_id]
    assert [entry.kind for entry in ledger.fold()].count("intent") == 1


def test_unresolved_run_start_intent_is_not_resent_without_cleanup_proof(tmp_path: Path) -> None:
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repo, issue):
            return {
                "status": "accepted",
                "seq": 7,
                "decision_sha256": "a" * 64,
                "content_digest": "b" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    story_id = "story-42-" + "b" * 12
    ledger = StageLedger(tmp_path, story_id)
    store = BindingStore(tmp_path, REPO, 42, "b" * 64)
    body = binding(story_id=story_id, run_id=story_id, content_digest="b" * 64)
    store.publish(body)
    ledger.append("story_bound", {"self_digest": body["self_digest"]}, fence=1)
    ledger.append(
        "intent", {"effect_id": "effect", "effect_kind": "run_start", "target": story_id}, fence=1
    )
    starts = []

    with pytest.raises(ValueError, match="effect_unconfirmed"):
        bind_first_run(
            IntakeGate(Fake()),
            store,
            ledger,
            repository=REPO,
            issue=42,
            fence=2,
            start_run=starts.append,
        )

    assert starts == []
    assert [entry.kind for entry in ledger.fold()].count("intent") == 1


def test_lock_replaced_after_intent_prevents_run_dispatch(tmp_path: Path, monkeypatch):
    from verdict.story_lifecycle.binding import _ensure_run_started
    from verdict.story_lifecycle.lease import LockLostError, StoryLease

    ledger = StageLedger(tmp_path, "story-dispatch")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    append = lease.append
    starts = []

    def replace_after_intent(kind, fields):
        append(kind, fields)
        if kind == "intent":
            lock = ledger.directory / "lock"
            lock.rename(ledger.directory / "old-lock")
            lock.touch()

    monkeypatch.setattr(lease, "append", replace_after_intent)
    with pytest.raises(LockLostError):
        _ensure_run_started(
            ledger, "story-dispatch", fence=lease.fence, start_run=starts.append, lease=lease
        )
    assert starts == []
    assert ledger.fold()[-1].kind == "intent"
    with pytest.raises(LockLostError):
        lease.release()


def test_existing_binding_rechecks_its_pinned_intake_authority(tmp_path):
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    pinned = {"seq": 3, "decision_sha256": "a" * 64}

    class Fake:
        def __init__(self):
            self.expected_values = []

        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 9,
                "decision_sha256": "c" * 64,
                "content_digest": "b" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            self.expected_values.append(expected)
            return {"status": "accepted", "authorized": authorize()}

    store = BindingStore(tmp_path, REPO, 42, "b" * 64)
    store.publish(
        binding(
            story_id="story-42-" + "b" * 12,
            run_id="story-42-" + "b" * 12,
            intake_seq=pinned["seq"],
            intake_decision_sha256=pinned["decision_sha256"],
            content_digest="b" * 64,
        )
    )
    fake = Fake()
    ledger = StageLedger(tmp_path, "story-42-" + "b" * 12)
    bind_first_run(
        IntakeGate(fake),
        store,
        ledger,
        repository=REPO,
        issue=42,
        fence=1,
        start_run=lambda _run_id: None,
    )
    assert fake.expected_values[0] == pinned


def test_existing_binding_repairs_missing_story_bound_once(tmp_path):
    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 1,
                "decision_sha256": "b" * 64,
                "content_digest": "a" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    story_id = "story-42-" + "a" * 12
    store = BindingStore(tmp_path, REPO, 42, "a" * 64)
    core = store.publish(binding(story_id=story_id, run_id=story_id))
    ledger = StageLedger(tmp_path, story_id)
    starts = []
    bind_first_run(
        IntakeGate(Fake()),
        store,
        ledger,
        repository=REPO,
        issue=42,
        fence=2,
        start_run=starts.append,
    )
    entries = ledger.fold()
    assert [entry.kind for entry in entries].count("story_bound") == 1
    assert [entry.kind for entry in entries].count("intent") == 1
    assert (
        next(entry for entry in entries if entry.kind == "story_bound").fields["self_digest"]
        == core["self_digest"]
    )
    assert all(entry.fence == 2 for entry in entries)
    assert starts == [story_id]


def test_new_binding_created_at_is_current_utc_time(tmp_path):
    from datetime import datetime, timezone

    from verdict.story_lifecycle.binding import IntakeGate, bind_first_run

    class Fake:
        def verify_intake(self, repository, issue):
            return {
                "status": "accepted",
                "seq": 1,
                "decision_sha256": "b" * 64,
                "content_digest": "a" * 64,
            }

        def recheck_eligibility(self, expected, authorize):
            return {"status": "accepted", "authorized": authorize()}

    result = bind_first_run(
        IntakeGate(Fake()),
        BindingStore(tmp_path, REPO, 42, "a" * 64),
        StageLedger(tmp_path, "story-42-" + "a" * 12),
        repository=REPO,
        issue=42,
        fence=1,
        start_run=lambda _run_id: None,
    )
    timestamp = datetime.fromisoformat(result["created_at"].replace("Z", "+00:00"))
    assert timestamp.tzinfo == timezone.utc
    assert abs((datetime.now(timezone.utc) - timestamp).total_seconds()) < 10
