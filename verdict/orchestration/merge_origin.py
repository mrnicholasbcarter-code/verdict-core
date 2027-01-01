"""Bind the merge repository and its state directory to delivery's origin identity."""

import subprocess
from pathlib import Path
from typing import Any

from verdict import repository_identity
from verdict.paths import verdict_home


def _worktree_path(record: list[bytes]) -> Path:
    if len(record) < 2 or not record[0].startswith(b"worktree "):
        raise ValueError("malformed worktree record")
    path_bytes = record[0][len(b"worktree ") :]
    if not path_bytes or any(field.startswith(b"worktree ") for field in record[1:]):
        raise ValueError("malformed worktree record")
    fields: set[bytes] = set()
    for field in record[1:]:
        key = field.split(b" ", 1)[0]
        if key in fields or key not in {
            b"HEAD",
            b"branch",
            b"detached",
            b"bare",
            b"locked",
            b"prunable",
        }:
            raise ValueError("malformed worktree record")
        fields.add(key)
    try:
        path = Path(path_bytes.decode())
    except UnicodeError as exc:
        raise ValueError("malformed worktree path") from exc
    if not path.is_absolute():
        raise ValueError("malformed worktree path")
    try:
        return path.resolve()
    except RuntimeError as exc:
        raise ValueError("symlinked worktree path loop") from exc


def repository_home_path(identity: repository_identity.RepositoryIdentity) -> Path:
    """Resolve the state directory without running commands."""
    home = verdict_home()
    if not home.is_absolute() or not identity.root.is_absolute():
        raise ValueError("absolute paths required")
    try:
        return (home / "repos" / identity.key).resolve()
    except RuntimeError as exc:
        raise ValueError("repository home symlink loop") from exc


def repository_home(identity: repository_identity.RepositoryIdentity) -> Path:
    """Return the repository's external state directory without creating it."""
    directory = repository_home_path(identity)
    validate_external_path(identity, directory)
    return directory


def validate_external_path(
    identity: repository_identity.RepositoryIdentity, directory: Path
) -> None:
    """Reject paths inside any registered worktree, or an incomplete worktree listing."""
    directory = directory.resolve()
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
    try:
        fields = result.stdout.split(b"\x00")
        if len(fields) < 4 or fields[-1] != b"" or fields[-2] != b"":
            raise ValueError("incomplete worktree listing")
        paths: list[Path] = []
        record: list[bytes] = []
        for field in fields[:-1]:
            if not field:
                if not record:
                    raise ValueError("empty worktree record")
                paths.append(_worktree_path(record))
                record = []
            elif field.startswith(b"worktree "):
                if record:
                    raise ValueError("missing worktree record separator")
                record = [field]
            elif not record:
                raise ValueError("worktree field missing")
            else:
                record.append(field)
        if record:
            raise ValueError("unterminated worktree record")
        root = identity.root.resolve()
        if (
            not paths
            or not any(root.is_relative_to(path) for path in paths)
            or any(directory.is_relative_to(path) for path in paths)
        ):
            raise ValueError("home inside checkout or worktree listing unresolved")
    except (UnicodeError, OSError, RuntimeError) as exc:
        raise ValueError("worktrees_unresolved") from exc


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
    if not repository_identity.same_repository(identity.repository, bound):
        return "merge_origin: repository mismatch"
    try:
        repository_home(identity)
    except (OSError, ValueError):
        return "merge_origin: invalid repository home"
    return None
