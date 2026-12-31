from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import controller_operations as operations
from verdict.story_lifecycle.lease import (
    LockLostError,
    StoryBusyError,
    StoryFencedOutError,
    StoryLease,
)
from verdict.story_lifecycle.ledger import StageEntry, StageLedger


def test_second_invocation_returns_story_busy_without_ledger_writes(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-busy")
    holder = StoryLease.acquire(ledger, ttl_seconds=30)
    try:
        before = ledger.path.read_bytes()
        with pytest.raises(StoryBusyError) as caught:
            StoryLease.acquire(ledger, ttl_seconds=30)
        assert caught.value.code == "story_busy"
        assert caught.value.holder_stale is False
        assert caught.value.owner == holder.owner
        assert ledger.path.read_bytes() == before
    finally:
        holder.release()


def test_interleaved_same_fence_append_blocks_lease_acquisition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = StageLedger(tmp_path, "story-acquire-race")
    append = ledger.append
    interleaved = False

    def interleave(kind: str, fields: dict[str, Any], **kwargs: Any) -> StageEntry:
        nonlocal interleaved
        if kind == "lease" and not interleaved:
            interleaved = True
            append("transition", {"state": "INTAKE"}, fence=kwargs["fence"])
        return append(kind, fields, **kwargs)

    monkeypatch.setattr(ledger, "append", interleave)
    with pytest.raises(StoryFencedOutError):
        StoryLease.acquire(ledger, ttl_seconds=30)
    assert interleaved
    assert [(entry.kind, entry.fence) for entry in ledger.fold()] == [("transition", 1)]


def test_restored_ledger_fences_current_writer_without_writes(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-restored")
    ledger.append("transition", {"state": "INTAKE"}, fence=1)
    older = ledger.path.read_bytes()
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    try:
        assert lease.fence == 2
        ledger.path.write_bytes(older)
        with pytest.raises(StoryFencedOutError) as caught:
            lease.append("transition", {"state": "RESEARCH"})
        assert caught.value.code == "fenced_out"
        with pytest.raises(StoryFencedOutError):
            lease.perform_effect(lambda: pytest.fail("displaced writer dispatched"))
        assert ledger.path.read_bytes() == older
    finally:
        with pytest.raises(StoryFencedOutError):
            lease.release()


def test_replaced_lock_refuses_append_and_effect(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-lock-lost")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    before = ledger.path.read_bytes()
    lock_path = ledger.directory / "lock"
    displaced = ledger.directory / "lock.displaced"
    lock_path.rename(displaced)
    lock_path.touch()
    effect_called = False

    def effect() -> None:
        nonlocal effect_called
        effect_called = True

    with pytest.raises(LockLostError) as caught:
        lease.perform_effect(effect)
    assert caught.value.code == "lock_lost"
    with pytest.raises(LockLostError):
        lease.append("intent", {})
    assert not effect_called
    assert ledger.path.read_bytes() == before
    with pytest.raises(LockLostError):
        lease.release()


@pytest.mark.parametrize("rollback", [True, False], ids=["same-fence-rollback", "higher-fence"])
def test_changed_ledger_blocks_append_and_dispatch(tmp_path: Path, rollback: bool) -> None:
    ledger = StageLedger(tmp_path, "story-changed")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    older = ledger.path.read_bytes()
    lease.append("intent", {"effect_id": "first"})
    if rollback:
        ledger.path.write_bytes(older)
    else:
        ledger.append("lease", {"action": "acquire"}, fence=lease.fence + 1)
    before = ledger.path.read_bytes()
    try:
        with pytest.raises(StoryFencedOutError):
            lease.perform_effect(lambda: pytest.fail("lost intent or fence"))
        with pytest.raises(StoryFencedOutError):
            lease.append("outcome", {})
    finally:
        with pytest.raises(StoryFencedOutError):
            lease.release()
    assert ledger.path.read_bytes() == before


def test_lock_replaced_during_ledger_verification_prevents_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = StageLedger(tmp_path, "story-replaced")
    lease = StoryLease.acquire(ledger, ttl_seconds=10)
    lock = ledger.directory / "lock"
    fold = ledger.fold

    def replace_during_fold():
        entries = fold()
        lock.unlink()
        lock.touch()
        return entries

    monkeypatch.setattr(ledger, "fold", replace_during_fold)
    try:
        with pytest.raises(LockLostError):
            lease.perform_effect(lambda: pytest.fail("lock changed during verification"))
    finally:
        with pytest.raises(LockLostError):
            lease.release()


def test_lock_symlink_cannot_change_target_permissions(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-symlink")
    ledger.directory.mkdir(parents=True)
    target = tmp_path / "unrelated"
    target.touch()
    target.chmod(0o644)
    (ledger.directory / "lock").symlink_to(target)
    with pytest.raises(LockLostError):
        StoryLease.acquire(ledger, ttl_seconds=10)
    assert target.stat().st_mode & 0o777 == 0o644
    assert not ledger.path.exists()


def test_takeover_before_worker_registration_then_clean_reacquire(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-early")
    ledger.append("lease", {"action": "acquire"}, fence=1)
    run_dir = tmp_path / "runs" / "story-early"
    with StoryLease.acquire(ledger, ttl_seconds=10, run_dir=run_dir) as lease:
        assert lease.recovering
        assert lease.fence == 2
        assert not run_dir.exists()
    with StoryLease.acquire(ledger, ttl_seconds=10) as lease:
        assert not lease.recovering
        assert lease.fence == 3


def test_contender_does_not_change_lock_metadata(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-lock")
    with StoryLease.acquire(ledger, ttl_seconds=10):
        lock = ledger.directory / "lock"
        before = lock.stat()
        with pytest.raises(StoryBusyError):
            StoryLease.acquire(ledger, ttl_seconds=10)
        assert lock.stat().st_ctime_ns == before.st_ctime_ns


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX process signals")
def test_sigkill_takeover_empties_generation_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = StageLedger(tmp_path, "story-killed")
    run_dir = tmp_path / "runs" / "story-killed"
    code = """
import signal, sys
from pathlib import Path
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.lease import StoryLease
lease = StoryLease.acquire(StageLedger(Path(sys.argv[1]), "story-killed"), ttl_seconds=60)
print("ready", flush=True)
signal.pause()
"""
    with (
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE
        ) as owner,
        subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"]) as worker,
    ):
        try:
            assert owner.stdout and owner.stdout.readline() == b"ready\n"
            operations.activate_generation(run_dir, "previous", time.monotonic() + 60)
            operations.bind_controller(run_dir, "previous", operations.process_identity(owner.pid))
            with operations._locked_state(run_dir) as state:
                state["workers"] = [
                    {"token": "previous", "identity": operations.process_identity(worker.pid)}
                ]
                state["containment"] = {"token": "previous"}
            owner.kill()
            assert owner.wait(timeout=5) == -signal.SIGKILL
            assert worker.poll() is None

            # Substitute only the kernel cgroup files; use real revocation, kill
            # polling, cleanup and a live worker reaped by the test process.
            leaf = tmp_path / "leaf"
            leaf.mkdir()
            monkeypatch.setattr(operations, "_containment_path", lambda record, token: leaf)
            write, read = Path.write_text, Path.read_text
            observed = []

            def fake_write(path: Path, data: str, *args, **kwargs) -> int:
                if path == leaf / "cgroup.kill":
                    assert data == "1"
                    assert operations.read_state(run_dir)["active"] is False
                    assert ledger.fold()[-1].fields["state"] == "RECOVERING"
                    worker.kill()
                    worker.wait(timeout=5)
                    return 1
                return write(path, data, *args, **kwargs)

            def fake_read(path: Path, *args, **kwargs) -> str:
                if path == leaf / "cgroup.events":
                    observed.append(worker.poll())
                    return f"populated {int(worker.poll() is None)}\n"
                return read(path, *args, **kwargs)

            monkeypatch.setattr(Path, "write_text", fake_write)
            monkeypatch.setattr(Path, "read_text", fake_read)
            with StoryLease.acquire(ledger, ttl_seconds=30, run_dir=run_dir) as replacement:
                assert replacement.fence == 2
                assert replacement.recovering
                assert ledger.fold()[-1].fields["action"] == "takeover"
                with pytest.raises(StoryBusyError) as busy:
                    StoryLease.acquire(ledger, ttl_seconds=30)
                assert busy.value.owner == replacement.owner

                def dispatch() -> None:
                    assert observed == [-signal.SIGKILL]
                    assert operations.read_state(run_dir)["workers"] == []
                    assert not leaf.exists()

                replacement.perform_effect(dispatch)
        finally:
            owner.kill()
            worker.kill()


def test_uncertain_cleanup_never_releases_or_admits_next_dispatch(tmp_path: Path) -> None:
    ledger = StageLedger(tmp_path, "story-pending")
    ledger.append("lease", {"action": "acquire"}, fence=1)
    run_dir = tmp_path / "runs" / "story-pending"
    operations.activate_generation(run_dir, "prior", time.monotonic() + 60)
    operations.bind_controller(run_dir, "prior", None)
    with operations._locked_state(run_dir) as state:
        state["pending"] = ["unknown"]
    for fence in (2, 3):
        with (
            pytest.raises(operations.OwnershipError, match="pending worker"),
            StoryLease.acquire(ledger, ttl_seconds=10, run_dir=run_dir),
        ):
            pytest.fail("unverified takeover dispatched")
        assert ledger.fold()[-1].fields["action"] == "takeover"
        assert ledger.fold()[-1].fence == fence
        with pytest.raises(operations.OwnershipError, match="run directory"):
            StoryLease.acquire(ledger, ttl_seconds=10)


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="requires POSIX process signals")
def test_sigstopped_holder_past_expiry_is_not_displaced(tmp_path: Path) -> None:
    home = tmp_path / "home"
    story_id = "story-paused"
    code = """
import sys
from pathlib import Path
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.lease import StoryLease
lease = StoryLease.acquire(StageLedger(Path(sys.argv[1]), sys.argv[2]), ttl_seconds=0.2)
print('acquired', flush=True)
try:
    sys.stdin.readline()
finally:
    lease.release()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(home), story_id],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "acquired"
        os.kill(process.pid, signal.SIGSTOP)
        time.sleep(0.35)
        ledger = StageLedger(home, story_id)
        with pytest.raises(StoryBusyError) as caught:
            StoryLease.acquire(ledger, ttl_seconds=1)
        assert caught.value.code == "story_busy"
        assert caught.value.holder_stale is True
        assert caught.value.owner is not None
        assert caught.value.owner["pid"] == process.pid
        os.kill(process.pid, signal.SIGCONT)
        assert process.stdin is not None
        process.stdin.write("release\n")
        process.stdin.flush()
        assert process.wait(timeout=5) == 0, (
            process.stderr.read() if process.stderr is not None else "child failed"
        )
        next_holder = StoryLease.acquire(ledger, ttl_seconds=1)
        try:
            entries = ledger.fold()
            leases = [entry for entry in entries if entry.kind == "lease"]
            assert [entry.fields["action"] for entry in leases] == ["acquire", "release", "acquire"]
            assert leases[0].fence == 1
            assert leases[1].fence == 1
            assert leases[2].fence == 2
            assert next_holder.fence == 2
        finally:
            next_holder.release()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
