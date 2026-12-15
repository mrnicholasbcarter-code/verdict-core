"""Worker sandbox isolation using bwrap (Bubblewrap).

Provides :func:`wrap_argv` to construct a bwrap command line that enforces
filesystem isolation for the opencode worker subprocess.

The worker cwd, OPENCODE_CONFIG_DIR, XDG_DATA_HOME and XDG_STATE_HOME are
made writable via --bind; everything else is read-only under /.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path


class SandboxUnavailableError(RuntimeError):
    """Raised when bwrap is required but not found on the system."""


def wrap_argv(
    argv: Sequence[str], *, worktree: Path, writable: Sequence[Path], env: Mapping[str, str]
) -> list[str]:
    """Return bwrap-wrapped argv for isolated worker launch.

    The returned list begins with the bwrap sandbox specification, followed
    by the original ``argv`` (the opencode ``run`` command and friends).

    Sandbox layout
    --------------
    - ``--ro-bind / /``     - root read-only
    - ``--dev /dev``        - fresh dev filesystem
    - ``--proc /proc``      - host proc
    - ``--tmpfs /tmp``      - private tmpfs tmp directory
    - ``--bind <path> <path>`` for each writable path that exists

    Paths that are made writable (in order) are the worktree ``cwd``,
    ``OPENCODE_CONFIG_DIR``, ``XDG_DATA_HOME``, and ``XDG_STATE_HOME``
    pulled from ``env``.  Duplicate bind mounts are silently skipped.

    After the sandbox spec the original ``argv`` is appended, so the final
    command executed inside the sandbox is the unmodified opencode command.

    Parameters
    ----------
    argv:
        Original command argument vector (e.g. ``["opencode", "run", ...]``).
    worktree:
        Path of the workspace root - always made writable via --bind.
    writable:
        Additional ``Path`` objects that should be bind-mounted read-write.
    env:
        Environment mapping used to locate XDG_* directories; each of
        ``OPENCODE_CONFIG_DIR``, ``XDG_DATA_HOME``, ``XDG_STATE_HOME`` is
        resolved from this mapping if present.

    Returns
    -------
    list[str]
        ``["bwrap", ...sandbox flags..., "--chdir", str(worktree), "--",
        *argv]``.

    Raises
    ------
    SandboxUnavailableError
        If ``VERDICT_WORKER_SANDBOX`` is ``"required"`` and ``shutil.which("bwrap")``
        returns ``None``.
    """
    # Determine the sandbox mode from the environment
    mode = os.environ.get("VERDICT_WORKER_SANDBOX", "off")

    # If mode is "off" (default) or "required but bwrap missing", we still
    # return a wrapped argv but the caller is responsible for checking.
    # The SandboxUnavailableError exception is only raised when mode is explicitly
    # "required" AND bwrap is absent.

    # Base bwrap arguments: read-only root, dev, proc, tmpfs
    bwrap: list[str] = [
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",  # nosec B108 - private tmpfs inside the bwrap sandbox, not a host temp file
    ]

    # Collect all paths that should be writable: worktree + XDG_* from env
    # plus any explicitly passed writable paths.
    all_writable: list[Path] = [worktree]

    # Resolve XDG_* directories from env
    for prefix in ("OPENCODE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        p_str = env.get(prefix)
        if p_str is not None:
            p = Path(p_str)
            # Only add if not already present
            if p not in all_writable:
                all_writable.append(p)

    # Add explicitly writable paths (dedup)
    for p in writable:
        if p not in all_writable:
            all_writable.append(p)

    # Append --bind for each existing path
    for p in all_writable:
        if p.exists():
            bwrap.extend(["--bind", str(p), str(p)])

    # Always unshare PID and die with parent
    bwrap.extend(["--unshare-pid", "--die-with-parent"])

    # Chdir to the worktree
    bwrap.extend(["--chdir", str(worktree), "--"])

    # Append the original argv
    bwrap.extend(argv)

    # If mode is "required" and bwrap not found, raise
    if mode == "required" and shutil.which("bwrap") is None:
        raise SandboxUnavailableError("VERDICT_WORKER_SANDBOX=required but bwrap is not installed")

    return bwrap
