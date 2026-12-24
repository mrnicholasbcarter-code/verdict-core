"""Detached push worktree with run locking and fail-closed ownership records.

A worktree is removed on exit only after a successful holder scan finds no process
whose working directory is inside it (and when the caller has not marked push
quiescence uncertain). If the holder scan cannot run, finds a holder, or push group
termination is uncertain, the worktree is retained and reported. No ``git worktree
prune`` is ever run. On SIGKILL no cleanup runs: ``owner.json`` stays ``push_running``
and the next delivery reports it without removing it.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from verdict.repository_identity import resolve_repository


class DeliveryBusyError(RuntimeError):
    """Raised when another delivery owns this run's lock."""

    code = "delivery_in_progress"


@dataclass(frozen=True, slots=True)
class RetainedWorktree:
    """A non-closed ownership record from an earlier delivery attempt."""

    run_id: str
    attempt_id: str
    worktree_path: Path
    removal_command: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class DeliveryWorktree:
    """Own an isolated detached push checkout for one delivery attempt.

    The context yields the worktree ``Path``. Older non-closed ownership records
    for this repository are exposed on ``retained`` and never removed here.
    """

    def __init__(
        self,
        repository_root: Path,
        home: Path,
        run_id: str,
        head_sha: str | None = None,
        *,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.repository_root = repository_root.expanduser().resolve()
        self.home = home.expanduser().resolve()
        self.run_id = run_id
        self.attempt_id = uuid.uuid4().hex
        self._runner = runner
        self.repository_key = self._repository_key()
        self.delivery_root = self.home / "repos" / self.repository_key / "deliver"
        self.run_dir = self.delivery_root / run_id
        self.lock_path = self.delivery_root / f"{run_id}.lock"
        self.attempt_dir = self.run_dir / self.attempt_id
        self.path = self.attempt_dir / "push" / "worktree"
        self.owner_path = self.attempt_dir / "owner.json"
        self.head_sha = head_sha
        self.retained: list[RetainedWorktree] = []
        self.retain_worktree = False
        self._preserve_on_exit = False
        self._started_at = ""
        self._lock_file: BinaryIO | None = None

    def _git(self, cwd: Path, *args: str) -> str:
        argv = ["git", "-C", str(cwd), *args]
        if self._runner is not None:
            result = self._runner(argv, cwd)
            if getattr(result, "returncode", 1) != 0:
                raise RuntimeError("git command failed")
            return str(getattr(result, "stdout", "") or "").strip()
        result = subprocess.run(argv, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError("git command failed")
        return result.stdout.strip()

    def _repository_key(self) -> str:
        try:
            return resolve_repository(self.repository_root).key
        except (OSError, ValueError):
            digest = hashlib.sha256(str(self.repository_root).encode()).hexdigest()[:12]
            return f"{self.repository_root.name}-local-{digest}"

    def _reject_nested_paths(self) -> None:
        def within(child: Path, parent: Path) -> bool:
            return child == parent or parent in child.parents

        if within(self.home, self.repository_root) or within(self.repository_root, self.home):
            raise ValueError("home_inside_checkout: home and repository must be separate")
        listing = self._git(self.repository_root, "worktree", "list", "--porcelain")
        for line in listing.splitlines():
            if line.startswith("worktree "):
                checkout = Path(line.removeprefix("worktree ")).resolve()
                if within(checkout, self.home):
                    continue
                if within(self.home, checkout):
                    raise ValueError("home_inside_checkout: home is inside a repository worktree")

    def _owner_record(self, state: str) -> dict[str, object]:
        now = _utc_now()
        record: dict[str, object] = {
            "repository_key": self.repository_key,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "worktree_path": str(self.path),
            "creating_pid": os.getpid(),
            "started_at": self._started_at or now,
            "updated_at": now,
            "state": state,
        }
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        record["self_digest"] = hashlib.sha256(canonical).hexdigest()
        return record

    def _write_owner(self, state: str) -> None:
        data = json.dumps(self._owner_record(state), sort_keys=True).encode() + b"\n"
        temporary = self.owner_path.with_name(f".tmp-{uuid.uuid4().hex}")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.owner_path)
            directory_fd = os.open(self.attempt_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            with contextlib.suppress(OSError):
                temporary.unlink()

    def _inspect_retained(self) -> None:
        if not self.run_dir.exists():
            return
        for owner_path in sorted(self.run_dir.glob("*/owner.json")):
            try:
                if owner_path.is_symlink() or not owner_path.is_file():
                    continue
                raw = owner_path.read_bytes()
                record = json.loads(raw)
                if not isinstance(record, dict):
                    continue
                unsigned = {k: v for k, v in record.items() if k != "self_digest"}
                expected_digest = hashlib.sha256(
                    json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                if record.get("self_digest") != expected_digest:
                    continue
                if record.get("repository_key") != self.repository_key:
                    continue
                if record.get("state") not in {"push_running", "retained"}:
                    continue
                worktree = Path(str(record["worktree_path"]))
                self.retained.append(
                    RetainedWorktree(
                        run_id=str(record["run_id"]),
                        attempt_id=str(record["attempt_id"]),
                        worktree_path=worktree,
                        removal_command=f"git worktree remove --force {worktree}",
                    )
                )
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _has_holder(self) -> bool:
        """True when a process cwd is inside the worktree; raise OSError if /proc scan fails."""
        proc = Path("/proc")
        target_root = self.path.resolve(strict=False)
        for entry in proc.iterdir():
            if not entry.name.isdigit() or entry.name == str(os.getpid()):
                continue
            try:
                raw_target = os.readlink(entry / "cwd")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                # Processes owned by other users or already exited are not holders of
                # our private 0700 worktree. A failing /proc listing raises OSError above.
                continue
            resolved = Path(raw_target).resolve(strict=False)
            if resolved == target_root or target_root in resolved.parents:
                return True
        return False

    def __enter__(self) -> Path:
        self._reject_nested_paths()
        self.delivery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.delivery_root.chmod(0o700)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        self._lock_file = os.fdopen(fd, "a+b")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_file.close()
            self._lock_file = None
            raise DeliveryBusyError("delivery_in_progress") from exc
        try:
            self._inspect_retained()
            self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.run_dir.chmod(0o700)
            self.attempt_dir.mkdir(mode=0o700)
            (self.attempt_dir / "push").mkdir(mode=0o700)
            self._started_at = _utc_now()
            commit = self.head_sha or self._git(self.repository_root, "rev-parse", "HEAD")
            self._git(self.repository_root, "worktree", "add", "--detach", str(self.path), commit)
            self.path.mkdir(parents=True, exist_ok=True)
            self._write_owner("push_running")
            return self.path
        except BaseException:
            self._release_lock()
            raise

    def _release_lock(self) -> None:
        if self._lock_file is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        try:
            scan_failed = False
            try:
                held = self._has_holder()
            except OSError:
                held = True
                scan_failed = True
            if self.retain_worktree or self._preserve_on_exit or held or scan_failed:
                self._write_owner("retained")
            else:
                self._git(self.repository_root, "worktree", "remove", "--force", str(self.path))
                self._write_owner("closed")
        except BaseException:
            with contextlib.suppress(BaseException):
                self._write_owner("retained")
        finally:
            self._release_lock()
        return False


__all__ = ["DeliveryBusyError", "DeliveryWorktree", "RetainedWorktree"]
