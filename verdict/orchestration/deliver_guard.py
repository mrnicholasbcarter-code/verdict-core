"""Keep an interrupted delivery from overlapping the ``git push`` it left behind (#1801).

The run lock, inherited by the push, is the main protection. This module covers what the lock
cannot: a process of the push that closed the descriptor and outlived git, and a launcher
told to stop. Every unreadable or unexpected answer counts as "a push may still be live".

A host with no ``/proc`` at all (macOS) has only the run lock: these checks are skipped so
that delivery keeps working there.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import os
import signal
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any, ParamSpec, TypeVar

from verdict.paths import verdict_home
from verdict.repository_identity import resolve_repository

_P = ParamSpec("_P")
_R = TypeVar("_R")
_PROC = Path("/proc")


def _proc_absent() -> bool:
    """There is no ``/proc``. One that exists and cannot be read is not absent."""
    try:
        _PROC.stat()
    except FileNotFoundError:
        return True
    return False


def boot_id() -> str:
    if _proc_absent():
        return ""
    return (_PROC / "sys" / "kernel" / "random" / "boot_id").read_text().strip()


def sealed(record: dict[str, Any]) -> dict[str, Any]:
    """``record`` with the digest an ownership record carries."""
    unsigned = {k: v for k, v in record.items() if k != "self_digest"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
    return {**unsigned, "self_digest": hashlib.sha256(canonical).hexdigest()}


def _session_alive(session: int) -> bool:
    """A live process is in ``session``. ``stat`` is readable even where ``fd`` is not."""
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        # The command name may hold spaces and brackets: fields start after the last ")".
        fields = stat.rsplit(b")", 1)[1].split()
        if fields[0] not in (b"Z", b"X") and int(fields[3]) == session:
            return True
    return False


def _seen_inside(target: Path) -> bool:
    """A process is positively seen with its cwd or an open file inside ``target``.

    Unreadable processes are passed over: unrelated ones (``sshd``, ``(sd-pam)``) would
    otherwise refuse every retry. The session check is what identifies the push.
    """
    root = target.resolve(strict=False)
    for entry in _PROC.iterdir():
        if not entry.name.isdigit() or entry.name == str(os.getpid()):
            continue
        try:
            links = [entry / "cwd", *(entry / "fd").iterdir()]
        except OSError:
            continue
        for link in links:
            try:
                raw = os.readlink(link)
            except OSError:
                continue
            seen = Path(raw.removesuffix(" (deleted)"))
            if seen == root or root in seen.parents:
                return True
    return False


def _record_may_be_live(owner: Path) -> bool:
    if owner.is_symlink():
        return True
    record = json.loads(owner.read_bytes())
    if sealed(record) != record:
        return True
    state = record["state"]
    worktree = Path(record["worktree_path"])
    if state == "closed" or worktree.parent.name == "review":
        return False
    if state not in {"push_running", "retained"}:
        return True
    if "push_session" not in record:
        # Written by a release that did not record the push.
        if state == "push_running":
            return True
    elif (session := record["push_session"]) is not None:
        if type(session) is not int or session <= 0:
            return True
        if record["push_boot"] == boot_id() and _session_alive(session):
            return True
    return _seen_inside(worktree)


def earlier_push_may_be_live(run_dir: Path) -> bool:
    """An earlier attempt of this delivery run may still have a push, or its hook, running."""
    try:
        if _proc_absent():
            return False
        return any(_record_may_be_live(owner) for owner in run_dir.glob("*/owner.json"))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return True


def delivery_is_quiet(repo_root: Path, run_id: str) -> bool:
    """Proof that nothing from an earlier delivery of ``run_id`` can still publish."""
    try:
        key = resolve_repository(repo_root).key
        directory = verdict_home().expanduser().resolve() / "repos" / key / "deliver"
        if not directory.exists():
            return True
        with (directory / f"{run_id}.lock").open("a+b") as handle:
            # Closing releases a lock only this descriptor holds.
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return not earlier_push_may_be_live(directory / run_id)
    except (OSError, ValueError):
        return False


def stops_cleanly_on_sigterm(run: Callable[_P, _R]) -> Callable[_P, _R]:
    """While ``run`` runs, SIGTERM unwinds it as an interrupt, then ends the process.

    The unwind lets the command runner end and reap the push's process group. Only on the
    main thread and only when nothing else handles the signal. A repeated SIGTERM is
    ignored so it cannot abort the reaping.
    """

    @functools.wraps(run)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        if (
            threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL
        ):
            return run(*args, **kwargs)
        received: list[int] = []

        def stop(signum: int, _frame: FrameType | None) -> None:
            if not received:
                received.append(signum)
                raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, stop)
        try:
            return run(*args, **kwargs)
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            if received:
                os.kill(os.getpid(), signal.SIGTERM)

    return wrapper
