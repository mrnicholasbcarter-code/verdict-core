"""Append-only, digest-verified storage for checked GitHub issue intake (D9)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from verdict.paths import verdict_home

_SCHEMA = 1
_LOCK_TIMEOUT_SECONDS = 5.0
_SEQ = re.compile(r"^[0-9]{6}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def decision_digest(value: Any) -> str:
    """Hash the canonical JSON representation of a value."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


class IntakeVerificationError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail[:240]


@dataclass(frozen=True)
class Claim:
    seq: int
    repository: str
    issue_number: int
    path: Path
    started_at: str


@dataclass(frozen=True)
class VerifiedIntake:
    seq: int
    repository: str
    issue_number: int
    status: str
    decision_digest: str
    decision: dict[str, Any]


class IntakeStore:
    """One authoritative per-repository, per-issue append-only log."""

    @staticmethod
    def _repository_directory(repository: str) -> str:
        # Repository names cannot contain ``%``; escaping underscores before
        # using ``__`` for the owner/name separator makes this encoding unique.
        return repository.lower().replace("_", "%5F").replace("/", "__")

    def __init__(self, repository_home: Path | str, repository: str, issue_number: int) -> None:
        if (
            not isinstance(repository, str)
            or re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repository) is None
            or isinstance(issue_number, bool)
            or not isinstance(issue_number, int)
            or not 1 <= issue_number <= 2**31 - 1
        ):
            raise IntakeVerificationError("intake_identity_mismatch")
        self.repository_home = Path(repository_home)
        self.repository = repository
        self.issue_number = issue_number
        self.log_dir = (
            self.repository_home
            / "intake"
            / self._repository_directory(repository)
            / f"issue-{issue_number}"
        )
        self.lock_path = self.log_dir / ".lock"

    @classmethod
    def for_issue(cls, repository: str, issue_number: int) -> IntakeStore:
        from verdict.repository_identity import resolve_repository, same_repository

        identity = resolve_repository(Path.cwd().resolve())
        if not same_repository(identity.repository, repository):
            raise IntakeVerificationError("intake_identity_mismatch")
        return cls(verdict_home(), identity.repository, issue_number)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        try:
            self._ensure_private_directory(self.repository_home / "intake")
            self._ensure_private_directory(
                self.repository_home / "intake" / self._repository_directory(self.repository)
            )
            self._ensure_private_directory(self.log_dir)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.lock_path, flags, 0o600)
        except IntakeVerificationError as exc:
            if exc.code == "intake_malformed":
                raise IntakeVerificationError("lock_unavailable", exc.detail) from None
            raise
        except OSError as exc:
            raise IntakeVerificationError("lock_unavailable", type(exc).__name__) from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise IntakeVerificationError("lock_unavailable", "unsafe lock file")
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise IntakeVerificationError(
                            "lock_unavailable", "issue intake lock timed out"
                        ) from None
                    time.sleep(0.025)
        except IntakeVerificationError:
            os.close(fd)
            raise
        except OSError as exc:
            os.close(fd)
            raise IntakeVerificationError("lock_unavailable", type(exc).__name__) from None
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def entries(self) -> list[VerifiedIntake]:
        if not self.log_dir.exists():
            return []
        self._check_directory(self.log_dir)
        children = tuple(self.log_dir.iterdir())
        names = sorted(p.name for p in children if _SEQ.fullmatch(p.name))
        if any(p.name not in {".lock"} and not _SEQ.fullmatch(p.name) for p in children):
            raise IntakeVerificationError("intake_malformed", "unexpected entry directory name")
        if names != [f"{i:06d}" for i in range(1, len(names) + 1)]:
            raise IntakeVerificationError(
                "intake_malformed", "entry sequence has a gap or malformed entry"
            )
        result = []
        for name in names:
            entry_path = self.log_dir / name
            self._check_directory(entry_path)
            entry = self._read_entry(entry_path)
            result.append(entry)
        return result

    def claim(self, *, started_at: str | None = None) -> Claim:
        with self.lock():
            entries = self.entries()
            seq = len(entries) + 1
            path = self.log_dir / f"{seq:06d}"
            try:
                path.mkdir(mode=0o700)
                start = {
                    "schema_version": _SCHEMA,
                    "seq": seq,
                    "repository": self.repository,
                    "issue_number": self.issue_number,
                    "started_at": started_at or _now(),
                }
                self._atomic_json(path / "started.json", start)
                self._read_json(path / "started.json")
            except Exception as exc:
                raise IntakeVerificationError("record_write_failed", type(exc).__name__) from None
            return Claim(
                seq, self.repository, self.issue_number, path, cast(str, start["started_at"])
            )

    def write_decision(self, claim: Claim, decision: dict[str, Any]) -> str:
        self._validate_claim(claim)
        if (claim.path / "decision.json").exists() or (claim.path / "complete.json").exists():
            raise IntakeVerificationError("superseded_by_newer_run", "entry is already recorded")
        body = dict(decision)
        body.setdefault("schema_version", _SCHEMA)
        body.setdefault("repository", self.repository)
        body.setdefault("issue_number", self.issue_number)
        body.setdefault("seq", claim.seq)
        body.setdefault("started_at", claim.started_at)
        body.setdefault("finished_at", _now())
        try:
            self._validate_decision(body, claim)
            encoded = canonical_bytes(body)
            decision_bytes = encoded + b"\n"
            digest = hashlib.sha256(decision_bytes).hexdigest()
            self._atomic_bytes(claim.path / "decision.json", decision_bytes)
            self._atomic_bytes(claim.path / "decision.sha256", (digest + "\n").encode("ascii"))
            if self._read_json(claim.path / "decision.json") != body:
                raise OSError("decision readback mismatch")
            if self._read_text(claim.path / "decision.sha256").strip() != digest:
                raise OSError("digest readback mismatch")
        except Exception as exc:
            raise IntakeVerificationError(
                "record_write_failed", f"{type(exc).__name__}: {exc}"
            ) from None
        return digest

    def complete(self, claim: Claim, decision: dict[str, Any]) -> Path:
        self._validate_claim(claim)
        with self.lock():
            entries = self.entries()
            existing = next((entry for entry in entries if entry.seq == claim.seq), None)
            if (
                existing is not None
                and existing.status != "in_progress"
                and (claim.path / "complete.json").exists()
            ):
                raise IntakeVerificationError("superseded_by_newer_run", "claim already completed")
            if any(x.seq > claim.seq for x in entries):
                raise IntakeVerificationError("superseded_by_newer_run")
            decision_path = claim.path / "decision.json"
            digest_path = claim.path / "decision.sha256"
            body = self._read_json(decision_path)
            digest = self._read_text(digest_path).strip()
            if (
                body != decision
                or digest != hashlib.sha256(self._read_bytes(decision_path)).hexdigest()
            ):
                raise IntakeVerificationError(
                    "record_write_failed", "decision or digest missing/mismatch"
                )
            marker = {
                "schema_version": _SCHEMA,
                "repository": self.repository,
                "issue_number": self.issue_number,
                "seq": claim.seq,
                "decision_sha256": digest,
                "completed_at": _now(),
            }
            temp = claim.path / "complete.json.tmp"
            final = claim.path / "complete.json"
            renamed = False
            try:
                self._atomic_json(temp, marker)
                if self._read_json(temp) != marker:
                    raise OSError("completion marker readback mismatch")
                os.replace(temp, final)
                renamed = True
                self._fsync_dir(claim.path)
            except Exception as exc:
                if not renamed:
                    with contextlib.suppress(OSError):
                        temp.unlink(missing_ok=True)
                    raise IntakeVerificationError(
                        "record_write_failed", type(exc).__name__
                    ) from None
                import warnings

                warnings.warn(
                    "completion marker committed; post-rename durability check failed",
                    RuntimeWarning,
                    stacklevel=2,
                )
            return claim.path

    def verify_intake(
        self, *, expected_seq: int | None = None, expected_digest: str | None = None
    ) -> VerifiedIntake:
        entries = self.entries()
        if not entries:
            raise IntakeVerificationError("no_intake")
        newest = entries[-1]
        if expected_seq is not None and newest.seq != expected_seq:
            raise IntakeVerificationError("intake_superseded")
        if expected_digest is not None and newest.decision_digest != expected_digest:
            raise IntakeVerificationError("intake_digest_mismatch")
        if newest.status == "in_progress":
            raise IntakeVerificationError("intake_in_progress")
        if newest.status == "incomplete":
            raise IntakeVerificationError("intake_incomplete")
        if newest.status != "accepted":
            raise IntakeVerificationError("intake_not_accepted")
        return newest

    def _read_entry(self, path: Path) -> VerifiedIntake:
        self._check_directory(path)
        try:
            started = self._read_json(path / "started.json")
        except FileNotFoundError:
            raise IntakeVerificationError("intake_malformed", "started.json missing") from None
        if not isinstance(started, dict):
            raise IntakeVerificationError("intake_malformed", "started.json is not an object")
        try:
            seq = int(path.name)
        except ValueError:
            raise IntakeVerificationError(
                "intake_malformed", "invalid sequence directory"
            ) from None
        self._check_identity(started, seq)
        decision_path = path / "decision.json"
        try:
            decision = self._read_json(decision_path)
        except FileNotFoundError:
            if (path / "decision.sha256").exists() or (path / "complete.json").exists():
                raise IntakeVerificationError(
                    "intake_incomplete", "decision file missing"
                ) from None
            return VerifiedIntake(
                seq, self.repository, self.issue_number, "in_progress", "", started
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise IntakeVerificationError("intake_malformed", type(exc).__name__) from None
        if not isinstance(decision, dict):
            raise IntakeVerificationError("intake_malformed", "decision is not an object")
        self._validate_decision(
            decision,
            Claim(seq, self.repository, self.issue_number, path, started.get("started_at", "")),
        )
        try:
            stored_digest = self._read_text(path / "decision.sha256").strip()
        except FileNotFoundError:
            raise IntakeVerificationError("intake_incomplete", "decision digest missing") from None
        except (OSError, UnicodeError) as exc:
            raise IntakeVerificationError("intake_malformed", type(exc).__name__) from None
        try:
            actual_digest = hashlib.sha256(self._read_bytes(path / "decision.json")).hexdigest()
        except FileNotFoundError:
            raise IntakeVerificationError("intake_incomplete", "decision file missing") from None
        if not _SHA.fullmatch(stored_digest) or stored_digest != actual_digest:
            raise IntakeVerificationError("intake_digest_mismatch")
        marker_path = path / "complete.json"
        try:
            marker = self._read_json(marker_path)
        except FileNotFoundError:
            return VerifiedIntake(
                seq, self.repository, self.issue_number, "incomplete", actual_digest, decision
            )
        except (OSError, UnicodeError, json.JSONDecodeError, IntakeVerificationError) as exc:
            raise IntakeVerificationError("intake_incomplete", type(exc).__name__) from None
        if not isinstance(marker, dict):
            raise IntakeVerificationError("intake_incomplete", "invalid completion marker")
        if not isinstance(marker, dict) or marker.get("schema_version") != _SCHEMA:
            raise IntakeVerificationError("intake_malformed", "completion marker schema mismatch")
        self._check_identity(marker, seq)
        if marker.get("decision_sha256") != actual_digest:
            raise IntakeVerificationError("intake_digest_mismatch")
        status = decision.get("status")
        if status == "accepted" and self._content_digest(decision.get("sections")) != decision.get(
            "content_digest"
        ):
            raise IntakeVerificationError("intake_digest_mismatch")
        if status not in {"accepted", "refused", "failed"}:
            raise IntakeVerificationError("intake_malformed", "invalid decision status")
        return VerifiedIntake(
            seq, self.repository, self.issue_number, status, actual_digest, decision
        )

    def _validate_claim(self, claim: Claim) -> None:
        if (
            not isinstance(claim, Claim)
            or claim.repository.lower() != self.repository.lower()
            or claim.issue_number != self.issue_number
        ):
            raise IntakeVerificationError("intake_identity_mismatch")
        if (
            claim.path.parent != self.log_dir
            or isinstance(claim.seq, bool)
            or not isinstance(claim.seq, int)
            or claim.seq < 1
            or claim.path.name != f"{claim.seq:06d}"
            or not _SEQ.fullmatch(claim.path.name)
        ):
            raise IntakeVerificationError("intake_identity_mismatch")

    def _check_identity(self, body: dict[str, Any], seq: int) -> None:
        if (
            body.get("schema_version") != _SCHEMA
            or body.get("seq") != seq
            or body.get("issue_number") != self.issue_number
            or not isinstance(body.get("repository"), str)
            or body["repository"].lower() != self.repository.lower()
        ):
            raise IntakeVerificationError("intake_identity_mismatch")

    @staticmethod
    def _validate_decision(body: dict[str, Any], claim: Claim) -> None:
        if not isinstance(body, dict):
            raise IntakeVerificationError("intake_malformed", "decision is not an object")
        if (
            body.get("schema_version") != _SCHEMA
            or body.get("seq") != claim.seq
            or body.get("issue_number") != claim.issue_number
            or not isinstance(body.get("repository"), str)
            or body["repository"].lower() != claim.repository.lower()
        ):
            raise IntakeVerificationError("intake_identity_mismatch")
        if not isinstance(body.get("started_at"), str) or not body.get("started_at"):
            raise IntakeVerificationError("intake_malformed", "decision start time missing")
        if not isinstance(body.get("finished_at"), str) or not body.get("finished_at"):
            raise IntakeVerificationError("intake_malformed", "decision finish time missing")
        if body.get("started_at") != claim.started_at:
            raise IntakeVerificationError("intake_identity_mismatch")
        if not _canonical_timestamp(body["started_at"]) or not _canonical_timestamp(
            body["finished_at"]
        ):
            raise IntakeVerificationError("intake_malformed", "decision timestamps are not UTC")
        if body.get("status") not in {"accepted", "refused", "failed"}:
            raise IntakeVerificationError("intake_malformed", "invalid decision status")
        reasons = body.get("reasons")
        if not isinstance(reasons, list) or any(not isinstance(x, str) for x in reasons):
            raise IntakeVerificationError("intake_malformed", "invalid reasons")
        if body.get("reason") != (reasons[0] if reasons else None):
            raise IntakeVerificationError("intake_malformed", "reason does not match reasons")
        if body.get("status") == "accepted" and reasons:
            raise IntakeVerificationError("intake_malformed", "accepted decision has reasons")
        if body.get("status") == "accepted":
            if body.get("reason") is not None:
                raise IntakeVerificationError("intake_malformed", "accepted decision has reason")
            if not isinstance(body.get("sections"), dict):
                raise IntakeVerificationError(
                    "intake_malformed", "accepted decision lacks sections"
                )
            content_digest = IntakeStore._content_digest(body["sections"])
            if content_digest is None:
                raise IntakeVerificationError("intake_malformed", "sections are not canonical JSON")
            if content_digest != body.get("content_digest"):
                raise IntakeVerificationError("intake_digest_mismatch")
        elif any(key in body for key in ("title", "sections", "content_digest", "dependencies")):
            raise IntakeVerificationError(
                "intake_malformed", "non-accepted decision has issue text"
            )

    @staticmethod
    def _content_digest(sections: Any) -> str | None:
        try:
            return decision_digest(sections)
        except (TypeError, ValueError, UnicodeEncodeError):
            return None

    @classmethod
    def _ensure_private_directory(cls, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.mkdir(parents=False, exist_ok=True, mode=0o700)
        cls._check_directory(path)
        if path.stat().st_mode & 0o077:
            path.chmod(0o700)
            cls._check_directory(path)

    @staticmethod
    def _check_directory(path: Path) -> None:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
        ):
            raise IntakeVerificationError("intake_malformed", "unsafe log directory")

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            if exc.errno == getattr(os, "ELOOP", 40):
                raise IntakeVerificationError("intake_malformed", "unsafe record file") from None
            raise
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise IntakeVerificationError("intake_malformed", "unsafe record file")
            try:
                return json.load(handle)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise IntakeVerificationError("intake_malformed", type(exc).__name__) from None

    @staticmethod
    def _read_bytes(path: Path) -> bytes:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            if exc.errno == getattr(os, "ELOOP", 40):
                raise IntakeVerificationError("intake_malformed", "unsafe record file") from None
            raise
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise IntakeVerificationError("intake_malformed", "unsafe record file")
            return handle.read()

    @classmethod
    def _read_text(cls, path: Path) -> str:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
        ):
            raise IntakeVerificationError("intake_malformed", "unsafe digest file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="ascii") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise IntakeVerificationError("intake_malformed", "unsafe digest file")
            return handle.read()

    @staticmethod
    def _atomic_json(path: Path, value: Any) -> None:
        IntakeStore._atomic_bytes(path, canonical_bytes(value) + b"\n")

    @staticmethod
    def _atomic_bytes(path: Path, data: bytes) -> None:
        fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp = Path(raw)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            IntakeStore._fsync_dir(path.parent)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            temp.unlink(missing_ok=True)
            raise

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _canonical_timestamp(value: str) -> bool:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value) is None:
        return False
    try:
        from datetime import datetime

        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
