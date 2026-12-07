"""Installed main and the merge commit, checked before closeout runs anything (D2, D3).

Both checks go through an injected ``run`` callable (the one spawn function of task 6.1 in
production, a fake in tests), so nothing here starts a process itself. Every git call is made
with ``--no-optional-locks``: installed main is a worktree of the development repository, and a
plain ``git status`` would refresh its index.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

UNIT_NAME = "verdict-acceptance.service"

#: A full lowercase object name. ``fullmatch`` so a trailing newline cannot slip through.
_SHA = re.compile(r"[0-9a-f]{40}")
_MAX_PR = 2**31 - 1
_GH_TIMEOUT = 30
_GIT_TIMEOUT = 30
_GIT = ("git", "--no-optional-locks")


@dataclass(frozen=True)
class Completed:
    """What one spawned process did: its exit status, its stdout and whether it timed out."""

    exit_code: int
    stdout: str = ""
    timed_out: bool = False


class Run(Protocol):
    """The spawn contract: a kind, an argument list (never a string), a directory, a timeout."""

    def __call__(
        self, kind: str, argv: list[str] | tuple[str, ...], *, cwd: Path, timeout: float
    ) -> Completed: ...


class IdentityRefusalError(Exception):
    """Installed main cannot be established. Closeout exits 2, spawns nothing more, writes nothing."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class InstalledMain:
    root: Path
    sha: str


@dataclass(frozen=True)
class MergeIdentity:
    """The only answer of ``lookup_merge`` that may be cached: pull request and merge commit."""

    pr: int
    oid: str


@dataclass(frozen=True)
class Skip:
    """A named skip: the story is not run this invocation. Never cached, never a failed cycle."""

    reason: str
    field: str | None = None

    @property
    def cacheable(self) -> bool:
        return False


def is_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


# --- D2: installed main ---------------------------------------------------------------------


def package_root() -> Path:
    """The checkout the running package was imported from."""
    return Path(__file__).resolve().parent.parent.parent


def default_unit_dir() -> Path:
    """Where ``acceptance_service`` writes its units (``XDG_CONFIG_HOME`` or ``~/.config``)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def unescape_path(value: str) -> str:
    """Inverse of ``metadata_service._escape_path`` (``%``→``%%``, ``\\``→``\\\\``, space→``\\x20``)."""
    out: list[str] = []
    i = 0
    while i < len(value):
        if value.startswith("%%", i):
            out.append("%")
            i += 2
        elif value.startswith("\\\\", i):
            out.append("\\")
            i += 2
        elif value.startswith("\\x20", i):
            out.append(" ")
            i += 4
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def read_unit_working_directory(unit_dir: Path) -> Path:
    """The acceptance unit's ``WorkingDirectory=``, or ``installed_main_unknown``.

    Unknown is never installed main: a missing, unreadable or empty answer refuses.
    """
    unit = unit_dir / UNIT_NAME
    try:
        text = unit.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IdentityRefusalError("installed_main_unknown", f"cannot read {UNIT_NAME}") from exc
    section = ""
    value: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif section == "[Service]" and line.startswith("WorkingDirectory="):
            value = line.removeprefix("WorkingDirectory=")  # systemd: the last one wins
    path = unescape_path(value) if value else ""
    if not path.startswith("/"):
        raise IdentityRefusalError(
            "installed_main_unknown", f"no absolute WorkingDirectory in {UNIT_NAME}"
        )
    return Path(path)


def _git(run: Run, root: Path, *args: str) -> Completed | None:
    """One git call, ``None`` when it timed out or could not start."""
    try:
        done = run("git", (*_GIT, *args), cwd=root, timeout=_GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return None if done.timed_out else done


def check_installed_main(
    run: Run, *, root: Path | None = None, unit_dir: Path | None = None
) -> InstalledMain:
    """Establish the three facts of D2 or raise ``IdentityRefusalError`` (exit 2, nothing spawned after)."""
    here = (root or package_root()).resolve()
    unit_root = read_unit_working_directory(unit_dir or default_unit_dir())
    if here != unit_root.resolve():
        raise IdentityRefusalError(
            "not_installed_main", "running root is not the acceptance unit's"
        )

    head = _git(run, here, "rev-parse", "HEAD")
    sha = head.stdout.strip() if head is not None and head.exit_code == 0 else ""
    if not is_sha(sha):
        raise IdentityRefusalError("installed_sha_unrecorded", "HEAD is not a full 40-hex SHA")

    status = _git(run, here, "status", "--porcelain", "--untracked-files=all")
    if status is None or status.exit_code != 0:
        raise IdentityRefusalError("installed_main_dirty", "git status did not answer")
    if status.stdout.strip():
        raise IdentityRefusalError("installed_main_dirty", "tracked or untracked change")
    return InstalledMain(root=here, sha=sha)


# --- D3: the merge commit -------------------------------------------------------------------

_KNOWN_STATES = frozenset({"MERGED", "OPEN", "CLOSED"})


def _malformed(field: str) -> Skip:
    return Skip(reason="lookup_malformed", field=field)


def lookup_merge(pr: object, run: Run, *, cwd: Path) -> MergeIdentity | Skip:
    """Ask ``gh pr view <pr> --json state,mergeCommit``; a merge identity only for a valid MERGED answer.

    Everything else is a ``Skip``, which callers never cache.
    """
    if isinstance(pr, bool) or not isinstance(pr, int) or not 0 < pr <= _MAX_PR:
        return _malformed("pr")
    argv = ("gh", "pr", "view", str(pr), "--json", "state,mergeCommit")
    try:
        done = run("gh_pr_view", argv, cwd=cwd, timeout=_GH_TIMEOUT)
    except (TimeoutError, subprocess.TimeoutExpired):
        return Skip(reason="lookup_timeout")
    except (OSError, subprocess.SubprocessError):
        return Skip(reason="lookup_failed")
    if done.timed_out:
        return Skip(reason="lookup_timeout")
    if done.exit_code != 0:
        return Skip(reason="lookup_failed")
    try:
        data: Any = json.loads(done.stdout)
    except (ValueError, RecursionError):
        return _malformed("output")
    if not isinstance(data, dict):
        return _malformed("output")

    state = data.get("state")
    if not isinstance(state, str) or state not in _KNOWN_STATES:
        return _malformed("state")
    if state != "MERGED":
        return Skip(reason="pr_not_merged")
    commit = data.get("mergeCommit")
    if not isinstance(commit, dict):
        return _malformed("mergeCommit")
    oid = commit.get("oid")
    if not is_sha(oid):
        return _malformed("mergeCommit.oid")
    return MergeIdentity(pr=pr, oid=str(oid))


def check_merge_installed(oid: str, installed_sha: str, run: Run, *, cwd: Path) -> Skip | None:
    """``None`` when ``oid`` is a commit in installed main and an ancestor of its ``HEAD``.

    Runs from a given ``oid``, so it can run before every cycle on the cached answer.
    """
    if not is_sha(oid):
        return _malformed("mergeCommit.oid")
    if not is_sha(installed_sha):
        raise ValueError("installed_sha must be a full 40-hex SHA")

    exists = _git(run, cwd, "rev-parse", "--verify", "--quiet", f"{oid}^{{commit}}")
    if exists is None or exists.exit_code not in (0, 1):
        return Skip(reason="merge_check_failed")
    if exists.exit_code == 1:
        return Skip(reason="merge_commit_not_installed")

    ancestor = _git(run, cwd, "merge-base", "--is-ancestor", oid, installed_sha)
    if ancestor is None or ancestor.exit_code not in (0, 1):
        return Skip(reason="merge_check_failed")
    if ancestor.exit_code == 1:
        return Skip(reason="merge_commit_not_ancestor")
    return None


__all__ = [
    "Completed",
    "IdentityRefusalError",
    "InstalledMain",
    "MergeIdentity",
    "Run",
    "Skip",
    "check_installed_main",
    "check_merge_installed",
    "default_unit_dir",
    "is_sha",
    "lookup_merge",
    "package_root",
    "read_unit_working_directory",
    "unescape_path",
]
