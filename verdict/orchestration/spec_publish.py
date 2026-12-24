"""Create-only draft design PR publication through allowlisted deliver_publish.

Security invariant (tests/test_merge_guard_surface.py): Verdict runtime NEVER applies labels
(no --label on create, no label API writes) and never spawns gh from non-allowlisted modules.
The operator applies the fixed wip label when readying the draft design PR.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

from verdict.orchestration import deliver_publish
from verdict.orchestration.deliver import DeliverPlan, slugify_title
from verdict.orchestration.deliver_publish import CommandRunner
from verdict.orchestration.spec_draft import _DraftOutcome, _DraftStatus

__all__ = ["publish_spec_draft"]

_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def _spec_branch_for(issue: int, title: str, revision: int = 1) -> str:
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ValueError("invalid revision number")
    base = f"verdict/spec-issue-{issue}-{slugify_title(title) or 'story'}"
    return base if revision == 1 else f"{base}-r{revision}"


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
) -> _DraftOutcome:
    """Commit change dir, push create-only and open an unlabelled draft PR via delivery."""
    if not _REPO_SLUG_RE.fullmatch(repository) or not branch.startswith("verdict/spec-issue-"):
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "unsafe publication target")
    if not change_id or "/" in change_id or "\\" in change_id or ".." in change_id:
        return _DraftOutcome(_DraftStatus.SHAPE_INVALID, "unsafe change id")

    cwd = Path(worktree)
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

    push_plan = dataclasses.replace(
        base_plan, head_branch=branch, base_branch="main", integration_commit=commit_sha
    )
    push_err = deliver_publish.push_branch(
        push_plan, runner, cwd=cwd, push_runner=runner, expected_origin=repository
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
    return _DraftOutcome(_DraftStatus.AWAITING_APPROVAL, "draft design PR open", pr_url=url)
