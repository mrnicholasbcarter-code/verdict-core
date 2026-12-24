"""Create-only draft design PR publication with fixed wip tag at creation only.

Operator-granted write surface (2026-12-24): apply the existing fixed ``wip`` tag once
on a draft PR Verdict opens. Never manage tags, never mark ready, never merge.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import tempfile
from pathlib import Path

from verdict.orchestration.deliver import DeliverPlan, slugify_title
from verdict.orchestration.deliver_publish import CommandRunner, push_branch
from verdict.orchestration.spec_draft import _DraftOutcome, _DraftStatus

__all__ = ["publish_spec_draft"]

_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
_PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[1-9][0-9]*$")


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
    """Verify tag exists BEFORE commit/push, commit fixed change dir, push create-only and open draft PR."""
    if not _REPO_SLUG_RE.fullmatch(repository) or not branch.startswith("verdict/spec-issue-"):
        return _DraftOutcome(_DraftStatus.PUSH_FAILED, "unsafe publication target")
    if not change_id or "/" in change_id or "\\" in change_id or ".." in change_id:
        return _DraftOutcome(_DraftStatus.SHAPE_INVALID, "unsafe change id")

    tag_res = runner(["gh", "api", f"repos/{repository}/labels/wip"], None)
    if tag_res.returncode != 0:
        return _DraftOutcome(_DraftStatus.LABEL_MISSING, "fixed wip label does not exist")
    try:
        tag_row = json.loads(tag_res.stdout or "{}")
    except ValueError:
        tag_row = {}
    if not isinstance(tag_row, dict) or tag_row.get("name") != "wip":
        return _DraftOutcome(_DraftStatus.LABEL_MISSING, "wip tag verification failed")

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
    push_err = push_branch(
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
    fd, body_name = tempfile.mkstemp(suffix=".md", prefix="spec-body-")
    body_path = Path(body_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        pr_res = runner(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                repository,
                "--draft",
                "--base",
                "main",
                "--head",
                branch,
                "--label",
                "wip",
                "--title",
                f"spec: {title_clean}",
                "--body-file",
                str(body_path),
            ],
            cwd,
        )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(body_path)

    if pr_res.returncode != 0:
        return _DraftOutcome(_DraftStatus.PR_CREATE_FAILED, "gh pr create failed")
    lines = [line.strip() for line in (pr_res.stdout or "").splitlines() if line.strip()]
    url = next((line for line in reversed(lines) if _PR_URL_RE.match(line)), "")
    if not url:
        return _DraftOutcome(_DraftStatus.CREATION_UNCONFIRMED, "pr url not confirmed")
    return _DraftOutcome(_DraftStatus.AWAITING_APPROVAL, "draft design PR open", pr_url=url)
