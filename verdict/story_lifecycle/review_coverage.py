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


class ReviewCoverageAdapter:
    """Read supported OCR raw shapes and verify digest plus exact head."""

    def read(
        self, raw_ref: str, *, expected_digest: str, expected_head: str
    ) -> ReviewCoverage | None:
        path = Path(raw_ref) if raw_ref else None
        if path is None or not path.is_file():
            return None
        try:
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
        except (UnicodeError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        parsed = _parse_supported(payload)
        if parsed is None:
            return None
        selected, completed, head = parsed
        if head.lower() != expected_head.lower() or len(expected_head) != 40:
            return None
        if not selected or set(completed) != set(selected):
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
    head = (
        payload.get("head")
        or payload.get("head_sha")
        or manifest.get("head")
        or manifest.get("head_sha")
        or coverage.get("head")
    )
    if selected is None or completed is None or not isinstance(head, str):
        return None
    return selected, completed, head
