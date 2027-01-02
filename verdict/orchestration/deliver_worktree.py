"""Detached push worktree with run locking and fail-closed ownership records.

Removal happens only after quiescence is unproven nowhere: a holder scan finds no
process holding the worktree and the caller has not marked push quiescence
uncertain. Otherwise the worktree is retained and reported. No ``git worktree
prune`` is ever run. On SIGKILL no cleanup runs: ``owner.json`` stays
``push_running`` and later deliveries report it without removing it. A new push of
that run waits until :mod:`.deliver_guard` sees the earlier one is gone.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from verdict.orchestration.deliver_guard import boot_id, sealed
from verdict.orchestration.deliver_publish import CommandResult, CommandRunner
from verdict.repository_identity import resolve_repository


class DeliveryBusyError(RuntimeError):
    """Raised when another delivery owns this run's lock."""

    code = "delivery_in_progress"


@dataclass(frozen=True, slots=True)
class RetainedWorktree:
    """A non-closed ownership record left for manual cleanup."""

    run_id: str
    attempt_id: str
    worktree_path: Path
    removal_command: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class DeliveryWorktree:
    """Own an isolated detached push checkout for one delivery attempt."""

    def __init__(
        self,
        repository_root: Path,
        home: Path,
        run_id: str,
        head_sha: str | None = None,
        *,
        runner: Callable[..., Any] | None = None,
        repository_key: str | None = None,
        acquire_lock: bool = True,
        holder_scan: Callable[[Path], bool] | None = None,
    ) -> None:
        self.repository_root = repository_root.expanduser().resolve()
        self.home = home.expanduser().resolve()
        self.run_id = run_id
        self.attempt_id = uuid.uuid4().hex
        self._runner = runner
        self.repository_key = repository_key or self._repository_key()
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
        self._acquire_lock = acquire_lock
        self._holder_scan = holder_scan
        self._started_at = ""
        self._lock_file: BinaryIO | None = None
        #: ``None``: no push started. ``0``: one was being started. Else its session id.
        self.push_session: int | None = None

    def tracking(self, push: Callable[..., CommandResult]) -> CommandRunner:
        """``push``, with the session of what it starts written to this attempt's record."""

        def run(argv: Sequence[str], cwd: Path | None) -> CommandResult:
            self._record_push(0)
            return push(argv, cwd, on_spawn=self._record_push)

        return run

    def _record_push(self, session: int) -> None:
        self.push_session = session
        self._write_owner("push_running")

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
            raise ValueError("home_inside_checkout")
        listing = self._git(self.repository_root, "worktree", "list", "--porcelain")
        for line in listing.splitlines():
            if line.startswith("worktree "):
                checkout = Path(line.removeprefix("worktree ")).resolve()
                if within(checkout, self.home):
                    continue
                if within(self.home, checkout):
                    raise ValueError("home_inside_checkout")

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
            "push_session": self.push_session,
            "push_boot": boot_id(),
        }
        return sealed(record)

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

    def _record_self_retained(self) -> None:
        if not any(r.attempt_id == self.attempt_id for r in self.retained):
            self.retained.append(
                RetainedWorktree(
                    run_id=self.run_id,
                    attempt_id=self.attempt_id,
                    worktree_path=self.path,
                    removal_command=f"git worktree remove --force {self.path}",
                )
            )

    def _inspect_retained(self) -> None:
        # List non-closed records for this repository across all run directories.
        if not self.delivery_root.exists():
            return
        for owner_path in sorted(self.delivery_root.glob("*/*/owner.json")):
            if owner_path == self.owner_path:
                continue
            try:
                if owner_path.is_symlink() or not owner_path.is_file():
                    continue
                record = json.loads(owner_path.read_bytes())
                if not isinstance(record, dict):
                    continue
                unsigned = {k: v for k, v in record.items() if k != "self_digest"}
                expected = hashlib.sha256(
                    json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                if record.get("self_digest") != expected:
                    continue
                if record.get("repository_key") != self.repository_key:
                    continue
                if record.get("state") not in {"push_running", "review_running", "retained"}:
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
        """True when holders exist or own processes cannot be inspected (veto)."""
        return _has_process_holder(self.path, self._holder_scan)

    def __enter__(self) -> Path:
        self._reject_nested_paths()
        self.delivery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.delivery_root.chmod(0o700)
        if self._acquire_lock:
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
            self._write_owner("push_running")
            commit = self.head_sha or self._git(self.repository_root, "rev-parse", "HEAD")
            self._git(self.repository_root, "worktree", "add", "--detach", str(self.path), commit)
            self.path.mkdir(parents=True, exist_ok=True)
            return self.path
        except BaseException:
            if self.owner_path.exists():
                if self.path.is_dir():
                    with contextlib.suppress(Exception):
                        self._write_owner("retained")
                        self._record_self_retained()
                else:
                    with contextlib.suppress(OSError):
                        self.owner_path.unlink()
            self._release_lock()
            raise

    def _release_lock(self) -> None:
        if self._lock_file is not None:
            # Close only: LOCK_UN would also drop the lock for a process still holding it.
            self._lock_file.close()
            self._lock_file = None

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        try:
            try:
                held = self._has_holder()
            except OSError:
                held = True
            if self.retain_worktree or self._preserve_on_exit or held:
                self._write_owner("retained")
                self._record_self_retained()
            else:
                try:
                    self._git(self.repository_root, "worktree", "remove", "--force", str(self.path))
                except Exception:
                    self._write_owner("retained")
                    self._record_self_retained()
                else:
                    self._write_owner("closed")
        except BaseException:
            with contextlib.suppress(BaseException):
                self._write_owner("retained")
            self._record_self_retained()
        finally:
            self._release_lock()
        return False


def _has_process_holder(target: Path, holder_scan: Callable[[Path], bool] | None) -> bool:
    if holder_scan is not None:
        return bool(holder_scan(target))
    target_root = target.resolve(strict=False)
    euid = os.geteuid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or entry.name == str(os.getpid()):
            continue
        try:
            uid = os.stat(entry).st_uid
        except (FileNotFoundError, ProcessLookupError):
            continue
        try:
            fd_entries = list((entry / "fd").iterdir())
        except PermissionError:
            if uid == euid:
                return True
            continue
        except (FileNotFoundError, ProcessLookupError):
            continue
        for link in (entry / "cwd", *fd_entries):
            try:
                raw_target = os.readlink(link)
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError:
                if uid == euid:
                    return True
                continue
            if not raw_target.startswith("/"):
                continue
            if raw_target.endswith(" (deleted)"):
                raw_target = raw_target[: -len(" (deleted)")]
            resolved = Path(raw_target).resolve(strict=False)
            if resolved == target_root or target_root in resolved.parents:
                return True
    return False


class ReviewCheckoutError(RuntimeError):
    """Raised when an exact review head cannot be checked out and verified."""

    code = "head_moved"

    def __init__(self) -> None:
        super().__init__(self.code)


class ReviewWorktree:
    """Own one lazy, short-lived detached review worktree at an exact SHA.

    Lives at ``<home>/repos/<key>/deliver/<run_id>/<attempt_id>/review/worktree``
    with its own ``owner.json`` record and fresh ``attempt_id``. Removed only after
    review returned cleanly and a holder scan proves no holder; otherwise retained
    and reported via ``retained``. Never runs ``git worktree prune`` and never
    touches any other worktree.
    """

    def __init__(
        self,
        repository_root: Path,
        home: Path,
        run_id: str,
        head_sha: str,
        *,
        runner: Callable[..., Any] | None = None,
        repository_key: str | None = None,
        holder_scan: Callable[[Path], bool] | None = None,
    ) -> None:
        self.repository_root = repository_root.expanduser().resolve()
        self.home = home.expanduser().resolve()
        self.run_id = run_id
        self.head_sha = head_sha.strip().lower()
        self.attempt_id = uuid.uuid4().hex
        self._runner = runner
        self._holder_scan = holder_scan
        self.repository_key = (
            repository_key or hashlib.sha256(str(self.repository_root).encode()).hexdigest()[:12]
        )
        for component in (run_id, self.repository_key):
            if (
                not isinstance(component, str)
                or not component
                or component in {".", ".."}
                or "/" in component
                or "\\" in component
            ):
                raise ValueError("unsafe worktree path component")
        self.delivery_root = self.home / "repos" / self.repository_key / "deliver"
        self.run_dir = self.delivery_root / run_id
        if not self.run_dir.resolve().is_relative_to(self.delivery_root.resolve()):
            raise ValueError("review run directory escapes delivery root")
        self.attempt_dir = self.run_dir / self.attempt_id
        self.path = self.attempt_dir / "review" / "worktree"
        self.owner_path = self.attempt_dir / "owner.json"
        self.retained: list[RetainedWorktree] = []
        self._started_at = ""

    def _call(self, argv: list[str], cwd: Path) -> tuple[int, str]:
        if self._runner is not None:
            res = self._runner(argv, cwd)
            rc = getattr(res, "returncode", 1)
            out = getattr(res, "stdout", "") or ""
            return (rc if isinstance(rc, int) else 1, str(out))
        try:
            res = subprocess.run(
                argv, cwd=str(cwd), check=False, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.SubprocessError):
            return 1, ""
        return res.returncode, res.stdout or ""

    def _owner_record(self, state: str) -> dict[str, object]:
        now = _utc_now()
        record: dict[str, object] = {
            "kind": "review",
            "repository_key": self.repository_key,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "worktree_path": str(self.path),
            "head_sha": self.head_sha,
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
        finally:
            with contextlib.suppress(OSError):
                temporary.unlink()

    def _record_self_retained(self) -> None:
        if not any(r.attempt_id == self.attempt_id for r in self.retained):
            self.retained.append(
                RetainedWorktree(
                    run_id=self.run_id,
                    attempt_id=self.attempt_id,
                    worktree_path=self.path,
                    removal_command=f"git worktree remove --force {self.path}",
                )
            )

    def _has_holder(self) -> bool:
        return _has_process_holder(self.path, self._holder_scan)

    def _cleanup_partial(self) -> None:
        if not self.path.exists() and not self.owner_path.exists():
            return
        removed = False
        if self.path.exists():
            rc, _ = self._call(
                ["git", "worktree", "remove", "--force", str(self.path)], self.repository_root
            )
            removed = rc == 0
        else:
            removed = True
        if removed:
            with contextlib.suppress(OSError):
                self.owner_path.unlink()
            with contextlib.suppress(OSError):
                self.attempt_dir.rmdir()
        else:
            with contextlib.suppress(OSError):
                self._write_owner("retained")
            self._record_self_retained()

    def __enter__(self) -> Path:
        sha = self.head_sha
        if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
            raise ReviewCheckoutError()
        resolved_path = self.path.resolve(strict=False)
        cwd_now = Path.cwd().resolve()
        for protected in (self.repository_root, cwd_now):
            if resolved_path == protected or protected in resolved_path.parents:
                raise ReviewCheckoutError()
        self.delivery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.attempt_dir.mkdir(mode=0o700)
        (self.attempt_dir / "review").mkdir(mode=0o700)
        self._started_at = _utc_now()
        self._write_owner("review_running")
        try:
            add_argv = ["git", "worktree", "add", "--detach", str(self.path), sha]
            rc, _ = self._call(add_argv, self.repository_root)
            if rc != 0:
                # A repair descendant may not be local yet: fetch exact commit once, then retry.
                self._call(["git", "fetch", "origin", sha], self.repository_root)
                rc, _ = self._call(add_argv, self.repository_root)
            if rc != 0:
                raise ReviewCheckoutError()
            rc_rev, out_rev = self._call(["git", "rev-parse", "HEAD"], self.path)
            if rc_rev != 0 or out_rev.strip().lower() != sha:
                raise ReviewCheckoutError()
            self.path.mkdir(parents=True, exist_ok=True)
            return self.path
        except ReviewCheckoutError:
            self._cleanup_partial()
            raise
        except OSError as exc:
            self._cleanup_partial()
            raise ReviewCheckoutError() from exc

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        try:
            if exc_type is not None:
                # Review did not finish cleanly: process quiescence is not proven.
                self._write_owner("retained")
                self._record_self_retained()
            else:
                held = True
                with contextlib.suppress(OSError):
                    held = self._has_holder()
                if held:
                    self._write_owner("retained")
                    self._record_self_retained()
                else:
                    rc, _ = self._call(
                        ["git", "worktree", "remove", "--force", str(self.path)],
                        self.repository_root,
                    )
                    if rc == 0:
                        self._write_owner("closed")
                    else:
                        self._write_owner("retained")
                        self._record_self_retained()
        except OSError:
            self._record_self_retained()
        return False


__all__ = [
    "DeliveryBusyError",
    "DeliveryWorktree",
    "RetainedWorktree",
    "ReviewCheckoutError",
    "ReviewWorktree",
]
