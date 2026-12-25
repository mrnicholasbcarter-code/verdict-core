"""Create-only draft design PR publication through allowlisted deliver_publish.

Security invariant (tests/test_merge_guard_surface.py): Verdict runtime NEVER applies labels
(no --label on create, no label API writes) and never spawns gh from non-allowlisted modules.
The operator applies the fixed wip label when readying the draft design PR.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from verdict.orchestration import deliver_publish
from verdict.orchestration.deliver import DeliverPlan, slugify_title
from verdict.orchestration.deliver_publish import CommandRunner
from verdict.orchestration.spec_draft import _DraftOutcome, _DraftStatus

__all__ = ["publish_spec_draft"]

_WIP_PUSH_TIMEOUT_S = 900


def _wip_push_runner(argv: Sequence[str], cwd: Path | None) -> Any:
    """Run only the design-draft git push with the WIP-aware gate and extended budget."""
    env = os.environ.copy()
    env["VGATE_LINT_WIP"] = "1"
    return subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=_WIP_PUSH_TIMEOUT_S,
        env=env,
    )


_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def _spec_branch_for(issue: int, title: str, revision: int = 1) -> str:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("invalid revision number")
    base = f"verdict/spec-issue-{issue}-{slugify_title(title) or 'story'}"
    return base if revision == 1 else f"{base}-r{revision}"


def _scope_error(files: Sequence[str], change_id: str) -> str | None:
    """Return None when paths are all inside the change dir, else offending reason."""
    if not files:
        return "empty_diff"
    prefix = f"openspec/changes/{change_id}/"
    for raw in files:
        path = str(raw)
        parts = path.split("/")
        if not path.startswith(prefix) or path.startswith("/") or ".." in parts or "\\" in path:
            return path or "empty_path"
    return None


def _record_push_intent(state_dir: Path, record: Mapping[str, str]) -> bool:
    """Atomically persist push intent with restrictive directory permissions."""
    target = state_dir / "push-intent.json"
    tmp_name: str | None = None
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(dir=str(state_dir), prefix=".push-intent-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(record)))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
        return True
    except OSError:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        return False


def _load_push_intent(state_dir: Path) -> dict[str, Any] | None:
    """Load push intent strictly; None if unreadable or wrong field types."""
    try:
        raw = json.loads((state_dir / "push-intent.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    required = ("branch", "commit_sha", "content_digest", "create_token", "change_id", "repository")
    if any(not isinstance(raw.get(key), str) for key in required):
        return None
    if not raw["branch"] or not _SHA40_RE.fullmatch(raw["commit_sha"]):
        return None
    return raw


def _verify_draft_pr_shape(
    snap: Mapping[str, Any] | None, branch: str, commit_sha: str, change_id: str
) -> str | None:
    """Return None when PR facts match expectations, else a short mismatch reason."""
    if snap is None:
        return "pr_snapshot_unreadable"
    if snap.get("is_draft") is not True:
        return "pr_not_draft"
    if snap.get("base") != "main":
        return "pr_base_unexpected"
    head_sha = str(snap.get("head_sha") or "").lower()
    if snap.get("head") != branch or head_sha != commit_sha:
        return "pr_head_unexpected"
    files = snap.get("files")
    if not isinstance(files, (list, tuple)) or any(not isinstance(f, str) for f in files):
        return "pr_files_unreadable"
    return _scope_error(list(files), change_id)


def _recover_push_intent(
    *,
    state_dir: Path,
    branch: str,
    change_id: str,
    repository: str,
    worktree: Path,
    runner: CommandRunner,
    existing_pr_reader: Callable[[], Mapping[str, Any] | None] | None,
    pr_files_reader: Callable[[str], Sequence[str]] | None,
    verify_pr: Callable[[str, str], str | None],
) -> _DraftOutcome:
    rec = _load_push_intent(state_dir)
    if rec is None:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "push_intent_invalid")
    if rec["branch"] != branch or rec["change_id"] != change_id or rec["repository"] != repository:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "push_intent_mismatch")
    ls_res = runner(["git", "ls-remote", "origin", f"refs/heads/{branch}"], worktree)
    remote_sha = (ls_res.stdout or "").strip().split()[0] if (ls_res.stdout or "").strip() else ""
    if ls_res.returncode != 0 or remote_sha != rec["commit_sha"]:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "branch_not_at_intended_sha")
    if existing_pr_reader is None:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr_unverified")
    pr = existing_pr_reader()
    if not isinstance(pr, Mapping):
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr_unverified")
    url = str(pr.get("url") or "")
    token = rec["create_token"]
    body = str(pr.get("body") or "")
    if not url or pr.get("head_sha") != rec["commit_sha"] or (bool(token) and token not in body):
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr_adoption_mismatch")
    if pr_files_reader is not None:
        files = list(pr_files_reader(url))
        if _scope_error(files, change_id) is not None:
            return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr_files_out_of_scope")
    reason = verify_pr(url, rec["commit_sha"])
    if reason is not None:
        return _DraftOutcome(_DraftStatus.PR_UNEXPECTED, reason, pr_url=url)
    return _DraftOutcome(_DraftStatus.AWAITING_APPROVAL, "draft design PR adopted", pr_url=url)


def publish_spec_draft(
    *,
    base_plan: DeliverPlan,
    worktree: Path,
    change_id: str,
    branch: str,
    title: str,
    body: str,
    repository: str,
    runner: CommandRunner,
    state_dir: Path | None = None,
    content_digest: str | None = None,
    changed_files_reader: Callable[[], Sequence[str]] | None = None,
    pr_files_reader: Callable[[str], Sequence[str]] | None = None,
    existing_pr_reader: Callable[[], Mapping[str, Any] | None] | None = None,
    pr_reader: Callable[[str], Mapping[str, Any] | None] | None = None,
    push_runner: CommandRunner | None = None,
) -> _DraftOutcome:
    """Commit change dir, push create-only and open an unlabelled draft PR via delivery."""
    if not _REPO_SLUG_RE.fullmatch(repository) or not branch.startswith("verdict/spec-issue-"):
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "unsafe publication target")
    if not change_id or "/" in change_id or "\\" in change_id or ".." in change_id:
        return _DraftOutcome(_DraftStatus.SHAPE_INVALID, "unsafe change id")

    cwd = Path(worktree)

    def _verify(url: str, expected_sha: str) -> str | None:
        snap: Mapping[str, Any] | None
        if pr_reader is not None:
            snap = pr_reader(url)
        else:
            snap = deliver_publish._read_pr_files_snapshot(runner, cwd, url, repository)
        return _verify_draft_pr_shape(snap, branch, expected_sha, change_id)

    if state_dir is not None and (Path(state_dir) / "push-intent.json").exists():
        return _recover_push_intent(
            state_dir=Path(state_dir),
            branch=branch,
            change_id=change_id,
            repository=repository,
            worktree=cwd,
            runner=runner,
            existing_pr_reader=existing_pr_reader,
            pr_files_reader=pr_files_reader,
            verify_pr=_verify,
        )

    change_rel = f"openspec/changes/{change_id}"
    if runner(["git", "add", "--", change_rel], cwd).returncode != 0:
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "git add failed")
    message = f"spec: draft OpenSpec change for #{int(base_plan.issue_number)}"
    if runner(["git", "commit", "-m", message], cwd).returncode != 0:
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "git commit failed")
    head_res = runner(["git", "rev-parse", "HEAD"], cwd)
    commit_sha = (head_res.stdout or "").strip().lower()
    if head_res.returncode != 0 or not _SHA40_RE.fullmatch(commit_sha):
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "head commit unreadable")

    if changed_files_reader is not None:
        changed_files = list(changed_files_reader())
    else:
        diff_res = runner(["git", "diff", "--name-only", "origin/main..HEAD"], cwd)
        if diff_res.returncode != 0:
            base_ref = base_plan.base_branch or "main"
            diff_res = runner(["git", "diff", "--name-only", f"{base_ref}..HEAD"], cwd)
        if diff_res.returncode != 0:
            return _DraftOutcome(_DraftStatus.SCOPE_VIOLATION, "diff_unreadable")
        changed_files = [ln.strip() for ln in diff_res.stdout.splitlines() if ln.strip()]
    scope_err = _scope_error(changed_files, change_id)
    if scope_err is not None:
        return _DraftOutcome(_DraftStatus.SCOPE_VIOLATION, scope_err)

    if state_dir is not None:
        digest = content_digest or ""
        record = {
            "branch": branch,
            "commit_sha": commit_sha,
            "content_digest": digest,
            "create_token": digest[:24] if digest else "",
            "change_id": change_id,
            "repository": repository,
        }
        if not _record_push_intent(Path(state_dir), record):
            return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "push_intent_write_failed")

    push_plan = dataclasses.replace(
        base_plan, head_branch=branch, base_branch="main", integration_commit=commit_sha
    )
    push_err = deliver_publish.push_branch(
        push_plan, runner, cwd=cwd, push_runner=push_runner or runner, expected_origin=repository
    )
    if push_err is not None:
        try:
            status = _DraftStatus(push_err.reason.value)
        except ValueError:
            status = _DraftStatus.PUSH_FAILED
        return _DraftOutcome(status, push_err.message or push_err.reason.value)

    title_clean = " ".join(
        re.sub(
            r"<!--.*?-->",
            "",
            re.sub(r"(?i)\b(?:closes|fixes|resolves)\s+#\d+", "[ref-redacted]", title),
            flags=re.S,
        ).split()
    )[:120]
    url, create_err = deliver_publish.create_draft_pr(
        push_plan, f"spec: {title_clean}", body, runner, cwd=cwd, repository=repository
    )
    if create_err is not None:
        return _DraftOutcome(
            _DraftStatus.PR_CREATE_FAILED, create_err.message or "draft PR create failed"
        )
    if not url:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr url not confirmed")
    verify_reason = _verify(url, commit_sha)
    if verify_reason is not None:
        return _DraftOutcome(_DraftStatus.PR_UNEXPECTED, verify_reason, pr_url=url)
    return _DraftOutcome(_DraftStatus.AWAITING_APPROVAL, "draft design PR open", pr_url=url)
