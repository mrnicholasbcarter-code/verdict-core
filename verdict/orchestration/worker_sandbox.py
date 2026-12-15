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


def _is_linked_worktree(worktree: Path) -> bool:
    marker = worktree / ".git"
    return marker.is_file() and marker.read_text(
        encoding="utf-8", errors="replace"
    ).lstrip().startswith("gitdir:")


def _common_checkout(worktree: Path) -> Path | None:
    """The main checkout a linked worktree belongs to (parent of its common .git directory)."""
    dirs = _git_dirs(worktree)
    for d in dirs:
        if d.name == ".git":
            return d.parent.resolve()
    return None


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
    ``SandboxUnavailableError`` when bwrap is missing, when a path is relative or ``/``, when a writable path resolves to ``/``, ``$HOME`` or an ancestor of it, when
    ``worktree`` is not a linked worktree, or when a writable path overlaps the checkout it was
    created from. Git metadata is read-only, so a worker inside the sandbox cannot commit.
    """
    if shutil.which("bwrap") is None:
        raise SandboxUnavailableError("sandbox required but bwrap is not installed")
    rw = [worktree, *writable]
    for p in [*rw, *readonly, home]:
        if not p.is_absolute():
            raise SandboxUnavailableError(f"sandbox path must be absolute: {p}")
    home_r = home.resolve()
    for p in rw:
        r = p.resolve()
        if r == Path("/") or r == home_r or r in home_r.parents:
            raise SandboxUnavailableError(f"writable path covers the root or home: {p}")
    if not _is_linked_worktree(worktree):
        raise SandboxUnavailableError(
            f"worktree must be a linked git worktree (.git file), not a full checkout: {worktree}"
        )
    common = _common_checkout(worktree)
    if common is not None:
        for p in rw:
            r = p.resolve()
            if r == common or r in common.parents or common in r.parents:
                raise SandboxUnavailableError(f"writable path overlaps the operator checkout: {p}")

    out = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    out += ["--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", str(home)]  # nosec B108
    # /etc/resolv.conf usually points into /run; keep the resolver socket dir readable for DNS.
    resolve = Path("/run/systemd/resolve")
    if resolve.is_dir():
        out += ["--ro-bind", str(resolve), str(resolve)]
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
