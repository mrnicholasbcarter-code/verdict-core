"""Exact-head review coverage from raw OCR payloads."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class ReviewCoverage:
    selected_files: tuple[str, ...]
    completed_files: tuple[str, ...]
    head: str


_MAX_RAW_BYTES = 2 * 1024 * 1024
_SHA40_RE = re.compile(r"[0-9a-fA-F]{40}")
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}")


class ReviewCoverageAdapter:
    """Read supported OCR raw shapes from one trusted root and verify digest plus exact head."""

    def __init__(self, root: Path | str | None = None) -> None:
        self._root = None if root is None else Path(root)

    def read(
        self,
        raw_ref: str,
        *,
        expected_digest: str,
        expected_head: str,
        trusted_root: Path | str | None = None,
    ) -> ReviewCoverage | None:
        root = Path(trusted_root) if trusted_root is not None else self._root
        if root is None or not isinstance(raw_ref, str) or not raw_ref or "\0" in raw_ref:
            return None
        if not _is_sha40(expected_head):
            return None
        raw = _read_confined_bounded(root, raw_ref)
        if raw is None:
            return None
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        expected = _normalized_digest(expected_digest)
        if expected is None or not hmac.compare_digest(digest, expected):
            return None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return None
        if not isinstance(payload, Mapping):
            return None
        parsed = _parse_supported(payload)
        if parsed is None:
            return None
        selected, completed, head = parsed
        if not _is_sha40(expected_head) or head.lower() != expected_head.lower():
            return None
        if (
            not selected
            or len(set(selected)) != len(selected)
            or len(set(completed)) != len(completed)
            or set(completed) != set(selected)
        ):
            return None
        return ReviewCoverage(tuple(selected), tuple(completed), head.lower())


def _as_files(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    files: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            files.append(item)
            continue
        if isinstance(item, Mapping):
            path = item.get("path") or item.get("file")
            if isinstance(path, str) and path.strip():
                files.append(path)
                continue
        return None
    return files


def _normalized_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value if value.startswith("sha256:") else f"sha256:{value}"
    return text if _SHA256_RE.fullmatch(text) else None


def _confined_parts(root: Path, raw_ref: str) -> tuple[str, ...] | None:
    ref = Path(raw_ref)
    if any(part == ".." for part in ref.parts):
        return None
    base = os.path.realpath(root)
    if not os.path.isdir(base):
        return None
    if ref.is_absolute():
        anchors = (Path(os.path.abspath(root)), Path(base))
        relative: Path | None = None
        for anchor in anchors:
            try:
                relative = ref.relative_to(anchor)
                break
            except ValueError:
                continue
        if relative is None:
            return None
    else:
        relative = ref
    parts = relative.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None
    return (base, *parts)


def _read_confined_bounded(root: Path, raw_ref: str) -> bytes | None:
    resolved = _confined_parts(root, raw_ref)
    if resolved is None:
        return None
    base, *parts = resolved
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    dir_flag = getattr(os, "O_DIRECTORY", 0)
    base_flags = os.O_RDONLY | dir_flag | cloexec
    step_flags = os.O_RDONLY | dir_flag | nofollow | cloexec
    file_flags = os.O_RDONLY | nofollow | cloexec | nonblock
    try:
        dir_fd = os.open(base, base_flags)
    except OSError:
        return None
    fd = -1
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, step_flags, dir_fd=dir_fd)
            except OSError:
                return None
            os.close(dir_fd)
            dir_fd = next_fd
        try:
            st_link = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return None
        if stat.S_ISLNK(st_link.st_mode):
            return None
        try:
            fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
        except OSError:
            return None
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if (st.st_dev, st.st_ino) != (st_link.st_dev, st_link.st_ino):
            return None
        if st.st_size > _MAX_RAW_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = _MAX_RAW_BYTES + 1
        while remaining > 0:
            try:
                chunk = os.read(fd, min(remaining, 65536))
            except OSError:
                return None
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > _MAX_RAW_BYTES:
            return None
        return data
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(dir_fd)


def _is_sha40(value: Any) -> bool:
    return isinstance(value, str) and _SHA40_RE.fullmatch(value) is not None


def _parse_supported(payload: Mapping[str, Any]) -> tuple[list[str], list[str], str] | None:
    """Accept only the OCR manifest coverage shape used by the review gate."""
    manifest = payload.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    coverage = manifest.get("coverage")
    if not isinstance(coverage, Mapping):
        return None
    selected = _as_files(coverage.get("selected"))
    completed = _as_files(coverage.get("completed"))
    candidates = [
        value
        for container in (payload, manifest, coverage)
        for key in ("head", "head_sha")
        if key in container and (value := container[key]) is not None
    ]
    if not candidates or not all(_is_sha40(value) for value in candidates):
        return None
    lowered = {value.lower() for value in candidates}
    if len(lowered) != 1:
        return None
    head = next(iter(lowered))
    if selected is None or completed is None:
        return None
    return selected, completed, head
