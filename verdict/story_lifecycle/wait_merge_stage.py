"""WAIT_MERGE stage: observe the merge. This stage never merges.

With the operator's switch on, an open pull request is offered to ``merge_submit``, which
decides alone. Off, which is the default, the stage only waits.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_publish import read_pr_snapshot, run_command
from verdict.orchestration.deliver_service import read_delivery_record
from verdict.orchestration.merge_submit import attempt_merge, sent_by_verdict
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.machine import StoryEvent, active_merge_wait
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir
from verdict.story_lifecycle.wait_checks_stage import read_pr


def make_wait_merge_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Observe the delivered pull request. An open pull request stays in WAIT_MERGE."""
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
        # CI repair moves the head after delivery, so the delivery record can be behind it.
        ready = _ready_evidence(ctx)
        expected_head = str(ready.get("head") or "").lower()
        # Another pull request can carry the same head, so READY's URL must match too.
        if len(expected_head) != 40 or ready.get("pr_url") != record.pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        snapshot = _observe(record.pr_url, ctx=ctx, root=root, deps=injected)
        if snapshot is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_unreadable"})
        # Never credit this pull request with an answer about another one.
        if snapshot.get("url") != record.pr_url:
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_unreadable"})
        state = str(snapshot.get("state") or "").upper()
        live_head = str(snapshot.get("head_sha") or "").lower()
        number = snapshot.get("pr_number")
        pr_number = number if type(number) is int and number > 0 else None
        if state == "CLOSED":
            return StageResult(StoryEvent.BLOCK, {"reason": "pr_closed_unmerged"})
        if state == "OPEN":
            if live_head != expected_head:
                return StageResult(StoryEvent.BLOCK, {"reason": "head_moved"})
            if pr_number is not None and snapshot.get("base_branch") == "main":
                attempt_merge(identity=ctx.identity, pr=pr_number, head_sha=expected_head)
            return None
        if state != "MERGED":
            return StageResult(StoryEvent.BLOCK, {"reason": "merge_unreadable"})
        if live_head != expected_head:
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        # Only the live answer says where the pull request merged; never fill it in.
        base_branch = str(snapshot.get("base_branch") or "")
        if not base_branch or base_branch != ready.get("base_branch"):
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        repository = str(snapshot.get("repository") or "")
        if repository.casefold() != ctx.identity.repository.casefold():
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        merge_commit = str(snapshot.get("merge_commit") or "").lower()
        if len(merge_commit) != 40:
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        if not _on_base(merge_commit, base_branch, root=root, deps=injected):
            return StageResult(StoryEvent.BLOCK, {"reason": "merged_head_mismatch"})
        evidence: dict[str, Any] = {
            "state": "MERGED",
            "repository": ctx.identity.repository,
            "base_branch": base_branch,
            "pr_url": record.pr_url,
            "head": expected_head,
            "consumed_head": live_head,
            "merge_commit": merge_commit,
            "merge_commit_on_base": True,
            "merge_authorized": pr_number is not None
            and sent_by_verdict(ctx.identity, pr_number, expected_head),
        }
        if pr_number is not None:
            evidence["pr_number"] = pr_number
        return StageResult(StoryEvent.MERGE_OBSERVED, evidence)

    return _port


def _ready_evidence(ctx: StageContext) -> Mapping[str, Any]:
    """The head and pull request READY verified: the ones this wait is about."""
    wait = active_merge_wait(ctx.ledger.fold())
    evidence = wait.fields.get("evidence") if wait is not None else None
    return evidence if isinstance(evidence, Mapping) else {}


def _observe(
    pr_url: str, *, ctx: StageContext, root: Path, deps: Mapping[str, Any]
) -> dict[str, Any] | None:
    reader = deps.get("merge_reader")
    if callable(reader):
        observed = reader(pr_url)
        return dict(observed) if isinstance(observed, Mapping) else None
    runner = deps.get("runner", run_command)
    snapshot = read_pr_snapshot(runner, pr_url, repository=ctx.identity.repository, cwd=Path(root))
    if snapshot is None or not snapshot.base_repo:
        # GitHub did not show which pull request answered, so nothing it says can be used.
        if not callable(deps.get("pr_reader")):
            return None
        return read_pr(pr_url, ctx=ctx, root=root, deps=deps)
    return {
        "state": snapshot.state,
        "head_sha": snapshot.head_sha,
        "url": snapshot.url,
        "base_branch": snapshot.base_branch,
        "repository": snapshot.base_repo,
        "pr_number": snapshot.number,
        "merge_commit": snapshot.merge_commit,
    }


def _on_base(merge_commit: str, base_branch: str, *, root: Path, deps: Mapping[str, Any]) -> bool:
    checker = deps.get("base_checker")
    if callable(checker):
        return checker(merge_commit, base_branch) is True
    fetched = run_command(["git", "fetch", "origin", base_branch], Path(root))
    if fetched.returncode != 0:
        return False
    present = run_command(
        ["git", "rev-parse", "--verify", "--quiet", f"{merge_commit}^{{commit}}"], Path(root)
    )
    if present.returncode != 0:
        return False
    ancestor = run_command(
        ["git", "merge-base", "--is-ancestor", merge_commit, f"origin/{base_branch}"], Path(root)
    )
    return ancestor.returncode == 0
