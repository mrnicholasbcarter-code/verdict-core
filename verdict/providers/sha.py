"""Observe and tag the repository revision used by context providers."""

from __future__ import annotations

import subprocess
from pathlib import Path

from verdict.providers.protocol import UNKNOWN_SHA

_SHA_LENGTHS = {40, 64}


def is_source_sha(value: str) -> bool:
    return len(value) in _SHA_LENGTHS and all(ch in "0123456789abcdefABCDEF" for ch in value)


def resolve_source_sha(repo: Path, *, runner: object = subprocess.run) -> str:
    """Return the worktree HEAD SHA, or ``unknown`` when git cannot be read."""
    try:
        result = runner(  # type: ignore[operator]
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN_SHA
    stdout = getattr(result, "stdout", "")
    if not isinstance(stdout, str):
        return UNKNOWN_SHA
    revision = stdout.strip()
    return revision if is_source_sha(revision) else UNKNOWN_SHA


def tag_source_sha(text: str, source_sha: str) -> str:
    """Prefix content with a stable source_sha tag when it is not already present."""
    marker = f"source_sha={source_sha}"
    if marker in text:
        return text
    return f"{marker}\n{text}"
