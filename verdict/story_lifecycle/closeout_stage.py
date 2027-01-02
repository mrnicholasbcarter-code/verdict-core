"""CLOSEOUT stage: run the existing closeout cycle and close only on accepted evidence."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver_service import read_delivery_record
from verdict.story_lifecycle.controller import StageContext, StagePort, StageResult
from verdict.story_lifecycle.ledger import StageEntry
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_lifecycle.plan_stage import _fresh_approval, _reserved_run_dir


def make_closeout_port(
    *, root: Path, home: Path, issue: int, deps: Mapping[str, Any] | None = None
) -> StagePort:
    """Hold CLOSEOUT until accepted evidence exists. Never close the GitHub issue here."""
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
        # Closeout evidence must be about the pull request whose merge was accepted.
        if not merge_accepted_for(record.pr_url, ctx.ledger.fold(), ctx.identity.repository):
            return StageResult(StoryEvent.BLOCK, {"reason": "evidence_missing"})
        observed = _observe_closeout(record.pr_url, root=root, deps=injected)
        if not isinstance(observed, Mapping):
            return None
        if observed.get("status") == "needs_person":
            return StageResult(StoryEvent.BLOCK, {"reason": "closeout_needs_person"})
        evidence_path = observed.get("evidence")
        if (
            observed.get("status") == "passed"
            and isinstance(evidence_path, str)
            and Path(evidence_path).is_file()
            and observed.get("dod_check") is True
        ):
            return StageResult(
                StoryEvent.CLOSEOUT_PASSED,
                {"status": "passed", "evidence": evidence_path, "dod_check": True},
            )
        return None

    return _port


def merge_accepted_for(pr_url: str, entries: list[StageEntry], repository: str) -> bool:
    """True when both the last merge wait and the merge that ended it name this pull request."""
    wait = merge = None
    accepted: StageEntry | None = None
    for entry in entries:
        event = entry.fields.get("event") if entry.kind == "transition" else None
        if event == StoryEvent.MERGE_WAIT_STARTED.value:
            wait, merge, accepted = entry, None, None
        elif event == StoryEvent.MERGE_OBSERVED.value:
            accepted = entry
        elif entry.kind == "merge_observed" and accepted is None:
            merge = entry
    if wait is None or merge is None or accepted is None:
        return False
    # The transition repeats the merge it accepted; both rows must describe the same one.
    named = accepted.fields.get("merge")
    if not isinstance(named, Mapping) or not named.get("merge_commit") or not named.get("head"):
        return False
    if any(merge.fields.get(key) != value for key, value in named.items()):
        return False
    waited = wait.fields.get("evidence")
    if not isinstance(waited, Mapping) or waited.get("pr_url") != pr_url:
        return False
    if waited.get("head") != named["head"]:
        return False
    if merge.fields.get("pr_url"):
        return bool(merge.fields["pr_url"] == pr_url)
    # An older release recorded the number and repository instead of the URL.
    repository = repository.casefold()
    number = merge.fields.get("pr_number")
    return (
        str(merge.fields.get("repository") or "").casefold() == repository
        and pr_url.casefold() == f"https://github.com/{repository}/pull/{number}"
    )


def _observe_closeout(
    pr_url: str, *, root: Path, deps: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    reader = deps.get("closeout_reader")
    if callable(reader):
        observed = reader(pr_url)
        return observed if isinstance(observed, Mapping) else None
    pr_number = _pr_number(pr_url)
    if pr_number is None:
        return None
    # Imported here so `verdict story run` stays importable when jsonschema is absent.
    from verdict.closeout import declaration, draft, execute, identity

    installed_root = Path(root)
    loaded = declaration.load_declarations(installed_root / "proof" / "closeout")
    match = next(
        (
            item.declaration
            for item in loaded
            if item.declaration is not None and item.declaration.pr == pr_number
        ),
        None,
    )
    if match is None:
        return None
    try:
        identity.check_installed_main(execute.make_run(installed_root), root=installed_root)
    except identity.IdentityRefusalError as exc:
        return {"status": "waiting_install", "reason": exc.reason}

    evidence_path = installed_root / "docs" / "proof" / "dod" / f"{match.story}.json"
    if not evidence_path.is_file():
        return {"status": "awaiting_proof", "reason": "evidence_missing"}

    result = execute.spawn(
        "check_dod",
        [f"docs/proof/dod/{match.story}.json"],
        root=installed_root,
        timeout=draft.CHECK_TIMEOUT_SECONDS,
    )
    if result.failure is None and result.exit_code == 0:
        return {"status": "passed", "evidence": str(evidence_path.resolve()), "dod_check": True}
    return {"status": "awaiting_proof", "reason": "check_dod_failed"}


def _pr_number(pr_url: str) -> int | None:
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    if not tail.isdecimal():
        return None
    number = int(tail)
    return number if number > 0 else None
