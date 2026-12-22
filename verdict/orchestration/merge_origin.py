"""Bind the merge repository and its state directory to delivery's origin identity."""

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
    if directory.is_relative_to(identity.root.resolve()):
        raise ValueError("home inside checkout")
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
