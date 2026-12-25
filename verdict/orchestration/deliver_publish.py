"""Git and GitHub CLI adapter behind ``verdict deliver``.

Every external command goes through an injectable ``CommandRunner`` that takes an
argv list and a working directory. The default runner starts each command with an
argument list, a timeout, no shell and its own process group, and ends that whole
group when the command times out or is interrupted. This module never
force-pushes, never pushes to the base or default branch, and redacts secrets
from any captured output before it reaches an error message.

``publish_branch_and_pr`` pushes the integration commit to the plan's head
branch and opens (or reuses) a draft pull request. See the ``verdict-deliver``
OpenSpec change.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver import DeliverPlan
from verdict.repository_identity import (
    OriginResolutionError,
    classify_diagnostic,
    tail_of,
    verify_push_destination,
)
from verdict.security import redact_text

DEFAULT_COMMAND_TIMEOUT_S = 120.0
DEFAULT_PUSH_TIMEOUT_S = 1800.0
PROTECTED_BRANCHES = frozenset({"main", "master"})
MAX_ERROR_DETAIL = 2000
_MISSING_EXECUTABLE_RC = 127
_TIMEOUT_RC = 124
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_PR_URL_RE = re.compile(r"https?://\S+/pull/\d+")
_PR_SNAPSHOT_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/([1-9][0-9]*)$"
)
_REF_REJECTED_RE = re.compile(r"^\s*!\s*\[", re.MULTILINE)
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_REF_CONFLICT_MARKERS = ("non-fast-forward", "fetch first", "already exists", "stale info")
_PUSH_FAILED_LINE = "failed to push some refs"
_TIMED_OUT_RE = re.compile(r"^command timed out after (\S+)s$")
_KILL_GRACE_S = 5.0


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


CommandRunner = Callable[[Sequence[str], Path | None], CommandResult]


def run_command(
    argv: Sequence[str], cwd: Path | None = None, *, timeout: float = DEFAULT_COMMAND_TIMEOUT_S
) -> CommandResult:
    """Default runner: an argv list, no shell, a timeout, and its own process group.

    On a timeout, or when the caller is interrupted, the whole group gets SIGTERM, then
    SIGKILL after a short grace period, so a hook or helper the command started cannot
    outlive it.
    """
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return CommandResult(_MISSING_EXECUTABLE_RC, "", f"{exc}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _end_process_group(proc)
        return CommandResult(_TIMEOUT_RC, "", f"command timed out after {timeout:g}s")
    except BaseException:
        # The child is in its own session, so Ctrl-C never reaches it: end it here.
        _end_process_group(proc)
        raise
    return CommandResult(proc.returncode, stdout or "", stderr or "")


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def _end_process_group(proc: subprocess.Popen[str]) -> None:
    """Stop ``proc`` and everything in its session, then reap it."""
    pgid = proc.pid
    _signal_group(pgid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.communicate(timeout=_KILL_GRACE_S)
    _signal_group(pgid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.communicate(timeout=_KILL_GRACE_S)
    proc.wait()


class PublishReason(str, Enum):
    """Stable failure codes. Values are part of the delivery record contract."""

    CREATION_UNCONFIRMED = "creation_unconfirmed"
    INVALID_REQUEST = "invalid_request"
    HEAD_IS_BASE = "head_is_base"
    GIT_MISSING = "git_missing"
    GH_MISSING = "gh_missing"
    GH_UNAUTHENTICATED = "gh_unauthenticated"
    BRANCH_EXISTS = "branch_exists"
    VGATE_REJECTED = "vgate_rejected"
    PUSH_FAILED = "push_failed"
    PR_LOOKUP_FAILED = "pr_lookup_failed"
    PR_CREATE_FAILED = "pr_create_failed"
    PR_NOT_DRAFT = "pr_not_draft"
    WORKTREE_NOT_AT_INTEGRATION_COMMIT = "worktree_not_at_integration_commit"
    ORIGIN_CHANGED = "origin_changed"
    ORIGIN_CREDENTIALS_IN_URL = "origin_credentials_in_url"
    ORIGIN_UNRESOLVED = "origin_unresolved"
    ORIGIN_AMBIGUOUS = "origin_ambiguous"


@dataclass(frozen=True)
class PublishError:
    reason: PublishReason
    message: str


@dataclass(frozen=True)
class PublishResult:
    pr_url: str
    branch: str
    created: bool

    @property
    def reused(self) -> bool:
        return not self.created


def _require_repo_slug(repo: str) -> str:
    """Validate a GitHub OWNER/REPO slug before using it in a command."""
    if not isinstance(repo, str) or not _REPOSITORY_RE.fullmatch(repo):
        raise ValueError("repository must be a safe OWNER/REPO slug")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError("repository must be a safe OWNER/REPO slug")
    return repo


def _resolve_target(
    repository: str | None, cwd: Path | None, runner: CommandRunner | None = None
) -> str | None:
    if repository is not None:
        return _require_repo_slug(repository)
    if runner is not None:
        discovered = resolve_origin_repo(runner, cwd)
        if discovered:
            return _require_repo_slug(discovered)
    return None


def _detail(result: CommandResult, *, command: str = "git", timed_out: bool = False) -> str:
    """Classify every non-empty stream whole before any tail cut or join.

    Unproven results (``checked=False``) are withheld, never passed through.
    """
    code: int | str
    if timed_out:
        code = "timeout"
    elif result.returncode is None:
        code = "unknown"
    else:
        code = result.returncode
    label = f"diagnostic withheld (command: {command}, exit: {code})"
    parts: list[str] = []
    for stream in (result.stdout, result.stderr):
        if not stream:
            continue
        verdict = classify_diagnostic(
            stream,
            command=command,
            exit_code=None if timed_out else result.returncode,
            timed_out=timed_out,
        )
        if verdict.withheld or not verdict.checked:
            parts.append(verdict.text if verdict.withheld else label)
        else:
            parts.append(tail_of(verdict, MAX_ERROR_DETAIL, label=label))
    return redact_text("\n".join(part for part in parts if part))


def _error(
    reason: PublishReason,
    message: str,
    result: CommandResult | None = None,
    *,
    command: str = "git",
    timed_out: bool = False,
) -> PublishError:
    detail = _detail(result, command=command, timed_out=timed_out) if result is not None else ""
    text = f"{message}: {detail}" if detail else message
    return PublishError(reason, redact_text(text))


def validate_request(plan: DeliverPlan) -> PublishError | None:
    """Refuse an unsafe branch plan before any command runs."""
    head = plan.head_branch.strip()
    base = plan.base_branch.strip()
    if not head or not base:
        return _error(PublishReason.INVALID_REQUEST, "head and base branch are required")
    if head == base or head.lower() in PROTECTED_BRANCHES or head.lower() == base.lower():
        return _error(
            PublishReason.HEAD_IS_BASE, f"refusing to publish to protected branch {head!r}"
        )
    if not _BRANCH_RE.match(head) or ".." in head or head.endswith(("/", ".lock")):
        return _error(PublishReason.INVALID_REQUEST, f"unsafe head branch name {head!r}")
    if not _BRANCH_RE.match(base):
        return _error(PublishReason.INVALID_REQUEST, f"unsafe base branch name {base!r}")
    if not _SHA_RE.match(plan.integration_commit.strip()):
        return _error(PublishReason.INVALID_REQUEST, "integration commit is not a git sha")
    return None


def check_tools(runner: CommandRunner, cwd: Path | None = None) -> PublishError | None:
    """Check that git and gh are installed and gh is authenticated."""
    git = runner(["git", "--version"], cwd)
    if git.returncode != 0:
        return _error(
            PublishReason.GIT_MISSING, "git is not available", git, command="git --version"
        )
    gh = runner(["gh", "--version"], cwd)
    if gh.returncode != 0:
        return _error(PublishReason.GH_MISSING, "gh is not available", gh, command="gh --version")
    auth = runner(["gh", "auth", "status"], cwd)
    if auth.returncode != 0:
        return _error(
            PublishReason.GH_UNAUTHENTICATED,
            "gh is not authenticated",
            auth,
            command="gh auth status",
        )
    return None


def _remote_branch_sha(
    runner: CommandRunner, branch: str, cwd: Path | None
) -> tuple[str | None, PublishError | None]:
    result = runner(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"], cwd)
    if result.returncode != 0:
        return None, _error(
            PublishReason.PUSH_FAILED,
            "could not read remote branch",
            result,
            command="git ls-remote",
        )
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0], None
    return None, None


def resolve_origin_repo(runner: CommandRunner, cwd: Path | None) -> str | None:
    """Return ``owner/name`` from ``origin``, or None when it cannot be determined."""
    result = runner(["git", "remote", "get-url", "origin"], cwd)
    if result.returncode != 0:
        return None
    url = result.stdout.strip()
    if not url:
        return None
    path = url
    if url.startswith("git@") and ":" in url:
        path = url.split(":", 1)[1]
    elif "://" in url:
        path = url.split("://", 1)[1].split("/", 1)[-1]
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) < 2:
        return None
    return f"{parts[-2]}/{parts[-1]}"


def _classify_push_failure(result: CommandResult, branch: str) -> PublishError:
    """Map a failed ``git push`` to ``branch_exists``, ``vgate_rejected`` or ``push_failed``."""
    timed_out = _TIMED_OUT_RE.search(result.stderr) if result.returncode == _TIMEOUT_RC else None
    if timed_out is not None:
        return _error(
            PublishReason.PUSH_FAILED,
            "git push timed out; raise the limit with --push-timeout MINUTES",
            result,
            command="git push",
            timed_out=True,
        )
    text = f"{result.stderr}\n{result.stdout}".lower()
    if any(marker in text for marker in _REF_CONFLICT_MARKERS):
        return _error(
            PublishReason.BRANCH_EXISTS,
            f"remote branch {branch!r} already exists",
            result,
            command="git push",
        )
    # A pre-push hook that exits non-zero aborts git before any ref is sent: git
    # exits 1 and prints only its summary line, with no per-ref "! [..." status.
    if (
        result.returncode == 1
        and _PUSH_FAILED_LINE in text
        and _REF_REJECTED_RE.search(text) is None
    ):
        return _error(
            PublishReason.VGATE_REJECTED,
            "pre-push gate rejected the push",
            result,
            command="git push",
        )
    return _error(PublishReason.PUSH_FAILED, "git push failed", result, command="git push")


def push_branch(
    plan: DeliverPlan,
    runner: CommandRunner,
    cwd: Path | None = None,
    *,
    push_runner: CommandRunner | None = None,
    expected_origin: str | None = None,
) -> PublishError | None:
    """Push the integration commit to the head branch as a create-only push; never overwrite.

    A remote branch at the same commit is reused. One at a different commit, or a
    push that races with another writer, is refused with ``branch_exists``. A
    non-zero pre-push hook (vgate) gives ``vgate_rejected`` with the gate tail.
    The push never skips the hook and cannot move an existing remote branch. Only the
    ``git push`` call goes to ``push_runner`` (default: ``runner``).
    """
    refused = validate_request(plan)
    if refused is not None:
        return refused
    branch = plan.head_branch.strip()
    commit = plan.integration_commit.strip()
    if expected_origin is not None:
        try:
            verify_push_destination(
                Path(cwd) if cwd is not None else Path.cwd(),
                expected_origin,
                runner=lambda argv, run_cwd: runner(argv, run_cwd),
            )
        except OriginResolutionError as exc:
            return PublishError(PublishReason(exc.code), exc.code)
    remote_sha, failure = _remote_branch_sha(runner, branch, cwd)
    if failure is not None:
        return failure
    if remote_sha is not None:
        if remote_sha == commit or (
            len(commit) < len(remote_sha) and remote_sha.startswith(commit)
        ):
            return None
        return _error(
            PublishReason.BRANCH_EXISTS,
            f"remote branch {branch!r} already points at a different commit",
        )
    # The lookup above is only advice: another writer can create the branch before this
    # push. An ordinary push would then fast-forward their branch to ours when it sits at an
    # ancestor of the commit. The lease below names this one ref with an EMPTY expected
    # value, which git defines as "the ref must not already exist" (git-push, the
    # force-with-lease option). That is a create-only update, checked by the client against
    # the ref advertisement and again by the remote when it applies the update. It is not a
    # force-push: a lease whose expectation is "absent" can only ever create the ref, so
    # it cannot overwrite or rewind a branch, which the design forbids. The pre-push hook
    # still runs.
    result = (push_runner or runner)(
        [
            "git",
            "push",
            f"--force-with-lease=refs/heads/{branch}:",
            "origin",
            f"{commit}:refs/heads/{branch}",
        ],
        cwd,
    )
    if result.returncode != 0:
        return _classify_push_failure(result, branch)
    confirmed_sha, confirm_error = _remote_branch_sha(runner, branch, cwd)
    if confirm_error is not None:
        return PublishError(PublishReason.PUSH_FAILED, confirm_error.message)
    if confirmed_sha is None or confirmed_sha.lower() != commit.lower():
        return _error(
            PublishReason.PUSH_FAILED,
            f"remote branch {branch} absent or not at integration commit after push",
        )
    return None


def check_worktree_at_commit(
    plan: DeliverPlan, runner: CommandRunner, cwd: Path | None = None
) -> PublishError | None:
    """Check that ``cwd`` has the integration commit checked out and a clean tree.

    The pre-push hook tests the checkout, not the pushed commit, so pushing from a
    directory at another commit, or with local changes, would gate the wrong content.
    Ignored files are not counted. The status command runs only after HEAD matched.
    """
    commit = plan.integration_commit.strip()
    where = str(cwd) if cwd is not None else "the current directory"
    fix = (
        f"run `git merge --ff-only {commit}` or `git checkout --detach {commit}` in {where}, "
        "with a clean working tree, then try again"
    )
    head = runner(["git", "rev-parse", "HEAD"], cwd)
    if head.returncode != 0:
        return _error(
            PublishReason.WORKTREE_NOT_AT_INTEGRATION_COMMIT,
            f"could not read HEAD in {where}; {fix}",
            head,
        )
    head_sha = head.stdout.strip()
    head_detail = _detail(head, command="git rev-parse")
    if not head_sha or not head_detail:
        return _error(
            PublishReason.WORKTREE_NOT_AT_INTEGRATION_COMMIT,
            f"git rev-parse HEAD printed nothing in {where}; {fix}",
            head,
            command="git rev-parse",
        )
    if not (head_sha == commit or (len(commit) < len(head_sha) and head_sha.startswith(commit))):
        return _error(
            PublishReason.WORKTREE_NOT_AT_INTEGRATION_COMMIT,
            f"{where} is not at the integration commit {commit} ({head_detail}); {fix}",
            command="git rev-parse",
        )
    # Explicit flags: a local ``status.showUntrackedFiles`` or submodule-ignore setting
    # must not hide a change from this check.
    status = runner(
        ["git", "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"], cwd
    )
    if status.returncode != 0:
        return _error(
            PublishReason.WORKTREE_NOT_AT_INTEGRATION_COMMIT,
            f"could not read the working tree status in {where}; {fix}",
            status,
        )
    if status.stdout.strip():
        status_detail = _detail(status, command="git status")
        return _error(
            PublishReason.WORKTREE_NOT_AT_INTEGRATION_COMMIT,
            f"{where} has uncommitted or untracked changes: {status_detail}; {fix}",
            command="git status",
        )
    return None


def find_open_pr(
    plan: DeliverPlan, runner: CommandRunner, cwd: Path | None = None, repository: str | None = None
) -> tuple[str | None, PublishError | None]:
    """Return the URL of an open draft PR for the head branch, if one exists.

    Only a draft is ever reused: the ready gate leaves a pull request unchanged when it
    stops, so reusing one that is already ready would record a ready PR as not ready.
    An open PR that is ready is ``pr_not_draft``; one whose draft state cannot be read
    is ``pr_lookup_failed``.
    """
    try:
        repository = _resolve_target(repository, cwd, runner)
    except ValueError:
        return None, _error(PublishReason.PR_LOOKUP_FAILED, "a safe OWNER/REPO target is required")
    repo_args = ["--repo", repository] if repository else []
    result = runner(
        [
            "gh",
            "pr",
            "list",
            *repo_args,
            "--state",
            "open",
            "--head",
            plan.head_branch.strip(),
            "--base",
            plan.base_branch.strip(),
            "--json",
            "number,url,isDraft",
            "--limit",
            "1",
        ],
        cwd,
    )
    if result.returncode != 0:
        return None, _error(
            PublishReason.PR_LOOKUP_FAILED, "gh pr list failed", result, command="gh pr list"
        )
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None, _error(PublishReason.PR_LOOKUP_FAILED, "gh pr list returned invalid JSON")
    if not isinstance(rows, list):
        return None, _error(PublishReason.PR_LOOKUP_FAILED, "gh pr list returned unexpected data")
    for row in rows:
        url = row.get("url") if isinstance(row, dict) else None
        if not isinstance(url, str) or not url:
            continue
        url_check = classify_diagnostic(url, command="gh pr list", exit_code=0)
        safe_url = url if (not url_check.withheld and url_check.checked) else url_check.text
        is_draft = row.get("isDraft")
        if not isinstance(is_draft, bool):
            return None, _error(
                PublishReason.PR_LOOKUP_FAILED,
                f"gh pr list did not say whether open pull request {safe_url} is a draft",
                command="gh pr list",
            )
        if not is_draft:
            return None, _error(
                PublishReason.PR_NOT_DRAFT,
                f"open pull request {safe_url} is already marked ready for review; "
                "verdict deliver reuses only a draft and never changes a ready pull request",
                command="gh pr list",
            )
        return url, None
    return None, None


@dataclass(frozen=True)
class PrSnapshot:
    """Live PR identity and branch/head fields read from GitHub via ``gh pr view``."""

    number: int
    url: str
    state: str
    is_draft: bool | None
    head_sha: str
    base_branch: str
    head_branch: str
    base_repo: str
    head_repo: str
    body: str | None


def _repo_slug_from_json(value: object, owner_fallback: object = None) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        nwo = value.get("nameWithOwner")
        if isinstance(nwo, str) and nwo.strip():
            return nwo.strip()
        name = value.get("name")
        owner = value.get("owner")
        login = ""
        if isinstance(owner, dict) and isinstance(owner.get("login"), str):
            login = str(owner["login"])
        elif isinstance(owner, str):
            login = owner
        elif isinstance(owner_fallback, dict) and isinstance(owner_fallback.get("login"), str):
            login = str(owner_fallback["login"])
        if isinstance(name, str) and name and login:
            return f"{login}/{name}"
    return ""


def _read_pr_files_snapshot(
    runner: CommandRunner, cwd: Path | None, url_or_number: str, repository: str
) -> dict[str, Any] | None:
    """Read-only draft PR shape via gh pr view.

    Returns normalized keys ``is_draft`` (bool | None), ``base`` (str), ``head`` (str),
    ``head_sha`` (lowercase str) and ``files`` (list of repo-relative path strings),
    or None when the PR cannot be read or parsed.
    """
    result = runner(
        [
            "gh",
            "pr",
            "view",
            url_or_number,
            "--repo",
            repository,
            "--json",
            "isDraft,baseRefName,headRefName,headRefOid,files",
        ],
        cwd,
    )
    if result.returncode != 0:
        return None
    try:
        raw = json.loads(result.stdout or "")
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    files_raw = raw.get("files")
    if not isinstance(files_raw, list):
        return None
    paths: list[str] = []
    for item in files_raw:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            paths.append(str(item["path"]))
        elif isinstance(item, str):
            paths.append(item)
        else:
            return None
    is_draft = raw.get("isDraft")
    return {
        "is_draft": is_draft if isinstance(is_draft, bool) else None,
        "base": str(raw.get("baseRefName") or ""),
        "head": str(raw.get("headRefName") or ""),
        "head_sha": str(raw.get("headRefOid") or "").strip().lower(),
        "files": paths,
    }


def read_pr_snapshot(
    runner: CommandRunner, pr_ref: str, *, repository: str, cwd: Path | None = None
) -> PrSnapshot | None:
    """Read live PR state/repository/branch/head fields with ``--repo``; None on read failure."""
    try:
        repo_slug = _require_repo_slug(repository)
    except ValueError:
        return None
    ref = pr_ref.strip()
    if not ref:
        return None
    result = runner(
        [
            "gh",
            "pr",
            "view",
            "--repo",
            repo_slug,
            ref,
            "--json",
            "number,url,state,isDraft,headRefOid,baseRefName,headRefName,"
            "headRepository,headRepositoryOwner,body",
        ],
        cwd,
    )
    if result.returncode != 0:
        return None
    try:
        raw = json.loads(result.stdout or "")
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    number = raw.get("number")
    num = number if isinstance(number, int) and not isinstance(number, bool) else 0
    is_draft_raw = raw.get("isDraft")
    is_draft = is_draft_raw if isinstance(is_draft_raw, bool) else None
    body_raw = raw.get("body")
    body = body_raw if isinstance(body_raw, str) else None
    url_raw = raw.get("url")
    url = url_raw.strip() if isinstance(url_raw, str) else ""
    url_match = _PR_SNAPSHOT_URL_RE.fullmatch(url)
    url_repo = f"{url_match.group(1)}/{url_match.group(2)}" if url_match else ""
    url_number = int(url_match.group(3)) if url_match else 0
    requested_url = _PR_SNAPSHOT_URL_RE.fullmatch(ref)
    requested_number = (
        int(requested_url.group(3)) if requested_url else int(ref) if ref.isdecimal() else 0
    )
    requested_repo = (
        f"{requested_url.group(1)}/{requested_url.group(2)}" if requested_url else repo_slug
    )
    base_repo = (
        url_repo
        if num > 0
        and num == url_number
        and num == requested_number
        and url_repo.casefold() == repo_slug.casefold()
        and requested_repo.casefold() == repo_slug.casefold()
        else ""
    )
    head_repo = _repo_slug_from_json(raw.get("headRepository"), raw.get("headRepositoryOwner"))
    if head_repo.casefold() != repo_slug.casefold():
        head_repo = ""
    return PrSnapshot(
        number=num,
        url=url,
        state=str(raw.get("state") or "").upper(),
        is_draft=is_draft,
        head_sha=str(raw.get("headRefOid") or "").strip().lower(),
        base_branch=str(raw.get("baseRefName") or ""),
        head_branch=str(raw.get("headRefName") or ""),
        base_repo=base_repo,
        head_repo=head_repo,
        body=body,
    )


def find_intent_marker_pr(
    plan: DeliverPlan,
    intent: Path,
    *,
    runner: CommandRunner,
    cwd: Path | None = None,
    repository: str,
) -> str | None:
    """Find the single PR carrying this run's intent marker (draft, ready or closed).

    Read-only: never creates or pushes. Returns None when the intent token is
    malformed or zero/multiple matching PRs exist (caller fails closed with
    ``creation_unconfirmed``).
    """
    try:
        repo_slug = _require_repo_slug(repository)
        token = intent.read_text(encoding="ascii")
    except (OSError, UnicodeError, ValueError):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return None
    result = runner(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo_slug,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,url,state,isDraft,headRefOid,body",
        ],
        cwd,
    )
    if result.returncode != 0:
        return None
    try:
        rows = json.loads(result.stdout or "")
    except ValueError:
        return None
    if not isinstance(rows, list) or len(rows) >= 100:
        return None
    marker = f"<!-- verdict-create:{token} -->"
    urls: list[str] = []
    for row in rows:
        if (
            isinstance(row, dict)
            and isinstance(row.get("body"), str)
            and marker in row["body"].splitlines()
            and isinstance(row.get("url"), str)
            and _PR_URL_RE.fullmatch(row["url"])
        ):
            urls.append(row["url"])
    return urls[0] if len(urls) == 1 else None


def create_draft_pr(
    plan: DeliverPlan,
    title: str,
    body: str,
    runner: CommandRunner,
    cwd: Path | None = None,
    repository: str | None = None,
) -> tuple[str | None, PublishError | None]:
    """Create a draft PR. The body goes through a temp file, never argv."""
    fd, name = tempfile.mkstemp(prefix="verdict-deliver-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        try:
            repository = _resolve_target(repository, cwd, runner)
        except ValueError:
            return None, _error(
                PublishReason.PR_CREATE_FAILED, "a safe OWNER/REPO target is required"
            )
        repo_args = ["--repo", repository] if repository else []
        result = runner(
            [
                "gh",
                "pr",
                "create",
                *repo_args,
                "--draft",
                "--base",
                plan.base_branch.strip(),
                "--head",
                plan.head_branch.strip(),
                "--title",
                title,
                "--body-file",
                name,
            ],
            cwd,
        )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name)
    if result.returncode != 0:
        return None, _error(
            PublishReason.PR_CREATE_FAILED, "gh pr create failed", result, command="gh pr create"
        )
    match = _PR_URL_RE.search(result.stdout)
    if match is None:
        return None, _error(PublishReason.PR_CREATE_FAILED, "gh pr create printed no PR URL")
    return match.group(0), None


def _recover_create(
    intent: Path,
    plan: DeliverPlan,
    runner: CommandRunner,
    cwd: Path | None,
    repository: str | None = None,
) -> PublishResult | PublishError:
    """Read only. A branch-name match alone cannot prove who created a PR."""
    unresolved = PublishError(
        PublishReason.CREATION_UNCONFIRMED,
        "PR creation unconfirmed; no new create attempted. Reconcile the original PR.",
    )
    try:
        token = intent.read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return unresolved
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return unresolved
    lookup_limit = 100
    repo_args = ["--repo", repository] if repository else []
    result = runner(
        [
            "gh",
            "pr",
            "list",
            *repo_args,
            "--state",
            "all",
            "--head",
            plan.head_branch.strip(),
            "--base",
            plan.base_branch.strip(),
            "--limit",
            str(lookup_limit),
            "--json",
            "url,state,isDraft,headRefOid,body",
        ],
        cwd,
    )
    if result.returncode:
        return unresolved
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        return unresolved
    if not isinstance(rows, list) or len(rows) >= lookup_limit:
        return unresolved  # Truncation could hide another matching PR.
    marker = f"<!-- verdict-create:{token} -->"
    matches = []
    for candidate in rows:
        if not isinstance(candidate, dict) or not isinstance(candidate.get("body"), str):
            return unresolved
        if marker in candidate["body"].splitlines():
            matches.append(candidate)
    if len(matches) != 1:
        return unresolved
    row = matches[0]
    url = row.get("url")
    if (
        row.get("state") != "OPEN"
        or row.get("isDraft") is not True
        or row.get("headRefOid") != plan.integration_commit
        or not isinstance(url, str)
        or not _PR_URL_RE.fullmatch(url)
    ):
        return unresolved
    return PublishResult(pr_url=url, branch=plan.head_branch.strip(), created=False)


def publish_branch_and_pr(
    plan: DeliverPlan,
    title: str,
    body: str,
    *,
    runner: CommandRunner = run_command,
    push_runner: CommandRunner | None = None,
    cwd: Path | None = None,
    intent: Path | None = None,
    repository: str | None = None,
    expected_origin: str | None = None,
) -> PublishResult | PublishError:
    """Push the head branch and create or reuse the draft PR.

    ``push_runner`` runs the ``git push`` call only. Left unset, the default runner
    pushes with ``DEFAULT_PUSH_TIMEOUT_S`` (a pre-push hook can be slow) and an
    injected ``runner`` runs the push as well.
    """
    refused = validate_request(plan)
    if refused is not None:
        return refused
    if not title.strip():
        return _error(PublishReason.INVALID_REQUEST, "pull request title is required")
    unavailable = check_tools(runner, cwd)
    if unavailable is not None:
        return unavailable
    if push_runner is None and runner is run_command:
        push_runner = functools.partial(run_command, timeout=DEFAULT_PUSH_TIMEOUT_S)
    repository = repository or getattr(plan, "repository", None)
    try:
        repository = _resolve_target(repository, cwd, runner)
    except ValueError:
        return _error(PublishReason.PR_LOOKUP_FAILED, "a safe OWNER/REPO target is required")
    if intent is not None and os.path.lexists(intent):
        return _recover_create(intent, plan, runner, cwd, repository)
    pushed = push_branch(
        plan, runner, cwd, push_runner=push_runner, expected_origin=expected_origin
    )
    if pushed is not None:
        return pushed
    branch = plan.head_branch.strip()
    existing, lookup_error = find_open_pr(plan, runner, cwd, repository)
    if lookup_error is not None:
        return lookup_error
    if existing is not None:
        return PublishResult(pr_url=existing, branch=branch, created=False)
    if intent is not None:
        token = os.urandom(16).hex()
        try:
            with intent.open("x", encoding="ascii") as handle:
                handle.write(token)
                handle.flush()
                os.fsync(handle.fileno())
            directory = os.open(intent.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except FileExistsError:
            return _recover_create(intent, plan, runner, cwd, repository)
        except OSError:
            return PublishError(
                PublishReason.CREATION_UNCONFIRMED,
                "Cannot persist PR creation intent; stopping before create.",
            )
        body = f"{body}\n\n<!-- verdict-create:{token} -->\n"
    url, create_error = create_draft_pr(plan, title, body, runner, cwd, repository)
    if create_error is not None:
        if intent is not None:
            return PublishError(PublishReason.CREATION_UNCONFIRMED, create_error.message)
        return create_error
    assert url is not None
    return PublishResult(pr_url=url, branch=branch, created=True)


def read_pull_observation(
    runner: CommandRunner, pr_ref: str, *, repository: str, cwd: Path | None = None
) -> dict[str, Any] | None:
    """Read-only pull identity used by WAIT_MERGE. Argv never names a merge action."""
    try:
        repo_slug = _require_repo_slug(repository)
    except ValueError:
        return None
    match = _PR_SNAPSHOT_URL_RE.fullmatch(pr_ref.strip())
    if match is None or f"{match.group(1)}/{match.group(2)}".casefold() != repo_slug.casefold():
        return None
    result = runner(["gh", "api", f"repos/{repo_slug}/pulls/{match.group(3)}"], cwd)
    if result.returncode != 0:
        return None
    try:
        raw = json.loads(result.stdout or "")
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    head = raw.get("head")
    base = raw.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return None
    base_repo = base.get("repo")
    repository_name = ""
    if isinstance(base_repo, dict) and isinstance(base_repo.get("full_name"), str):
        repository_name = str(base_repo["full_name"])
    merged = raw.get("merged") is True
    state = "MERGED" if merged else str(raw.get("state") or "").upper()
    commit = raw.get("merge_commit_sha")
    return {
        "state": state,
        "head_sha": str(head.get("sha") or "").strip().lower(),
        "base_branch": str(base.get("ref") or ""),
        "repository": repository_name,
        "merge_commit": str(commit).strip().lower() if isinstance(commit, str) else "",
        "url": pr_ref.strip(),
    }


def commit_is_on_base(
    runner: CommandRunner, commit: str, base_branch: str, *, cwd: Path | None = None
) -> bool | None:
    """True when ``commit`` is the base tip or an ancestor of ``origin/<base>``."""
    sha = commit.strip().lower()
    branch = base_branch.strip()
    if len(sha) != 40 or any(ch not in "0123456789abcdef" for ch in sha):
        return None
    if not branch or branch.startswith("-") or ".." in branch or "/" in branch:
        return None
    tip = runner(["git", "rev-parse", f"origin/{branch}"], cwd)
    if tip.returncode != 0:
        return None
    base_sha = tip.stdout.strip().lower()
    if len(base_sha) != 40:
        return None
    if sha == base_sha:
        return True
    path = runner(["git", "rev-list", "--ancestry-path", f"{sha}..{base_sha}"], cwd)
    if path.returncode != 0:
        return None
    return bool(path.stdout.strip())
