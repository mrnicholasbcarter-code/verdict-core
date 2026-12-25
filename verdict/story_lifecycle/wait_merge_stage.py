"""WAIT_MERGE stage: observe an external merge of the exact recorded head."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_publish import (
    commit_is_on_base,
    read_pull_observation,
    run_command,
)
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir


def make_wait_merge_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Observe merge state read-only. Never merge, approve, or mark a pull request."""
    injected = dict(deps or {})

    def _port(ctx: StageContext) -> StageResult | None:
        approval, reason = _fresh_approval(ctx, root=root, home=home, issue=issue, deps=injected)
        if approval is None:
            return StageResult(StoryEvent.BLOCK, {"reason": reason})
        run_dir = _reserved_run_dir(home, ctx)
        if run_dir is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "run_missing"})
        try:
            record = read_delivery_record(run_dir)
        except ValueError:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        if record is None or record.run_id != ctx.story_id or not record.pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        expected_head = (record.integration_commit or "").lower()
        expected_base = (record.base_branch or "").strip()
        if len(expected_head) != 40 or not expected_base:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        snapshot = _read_pull(record.pr_url, ctx=ctx, root=root, deps=injected)
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_unavailable"})
        state = str(snapshot.get("state") or "").upper()
        if state == "CLOSED":
            return StageResult(StoryEvent.BLOCK, {"reason": "pr_closed_unmerged"})
        live_head = str(snapshot.get("head_sha") or "").lower()
        live_base = str(snapshot.get("base_branch") or "").strip()
        live_repo = str(snapshot.get("repository") or "").strip()
        if state == "OPEN":
            if live_head != expected_head:
                return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
            return None
        if state != "MERGED":
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_unavailable"})
        merge_commit = str(snapshot.get("merge_commit") or "").lower()
        on_base = _on_base(merge_commit, expected_base, root=root, deps=injected)
        if (
            live_repo.casefold() != ctx.identity.repository.casefold()
            or live_base != expected_base
            or live_head != expected_head
            or len(merge_commit) != 40
            or on_base is not True
        ):
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        return StageResult(
            StoryEvent.MERGE_OBSERVED,
            {
                "state": "MERGED",
                "repository": ctx.identity.repository,
                "base_branch": expected_base,
                "head": expected_head,
                "consumed_head": expected_head,
                "merge_commit": merge_commit,
                "merge_commit_on_base": True,
                "pr_number": _pr_number(record.pr_url),
            },
        )

    return _port


def _read_pull(
    pr_url: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    reader = deps.get("pr_reader")
    if callable(reader):
        observed = reader(pr_url)
        return dict(observed) if isinstance(observed, Mapping) else None
    return read_pull_observation(
        run_command, pr_url, repository=ctx.identity.repository, cwd=Path(root)
    )


def _on_base(commit: str, base_branch: str, *, root: Path, deps: Mapping[str, Any]) -> bool | None:
    checker = deps.get("merge_on_base")
    if callable(checker):
        observed = checker(commit, base_branch)
        return observed if isinstance(observed, bool) else None
    return commit_is_on_base(run_command, commit, base_branch, cwd=Path(root))


def _pr_number(pr_url: str) -> int:
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdecimal() else 0
