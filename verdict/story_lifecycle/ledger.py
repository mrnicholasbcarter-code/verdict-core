"""Append-only, fenced lifecycle ledger using the closeout ledger's chain rule."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.closeout.ledger import GENESIS, _canonical, _digest
from verdict.story_lifecycle.repository import write_state_file

_SCHEMA_VERSION = "1.0"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RESERVED = {"schema_version", "seq", "prev", "fence", "kind", "sha256", "output", "output_sha256"}


class LedgerCorruptError(ValueError):
    """The first broken record in a stage ledger."""

    def __init__(self, seq: int, detail: str) -> None:
        self.seq = seq
        self.detail = detail
        super().__init__(f"stage ledger corrupt at seq {seq}: {detail}")


class SchemaVersionUnsupportedError(ValueError):
    """A ledger was written by an unsupported major schema version."""


class LedgerEntryError(ValueError):
    """An entry cannot be represented as a valid ledger record."""


class StoryFencedOutError(RuntimeError):
    """The ledger no longer contains the lease's current fence."""

    code = "fenced_out"

    def __init__(self) -> None:
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class StageEntry:
    seq: int
    prev: str
    fence: int
    kind: str
    fields: dict[str, Any]
    sha256: str


class StageLedger:
    """A small durable hash chain rooted at one story directory."""

    def __init__(self, home: Path, story_id: str, *, reject_symlinks: bool = False) -> None:
        if not isinstance(story_id, str) or not _NAME.fullmatch(story_id):
            raise ValueError("invalid story id")
        self.directory = Path(home) / "stories" / story_id
        self.path = self.directory / "ledger.jsonl"
        self.reject_symlinks = reject_symlinks

    def _check_regular(self, path: Path) -> None:
        if not self.reject_symlinks:
            return
        current = self.directory.parent.parent
        try:
            parts = path.relative_to(current).parts
        except ValueError as exc:
            raise OSError("unsafe state path") from exc
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise OSError("unsafe state path")
        if not path.is_file():
            raise OSError("state file is not regular")

    def fold(self) -> list[StageEntry]:
        """Verify and return entries in append order."""
        try:
            if self.reject_symlinks and (self.path.exists() or self.path.is_symlink()):
                self._check_regular(self.path)
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise LedgerCorruptError(1, f"ledger unreadable: {exc}") from exc
        if not raw:
            return []
        chunks = raw.split(b"\n")
        if chunks.pop() != b"":
            raise LedgerCorruptError(len(chunks) + 1, "last line is not newline-terminated")
        entries: list[StageEntry] = []
        previous = GENESIS
        for seq, chunk in enumerate(chunks, start=1):
            entry = self._verify_line(seq, chunk, previous)
            entries.append(entry)
            previous = entry.sha256
        return entries

    def append(
        self,
        kind: str,
        fields: dict[str, Any],
        *,
        fence: int,
        output: bytes | None = None,
        expected_prev: str | None = None,
    ) -> StageEntry:
        """Write cited output first, then append the fenced entry as commit point."""
        if not isinstance(kind, str) or not _NAME.fullmatch(kind):
            raise LedgerEntryError("invalid entry kind")
        if not isinstance(fence, int) or isinstance(fence, bool) or fence < 0:
            raise LedgerEntryError("invalid fence")
        if not isinstance(fields, dict) or _RESERVED.intersection(fields):
            raise LedgerEntryError("invalid or reserved entry fields")
        try:
            _canonical(fields)
        except (TypeError, ValueError) as exc:
            raise LedgerEntryError("entry fields must be finite JSON data") from exc
        # Serialize the read/sequence/write transaction across processes. A stale writer
        # may have passed its lease check before a takeover; it must not append afterward.
        self._private_mkdirs(self.directory)
        lock_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            entries = self.fold()
            previous = entries[-1].sha256 if entries else GENESIS
            if (expected_prev is not None and previous != expected_prev) or any(
                entry.fence > fence for entry in entries
            ):
                raise StoryFencedOutError()
            seq = len(entries) + 1
            body: dict[str, Any] = {
                "schema_version": _SCHEMA_VERSION,
                "seq": seq,
                "prev": previous,
                "fence": fence,
                "kind": kind,
                **fields,
            }
            if output is not None:
                rel = f"outputs/{seq}-{kind}.txt"
                self._write_output(rel, output)
                body["output"] = rel
                body["output_sha256"] = hashlib.sha256(output).hexdigest()
            digest = _digest(body)
            self._append_entry_bytes(
                (_canonical({**body, "sha256": digest}) + "\n").encode("utf-8")
            )
            return StageEntry(seq, body["prev"], fence, kind, dict(fields), digest)
        finally:
            os.close(lock_fd)

    def _verify_line(self, seq: int, chunk: bytes, previous: str) -> StageEntry:
        try:
            body = json.loads(
                chunk, object_pairs_hook=_unique_object, parse_constant=_reject_constant
            )
            if not isinstance(body, dict):
                raise ValueError("not an object")
            version = body.get("schema_version")
            if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+", version):
                raise ValueError("invalid schema_version")
            major = int(version.partition(".")[0])
            if major > 1:
                raise SchemaVersionUnsupportedError(
                    f"unsupported stage ledger major version {major}"
                )
            if major != 1:
                raise ValueError(f"unsupported stage ledger major version {major}")
            if body.get("seq") != seq or body.get("prev") != previous:
                raise ValueError("sequence or previous digest mismatch")
            if not isinstance(body.get("fence"), int) or body["fence"] < 0:
                raise ValueError("invalid fence")
            digest = body.get("sha256")
            unsigned = {key: value for key, value in body.items() if key != "sha256"}
            if not isinstance(digest, str) or digest != _digest(unsigned):
                raise ValueError("digest mismatch")
            output = body.get("output")
            output_digest = body.get("output_sha256")
            if output is not None:
                if (
                    not isinstance(output, str)
                    or Path(output).is_absolute()
                    or ".." in Path(output).parts
                ):
                    raise ValueError("unsafe output path")
                output_path = self.directory / output
                self._check_regular(output_path)
                actual = hashlib.sha256(output_path.read_bytes()).hexdigest()
                if actual != output_digest:
                    raise ValueError("output digest mismatch")
            elif output_digest is not None:
                raise ValueError("output digest without output")
            return StageEntry(
                seq=seq,
                prev=previous,
                fence=body["fence"],
                kind=body["kind"],
                fields={key: value for key, value in body.items() if key not in _RESERVED},
                sha256=digest,
            )
        except SchemaVersionUnsupportedError:
            raise
        except (OSError, TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise LedgerCorruptError(seq, str(exc)) from exc

    def _write_output(self, rel: str, data: bytes) -> Path:
        home = self.directory.parent.parent
        return write_state_file(home, self.directory.relative_to(home) / rel, data)

    def _append_entry_bytes(self, data: bytes) -> None:
        self._private_mkdirs(self.directory)
        fd = os.open(
            self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(self.directory)

    def _private_mkdirs(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        current = path
        while current != self.directory.parent.parent:
            if current.is_symlink() or not current.is_dir():
                raise ValueError("unsafe ledger directory")
            current.chmod(0o700)
            current = current.parent


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(f"invalid JSON constant {name}")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
