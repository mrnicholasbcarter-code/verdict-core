"""Single-host story ownership lock and informational lease records."""

from __future__ import annotations

import errno
import fcntl
import math
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO

from verdict.orchestration.controller_operations import process_identity
from verdict.story_lifecycle.ledger import StageLedger


class StoryFencedOutError(RuntimeError):
    """The ledger no longer contains the lease's current fence."""

    code = "fenced_out"

    def __init__(self) -> None:
        super().__init__(self.code)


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
        self, ledger: StageLedger, lock_file: BinaryIO, owner: dict[str, Any], fence: int
    ) -> None:
        self.ledger = ledger
        self._lock_file = lock_file
        self.owner = owner
        self.fence = fence
        self._released = False

    @classmethod
    def acquire(cls, ledger: StageLedger, *, ttl_seconds: float) -> StoryLease:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive and finite")
        ledger.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = ledger.directory / "lock"
        lock_file = path.open("a+b")
        os.fchmod(lock_file.fileno(), 0o600)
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
        except LockLostError:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
            raise

        try:
            owner = process_identity(os.getpid())
            if owner is None:
                raise RuntimeError("story owner process identity unavailable")
            owner = {key: owner[key] for key in ("pid", "boot", "start", "pgid", "sid")}
            entries = ledger.fold()
            fence = max((entry.fence for entry in entries), default=0) + 1
            acquired = datetime.now(timezone.utc)
            ledger.append(
                "lease",
                {
                    "action": "acquire",
                    "owner": owner,
                    "acquired_at": acquired.isoformat(),
                    "expires_at": (acquired + timedelta(seconds=ttl_seconds)).isoformat(),
                },
                fence=fence,
            )
            return cls(ledger, lock_file, owner, fence)
        except BaseException:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()
            raise

    def append(self, kind: str, fields: dict[str, Any]) -> None:
        """Append only while this holder still owns the current fence."""
        self._assert_owned()
        self.ledger.append(kind, fields, fence=self.fence)

    def perform_effect(self, effect: Callable[[], Any]) -> Any:
        """Run an effect only while both the lock path and fence still match."""
        self._assert_owned()
        return effect()

    def _assert_owned(self) -> None:
        if self._released:
            raise LockLostError()
        _check_lock_path(self.ledger, self._lock_file)
        entries = self.ledger.fold()
        if not entries or entries[-1].fence != self.fence:
            raise StoryFencedOutError()

    def release(self) -> None:
        """Record release and relinquish the kernel lock."""
        if self._released:
            return
        try:
            self._assert_owned()
            self.ledger.append(
                "lease",
                {"action": "release", "owner": self.owner, "released_at": _now()},
                fence=self.fence,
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


def _active_lease(ledger: StageLedger) -> tuple[dict[str, Any] | None, bool]:
    """Report the last unreleased owner; expiry informs but never permits takeover."""
    entries = ledger.fold()
    active: dict[str, Any] | None = None
    for entry in entries:
        if entry.kind != "lease":
            continue
        if entry.fields.get("action") == "acquire":
            active = entry.fields
        elif entry.fields.get("action") == "release":
            active = None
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
