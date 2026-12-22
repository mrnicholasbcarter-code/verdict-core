from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from verdict.story_lifecycle.lease import (
    LockLostError,
    StoryBusyError,
    StoryFencedOutError,
    StoryLease,
)
from verdict.story_lifecycle.ledger import StageLedger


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
    assert not effect_called
    assert ledger.path.read_bytes() == before
    with pytest.raises(LockLostError):
        lease.release()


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
