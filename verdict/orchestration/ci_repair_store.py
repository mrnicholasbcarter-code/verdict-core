"""Durable CI repair accounting. No rerun, comment, push, or model call."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from verdict.orchestration.ci_repair_repro import RepairPolicy, require_repair_admission

MAX_FIX_ATTEMPTS = 2
MAX_RERUNS = 2
DEFAULT_LOOP_DEADLINE_S = 10800.0
RECORD_FILE = "ci_repair.json"
DIGEST_FILE = "ci_repair.sha256"
LOCK_FILE = "ci_repair.lock"
SCHEMA = "verdict.ci-repair/v1"


class CiRepairRecordError(ValueError):
    """Fail-closed accounting error with a stable stop code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class CiRepairLock:
    """Exclusive non-blocking lock for one delivery's repair record."""

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = Path(run_dir)
        self._fd: int | None = None

    def __enter__(self) -> CiRepairLock:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        path = self.run_dir / LOCK_FILE
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise CiRepairRecordError("loop_locked") from exc
        self._fd = fd
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._fd is None:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


def ensure_ci_repair_record(
    run_dir: Path, *, head_sha: str, attempts_cap: int = MAX_FIX_ATTEMPTS
) -> dict[str, Any]:
    """Create or reload the accounting record. Never resets spent attempts."""
    cap = _cap(attempts_cap)
    head = _head(head_sha)
    with CiRepairLock(run_dir):
        path = Path(run_dir) / RECORD_FILE
        if path.exists() or (Path(run_dir) / DIGEST_FILE).exists():
            record = load_ci_repair_record(run_dir)
            if int(record["attempts_cap"]) > MAX_FIX_ATTEMPTS:
                raise CiRepairRecordError("attempts_cap")
            return record
        now = datetime.now(timezone.utc)
        record = {
            "schema": SCHEMA,
            "head_sha": head,
            "attempts": 0,
            "attempts_cap": cap,
            "attempt_state": "idle",
            "reruns": 0,
            "reruns_cap": MAX_RERUNS,
            "deadline": (now + timedelta(seconds=DEFAULT_LOOP_DEADLINE_S))
            .isoformat()
            .replace("+00:00", "Z"),
            "records": [
                {
                    "head": head,
                    "parent": "",
                    "origin": "delivery",
                    "tree_digest": "sha256:" + hashlib.sha256(head.encode()).hexdigest(),
                    "attempt": 0,
                    "state": "observed",
                }
            ],
        }
        _save_unlocked(run_dir, record)
        return record


def load_ci_repair_record(run_dir: Path) -> dict[str, Any]:
    """Load and verify the digest-bound record."""
    return _load_unlocked(run_dir)


def start_ci_repair_attempt(run_dir: Path) -> dict[str, Any]:
    """Count one fix attempt before any repair work is launched."""
    with CiRepairLock(run_dir):
        record = load_ci_repair_record(run_dir)
        cap = _cap(int(record["attempts_cap"]))
        attempts = int(record["attempts"])
        if attempts >= cap:
            raise CiRepairRecordError("attempts_exhausted")
        record["attempts"] = attempts + 1
        record["attempt_state"] = "started"
        _save_unlocked(run_dir, record)
        return record


def observe_ci_repair(
    run_dir: Path, *, head_sha: str, spend_attempt: bool = False, attempts_cap: int = 2
) -> dict[str, Any]:
    """Persist accounting for a red delivery. Diagnosis never spends an attempt."""
    record = ensure_ci_repair_record(run_dir, head_sha=head_sha, attempts_cap=attempts_cap)
    if spend_attempt:
        return start_ci_repair_attempt(run_dir)
    return record


def record_ci_repair_exhausted(
    run_dir: Path,
    *,
    attempts_spent: int,
    attempts_cap: int,
    last_failure: dict[str, Any],
    policy: RepairPolicy | None = None,
) -> dict[str, Any]:
    """Persist a truthful exhausted outcome; this function never marks a pass."""
    require_repair_admission(policy)
    cap = _cap(attempts_cap)
    if (
        isinstance(attempts_spent, bool)
        or not isinstance(attempts_spent, int)
        or attempts_spent != cap
    ):
        raise CiRepairRecordError("attempts_exhausted")
    head = _head(str(last_failure.get("head_sha") or ""))
    ensure_ci_repair_record(run_dir, head_sha=head, attempts_cap=cap)
    with CiRepairLock(run_dir):
        record = load_ci_repair_record(run_dir)
        if record["attempts"] != attempts_spent or record["attempts_cap"] != cap:
            raise CiRepairRecordError("attempt_accounting_mismatch")
        record.update(
            {
                "attempts": attempts_spent,
                "attempts_spent": attempts_spent,
                "attempt_state": "exhausted",
                "status": "exhausted",
                "last_failure": dict(last_failure),
                "passed": False,
            }
        )
        _save_unlocked(run_dir, record)
        return record


def _cap(value: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_FIX_ATTEMPTS
    ):
        raise CiRepairRecordError("attempts_cap")
    return value


def _head(value: str) -> str:
    head = value.lower()
    if len(head) != 40 or any(ch not in "0123456789abcdef" for ch in head):
        raise CiRepairRecordError("record_invalid")
    return head


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _load_unlocked(run_dir: Path) -> dict[str, Any]:
    path = Path(run_dir) / RECORD_FILE
    digest_path = Path(run_dir) / DIGEST_FILE
    try:
        raw = path.read_bytes()
        digest = digest_path.read_text(encoding="utf-8").strip()
        parsed = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CiRepairRecordError("record_invalid") from exc
    if digest != _digest(raw) or not isinstance(parsed, dict):
        raise CiRepairRecordError("record_invalid")
    return parsed


def _save_unlocked(run_dir: Path, record: dict[str, Any]) -> None:
    data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write(Path(run_dir) / RECORD_FILE, data)
    _atomic_write(Path(run_dir) / DIGEST_FILE, (_digest(data) + "\n").encode("utf-8"))


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
