"""Repository-scoped trusted paths for the durable story lifecycle."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path

from verdict.paths import verdict_home
from verdict.repository_identity import RepositoryIdentity, resolve_repository


class RepositoryUnresolvedError(ValueError):
    """No safe GitHub repository identity could be established."""

    code = "repository_unresolved"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(self.code)


def repository_state_dir(
    root: Path,
    *,
    home: Path | None = None,
    resolver: Callable[..., RepositoryIdentity] = resolve_repository,
) -> Path:
    """Resolve identity before creating its private lifecycle state directory."""
    try:
        identity = resolver(root)
    except (OSError, ValueError) as exc:
        raise RepositoryUnresolvedError(str(exc)) from exc
    base = home if home is not None else verdict_home()
    state = checked_state_path(base, f"repos/{identity.key}/lifecycle")
    _make_private_dirs(base, state)
    return state


def checked_state_path(home: Path, relative: str | os.PathLike[str]) -> Path:
    """Return a path strictly under home; reject traversal and symlink escapes."""
    text = os.fspath(relative)
    path = Path(text)
    if not text or "\0" in text or path.is_absolute() or ".." in path.parts:
        raise ValueError("state_path_unsafe")
    base = home.resolve()
    candidate = base.joinpath(path)
    try:
        candidate.resolve(strict=False).relative_to(base)
    except (OSError, ValueError) as exc:
        raise ValueError("state_path_unsafe") from exc
    return candidate


def reserve_run(home: Path, repository_key: str, story_id: str) -> Path:
    """Reserve a new repository-scoped run without adopting an existing directory."""
    if not story_id or Path(story_id).name != story_id or story_id == "..":
        raise ValueError("state_path_unsafe")
    parent = checked_state_path(home, f"repos/{repository_key}/runs")
    _make_private_dirs(home, parent)
    run = parent / story_id
    run.mkdir(mode=0o700)
    _fsync_dir(parent)
    return run


def write_state_file(home: Path, relative: str | os.PathLike[str], data: bytes) -> Path:
    """Write and fsync a private lifecycle file beneath home."""
    path = checked_state_path(home, relative)
    _make_private_dirs(home, path.parent)
    # Recheck after creating parents so a raced or pre-existing symlink cannot redirect writes.
    path = checked_state_path(home, relative)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)
    _fsync_dir(path.parent)
    return path


def _make_private_dirs(home: Path, target: Path) -> None:
    """Create the path from home to target with private permissions."""
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = home.resolve()
    try:
        target.resolve(strict=False).relative_to(base)
    except (OSError, ValueError) as exc:
        raise ValueError("state_path_unsafe") from exc
    relative = target.relative_to(home)
    current = home
    for component in relative.parts:
        current = current / component
        with contextlib.suppress(FileExistsError):
            current.mkdir(mode=0o700)
        if current.is_symlink() or not current.is_dir():
            raise ValueError("state_path_unsafe")
        current.chmod(0o700)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
