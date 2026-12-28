"""Exact-head review coverage from raw OCR payloads."""

from __future__ import annotations

import hashlib
import json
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


class ReviewCoverageAdapter:
    """Read supported OCR raw shapes and verify digest plus exact head."""

    def read(
        self, raw_ref: str, *, expected_digest: str, expected_head: str
    ) -> ReviewCoverage | None:
        path = Path(raw_ref) if raw_ref else None
        if path is None or path.is_symlink() or not path.is_file():
            return None
        try:
            if path.stat().st_size > _MAX_RAW_BYTES:
                return None
            raw = path.read_bytes()
        except OSError:
            return None
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        expected = (
            expected_digest
            if expected_digest.startswith("sha256:")
            else f"sha256:{expected_digest}"
        )
        if digest != expected:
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


def _is_sha40(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 40:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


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
