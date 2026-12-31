"""Single-host story ownership lock and informational lease records."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import math
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

from verdict.closeout.ledger import GENESIS
from verdict.orchestration import controller_operations as operations
from verdict.story_lifecycle.ledger import StageEntry, StageLedger
from verdict.story_lifecycle.ledger import StoryFencedOutError as StoryFencedOutError


class LockLostError(RuntimeError):
    """The held lock file was replaced at its pathname."""

    code = "lock_lost"

    def __init__(self) -> None:
        super().__init__(self.code)


class StoryBusyError(RuntimeError):
    """Another invocation still owns the story lock."""

    code = "story_busy"

    def __init__(self, owner: dict[str, Any] | None, *, holder_stale: bool) -> None:
        self.owner = owner
        self.holder_stale = holder_stale
        super().__init__(self.code)


class StoryLease:
    """A nonblocking process lock held for one story invocation."""

    def __init__(
        self, ledger: StageLedger, lock_file: BinaryIO, owner: dict[str, Any], entry: StageEntry
    ) -> None:
        self.ledger = ledger
        self._lock_file = lock_file
        self.owner = owner
        self.fence = entry.fence
        self.recovering = entry.fields["action"] == "takeover"
        self._tail = entry.sha256
        self._released = False

    @classmethod
    def acquire(
        cls, ledger: StageLedger, *, ttl_seconds: float, run_dir: Path | None = None
    ) -> StoryLease:
        """Hold the story lock. Takeover requires the authoritative orchestration run directory."""
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive and finite")
        ledger.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = ledger.directory / "lock"
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LockLostError() from exc
            raise
        lock_file = os.fdopen(fd, "r+b")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            owner, stale = _active_lease(ledger)
            raise StoryBusyError(owner, holder_stale=stale) from exc
        try:
            _check_lock_path(ledger, lock_file)
            os.fchmod(lock_file.fileno(), 0o600)
            owner = operations.process_identity(os.getpid())
            if owner is None:
                raise RuntimeError("story owner process identity unavailable")
            owner = {key: owner[key] for key in ("pid", "boot", "start", "pgid", "sid")}
            entries = ledger.fold()
            expected_prev = entries[-1].sha256 if entries else GENESIS
            fence = max((entry.fence for entry in entries), default=0) + 1
            acquired = datetime.now(timezone.utc)
            takeover = _unreleased(entries) is not None
            if takeover and (run_dir is None or run_dir.name != ledger.directory.name):
                raise operations.OwnershipError("takeover requires the story run directory")
            _check_lock_path(ledger, lock_file)
            if any(item.fence >= fence for item in ledger.fold()):
                raise StoryFencedOutError()
            _check_lock_path(ledger, lock_file)
            entry = ledger.append(
                "lease",
                {
                    "action": "takeover" if takeover else "acquire",
                    **({"state": "RECOVERING"} if takeover else {}),
                    "owner": owner,
                    "acquired_at": acquired.isoformat(),
                    "expires_at": (acquired + timedelta(seconds=ttl_seconds)).isoformat(),
                },
                fence=fence,
                expected_prev=expected_prev,
            )
            lease = cls(ledger, lock_file, owner, entry)
            if takeover:
                assert run_dir is not None
                # Never record a release on failed cleanup: the next owner must retry.
                lease.perform_effect(lambda: _revoke_workers(run_dir))
                lease._assert_owned()
            return lease
        except BaseException:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
            raise

    def append(self, kind: str, fields: dict[str, Any]) -> None:
        """Append only while this holder still owns the current fence."""
        self._assert_owned()
        _check_lock_path(self.ledger, self._lock_file)
        self._tail = self.ledger.append(
            kind, fields, fence=self.fence, expected_prev=self._tail
        ).sha256

    def perform_effect(self, effect: Callable[[], Any]) -> Any:
        """Run an effect only while both the lock path and fence still match."""
        self._assert_owned()
        return effect()

    def _assert_owned(self) -> None:
        if self._released:
            raise LockLostError()
        _check_lock_path(self.ledger, self._lock_file)
        entries = self.ledger.fold()
        _check_lock_path(self.ledger, self._lock_file)
        if (
            not entries
            or max(entry.fence for entry in entries) > self.fence
            or entries[-1].fence != self.fence
            or entries[-1].sha256 != self._tail
        ):
            raise StoryFencedOutError()

    def release(self) -> None:
        """Record release and relinquish the kernel lock."""
        if self._released:
            return
        try:
            self._assert_owned()
            _check_lock_path(self.ledger, self._lock_file)
            self.ledger.append(
                "lease",
                {"action": "release", "owner": self.owner, "released_at": _now()},
                fence=self.fence,
                expected_prev=self._tail,
            )
        finally:
            self._released = True
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()

    def __enter__(self) -> StoryLease:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()


def _check_lock_path(ledger: StageLedger, lock_file: BinaryIO) -> None:
    """Require the open lock inode to remain reachable at its authoritative path."""
    held = os.fstat(lock_file.fileno())
    try:
        current = os.stat(ledger.directory / "lock", follow_symlinks=False)
    except OSError as exc:
        raise LockLostError() from exc
    if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
        raise LockLostError()


def _revoke_workers(run_dir: Path) -> None:
    """Close registration first, then require cleanup_workers' populated=0 proof."""
    state = operations.read_state(run_dir)
    if not state and not (run_dir / operations.STATE_FILE).exists():
        return  # The previous writer died before a generation was registered.
    token = state.get("token")
    if not isinstance(token, str) or not token:
        raise operations.OwnershipError("invalid previous generation")
    operations.revoke_generation(run_dir, token)
    revoked = operations.read_state(run_dir)
    if revoked.get("token") != token or revoked.get("active") is not False:
        raise operations.OwnershipError("generation changed during revocation")
    controller = revoked.get("controller")
    uncertain = revoked.get("controller_spawn_pending") or (
        controller is not None
        and (
            not isinstance(controller, dict)
            or operations.process_identity(controller["pid"]) is not None
        )
    )
    asyncio.run(
        operations.cleanup_workers(run_dir, snapshot=revoked, revocation_verified=not uncertain)
    )


def _unreleased(entries: list[StageEntry]) -> dict[str, Any] | None:
    for entry in reversed(entries):
        if entry.kind == "lease":
            return None if entry.fields.get("action") == "release" else entry.fields
    return None


def _active_lease(ledger: StageLedger) -> tuple[dict[str, Any] | None, bool]:
    """Report the last unreleased owner; expiry informs but never permits takeover."""
    active = _unreleased(ledger.fold())
    if active is None:
        return None, False
    owner = active.get("owner")
    if not isinstance(owner, dict):
        return None, False
    expires_at = active.get("expires_at")
    if not isinstance(expires_at, str):
        return owner, False
    try:
        expiry = datetime.fromisoformat(expires_at)
        stale = expiry <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        stale = False
    return owner, stale


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
