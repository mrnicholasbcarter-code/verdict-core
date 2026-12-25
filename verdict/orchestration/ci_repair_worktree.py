"""Policy-gated repair worktree creation from an exact failing head."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from verdict.orchestration.ci_repair_repro import RepairPolicy, require_repair_admission

_HEAD_RE = re.compile(r"[0-9a-f]{40}\Z")


def create_repair_worktree(
    *,
    repo: Path,
    head_sha: str,
    worktree_root: Path,
    create: Callable[[str, Path], Path],
    policy: RepairPolicy | None = None,
) -> Path:
    """Create or reuse one detached repair checkout per full head SHA.

    The injected ``create`` port owns the actual git worktree operation, making
    this primitive deterministic in tests and unable to run git implicitly.
    """
    require_repair_admission(policy)
    head = head_sha.lower()
    if not _HEAD_RE.fullmatch(head):
        raise ValueError("head_sha_invalid")
    destination = Path(worktree_root) / head
    if destination.exists():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        created = create(head, destination)
    except FileExistsError:
        return destination
    resolved = Path(created)
    if resolved != destination:
        raise ValueError("worktree_destination_mismatch")
    return destination
