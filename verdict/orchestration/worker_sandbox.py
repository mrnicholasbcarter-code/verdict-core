"""Filesystem sandbox for opencode workers, built on bubblewrap (bwrap).

``wrap_argv`` returns a bwrap command line: the host is read-only, ``$HOME`` and ``/run`` are
replaced by empty tmpfs mounts (so operator credentials and desktop sockets are not visible),
and only the worktree plus explicitly named directories are writable.
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path

SANDBOX_ENV = "VERDICT_WORKER_SANDBOX"


class SandboxUnavailableError(RuntimeError):
    """The sandbox was required but cannot be applied."""


def sandbox_mode(environ: Mapping[str, str]) -> str:
    """Return ``"off"`` or ``"required"``; any other value is an error, never a silent off."""
    raw = environ.get(SANDBOX_ENV, "off")
    if raw not in ("off", "required"):
        raise SandboxUnavailableError(f"{SANDBOX_ENV} must be 'off' or 'required', got {raw!r}")
    return raw


def _git_dirs(worktree: Path) -> list[Path]:
    """Directories a linked worktree's ``.git`` file points at (read-only access for git)."""
    marker = worktree / ".git"
    if not marker.is_file():
        return []
    text = marker.read_text(encoding="utf-8", errors="replace").strip()
    if not text.startswith("gitdir:"):
        return []
    gitdir = Path(text.split(":", 1)[1].strip())
    dirs = [gitdir]
    common = gitdir / "commondir"
    if common.is_file():
        dirs.append((gitdir / common.read_text(encoding="utf-8").strip()).resolve())
    return [d for d in dirs if d.is_dir()]


def wrap_argv(
    argv: Sequence[str],
    *,
    worktree: Path,
    writable: Sequence[Path] = (),
    home: Path,
    readonly: Sequence[Path] = (),
) -> list[str]:
    """Return ``argv`` wrapped in a bwrap sandbox.

    ``worktree`` and ``writable`` are the only read-write paths; ``readonly`` paths are re-exposed
    inside the empty ``home`` (for example the opencode binary directory). Raises
    ``SandboxUnavailableError`` when bwrap is missing, when a path is relative or ``/``, or when
    ``worktree`` is a full checkout (a ``.git`` directory) rather than a linked worktree.
    """
    if shutil.which("bwrap") is None:
        raise SandboxUnavailableError("sandbox required but bwrap is not installed")
    rw = [worktree, *writable]
    for p in [*rw, *readonly, home]:
        if not p.is_absolute() or p == Path("/"):
            raise SandboxUnavailableError(f"sandbox path must be absolute and not '/': {p}")
    if (worktree / ".git").is_dir():
        raise SandboxUnavailableError(f"refusing to make a full checkout writable: {worktree}")

    out = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    out += ["--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", str(home)]  # nosec B108
    for p in [*readonly, *_git_dirs(worktree)]:
        if p.exists():
            out += ["--ro-bind", str(p), str(p)]
    seen: set[Path] = set()
    for p in rw:
        if p not in seen and p.exists():
            seen.add(p)
            out += ["--bind", str(p), str(p)]
    out += ["--unshare-pid", "--die-with-parent", "--chdir", str(worktree), "--", *argv]
    return out
