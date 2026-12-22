"""Bind the merge repository and its state directory to delivery's origin identity."""

import subprocess
from pathlib import Path
from typing import Any

from verdict import repository_identity
from verdict.paths import verdict_home


def repository_home(identity: repository_identity.RepositoryIdentity) -> Path:
    """Return the repository's external state directory without creating it."""
    home = verdict_home()
    if not home.is_absolute() or not identity.root.is_absolute():
        raise ValueError("absolute paths required")
    directory = (home / "repos" / identity.key).resolve()
    try:
        result = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            cwd=identity.root,
            check=False,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("worktrees_unresolved") from exc
    if result.returncode:
        raise ValueError("worktrees_unresolved")
    paths = [
        Path(field.removeprefix(b"worktree ").decode()).resolve()
        for field in result.stdout.split(b"\x00")
        if field.startswith(b"worktree ")
    ]
    if not paths or any(directory.is_relative_to(path) for path in paths):
        raise ValueError("home inside checkout or worktree listing unresolved")
    return directory


def guard(evidence: dict[str, Any]) -> str | None:
    """Compare the explicit checkout's origin with the repository from the run binding."""
    root = evidence.get("repo_root")
    bound = evidence.get("bound_repository")
    if not isinstance(root, (str, Path)) or not isinstance(bound, str) or not bound:
        return "merge_origin: missing repository evidence"
    root = Path(root)
    if not root.is_absolute():
        return "merge_origin: unresolved origin"
    try:
        identity = repository_identity.resolve_repository(root)
    except ValueError:
        return "merge_origin: unresolved origin"
    if not bound.isascii() or identity.repository.lower() != bound.lower():
        return "merge_origin: repository mismatch"
    try:
        repository_home(identity)
    except (OSError, ValueError):
        return "merge_origin: invalid repository home"
    return None
