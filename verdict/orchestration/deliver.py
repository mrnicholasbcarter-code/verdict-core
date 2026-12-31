"""Delivery contracts and the fail-closed eligibility gate for ``verdict deliver``.

This module is pure: it reads a finished run directory and decides whether the
run may be delivered as a pull request. It never runs git, ``gh`` or any other
subprocess and never touches the network. It writes nothing, so
``events.jsonl`` and ``receipt.json`` are left byte-identical.

``plan_delivery`` returns a ``DeliverPlan`` for a verified ``COMPLETE`` run, or
a ``DeliverRefusal`` carrying a stable ``DeliverReason`` code. See the
``verdict-deliver`` OpenSpec change.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import (
    NodeKind,
    OrchestrationError,
    RunEvent,
    RunOutcome,
    route_family,
)
from verdict.orchestration.receipt import (
    EVENTS_FILE,
    RECEIPT_FILE,
    _parse_events_bytes,
    _read_bytes_nofollow,
    verify_run_receipt_from_bytes,
)

DEFAULT_BASE_BRANCH = "main"
BRANCH_PREFIX = "verdict/issue-"
MAX_SLUG_LENGTH = 40
_REVIEW_PASS = "PASS"
_REVIEW_INDEPENDENCE_STATE = "REVIEW_INDEPENDENCE"
_SLUG_RUN = re.compile(r"[^a-z0-9]+")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class DeliverReason(str, Enum):
    """Stable refusal codes. Values are part of the delivery record contract."""

    INVALID_REQUEST = "invalid_request"
    RUN_NOT_FOUND = "run_not_found"
    RUN_IN_PROGRESS = "run_in_progress"
    RUN_NOT_COMPLETE = "run_not_complete"
    RECEIPT_MISSING = "receipt_missing"
    RECEIPT_INVALID = "receipt_invalid"
    REVIEW_FAILED = "review_failed"
    NOTHING_TO_DELIVER = "nothing_to_deliver"


@dataclass(frozen=True)
class DeliverRequest:
    """What the operator asked for. ``issue_title`` is untrusted and only feeds the slug."""

    run_dir: Path
    issue_number: int
    issue_title: str = ""
    base_branch: str = DEFAULT_BASE_BRANCH
    repository: str | None = None


@dataclass(frozen=True)
class VerificationResult:
    command: str
    exit_code: int | None


@dataclass(frozen=True)
class NodeSummary:
    node_id: str
    kind: str
    final_state: str
    commit: str | None
    routes: tuple[str, ...]
    verification: tuple[VerificationResult, ...]


@dataclass(frozen=True)
class ReviewEvidence:
    status: str
    reviewer: str
    route_id: str
    blocking: int
    # "family", "route" or "unknown" (no REVIEW_INDEPENDENCE event recorded). "family" is
    # derived by ``review_independence_level``: the record alone never earns it.
    level: str
    implementer_families: tuple[str, ...]
    reviewer_family: str
    head_sha: str = ""


@dataclass(frozen=True)
class DeliverPlan:
    run_id: str
    goal: str
    issue_number: int
    base_branch: str
    head_branch: str
    integration_commit: str
    receipt_path: Path
    receipt_digest: str
    events_digest: str
    openspec_change: str | None
    nodes: tuple[NodeSummary, ...]
    review: ReviewEvidence
    repository: str | None = None


@dataclass(frozen=True)
class DeliverRefusal:
    code: DeliverReason
    message: str
    run_dir: Path | None = None


DeliverDecision = DeliverPlan | DeliverRefusal


def slugify_title(title: str) -> str:
    """Lower-case, each run of characters outside ``[a-z0-9]`` becomes one hyphen.

    Leading and trailing hyphens are stripped, the result is cut to 40 characters, and a
    trailing hyphen left by the cut is stripped again.
    """
    hyphenated = _SLUG_RUN.sub("-", title.lower()).strip("-")
    return hyphenated[:MAX_SLUG_LENGTH].strip("-")


def head_branch_name(issue_number: int, issue_title: str = "") -> str:
    """Deterministic ``verdict/issue-<N>-<slug>`` (``verdict/issue-<N>`` for an empty slug)."""
    slug = slugify_title(issue_title)
    return f"{BRANCH_PREFIX}{issue_number}-{slug}" if slug else f"{BRANCH_PREFIX}{issue_number}"


def _refuse(code: DeliverReason, message: str, run_dir: Path | None) -> DeliverRefusal:
    return DeliverRefusal(code=code, message=message, run_dir=run_dir)


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def integration_commit(events: list[RunEvent]) -> str:
    """The commit the latest attempt integrated and reviewed, or "" unless it finished COMPLETE.

    A resume appends a new ``run_started`` to the same log, so events before it belong to an
    earlier attempt, and one that names another run makes the log unusable. The receipt does
    not carry the commit. The runtime integrates, passes the integration barrier and passes the
    review before every COMPLETE finish, in that order. A finish that names another commit, a last
    integration that any of those steps does not follow, or one after the finish yields "".
    """
    starts = [i for i, e in enumerate(events) if e.type == "run_started"]
    if any(events[i].data.get("run_id") != events[starts[0]].data.get("run_id") for i in starts):
        return ""
    attempt = events[starts[-1] :] if starts else events
    finishes = [i for i, e in enumerate(attempt) if e.type == "run_finished"]
    if not finishes:
        return ""
    finished = attempt[finishes[-1]].data
    if any(e.type == "integrate" for e in attempt[finishes[-1] :]):
        return ""
    integrations = [i for i, e in enumerate(attempt[: finishes[-1]]) if e.type == "integrate"]
    if finished.get("outcome") != RunOutcome.COMPLETE.value or not integrations:
        return ""
    integrated = attempt[integrations[-1]].data
    commit = integrated.get("commit")
    if integrated.get("ok") is not True:
        return ""
    if not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit):
        return ""
    if not _passed_barrier_and_review(attempt[integrations[-1] + 1 : finishes[-1]]):
        return ""
    return commit if finished.get("integration_ref") in (None, "", commit) else ""


def _passed_barrier_and_review(events: list[RunEvent]) -> bool:
    """True when the last integration barrier passed and the last review after it did too."""
    barriers = [
        i
        for i, e in enumerate(events)
        if e.type == "barrier" and e.data.get("name") == "integration"
    ]
    if not barriers or events[barriers[-1]].data.get("ok") is not True:
        return False
    reviews = [e.data for e in events[barriers[-1] + 1 :] if e.type == "review"]
    if not reviews or reviews[-1].get("status") != _REVIEW_PASS:
        return False
    blocking = reviews[-1].get("blocking")
    return type(blocking) is int and blocking == 0


def _review_level(receipt: Mapping[str, Any]) -> str:
    level = "unknown"
    for event in receipt.get("controller_events") or []:
        data = _as_mapping(event)
        if data.get("state") == _REVIEW_INDEPENDENCE_STATE and data.get("level") in {
            "family",
            "route",
        }:
            level = str(data["level"])
    return level


def review_independence_level(
    recorded: str, reviewer_route: str, implementer_families: Sequence[str]
) -> str:
    """The independence level the ready gate may rely on.

    The run's own ``REVIEW_INDEPENDENCE`` record is a claim. It counts as ``family`` only
    when the evidence agrees: the reviewer route is named, at least one implementer family
    is known, and the reviewer's family is not one of them. A claimed ``family`` that the
    evidence does not support is ``route``, so the extra cross-family review runs.
    ``route`` and ``unknown`` are never upgraded.
    """
    if recorded != "family":
        return recorded
    route = reviewer_route.strip()
    families = {f for f in implementer_families if f}
    if not route or not families or route_family(route) in families:
        return "route"
    return "family"


def _command_text(command: Any) -> str:
    if isinstance(command, list | tuple):
        return " ".join(str(part) for part in command)
    return str(command or "")


def _node_summary(node: Mapping[str, Any]) -> NodeSummary:
    routes: list[str] = []
    for attempt in node.get("attempts") or []:
        route = str(_as_mapping(attempt).get("route_id") or "")
        if route and route not in routes:
            routes.append(route)
    verification = tuple(
        VerificationResult(
            command=_command_text(_as_mapping(v).get("command")),
            exit_code=(
                code
                if isinstance(code := _as_mapping(v).get("exit_code"), int)
                and not isinstance(code, bool)
                else None
            ),
        )
        for v in node.get("validated_by") or []
    )
    commit = node.get("commit")
    return NodeSummary(
        node_id=str(node.get("node_id") or ""),
        kind=str(node.get("kind") or ""),
        final_state=str(node.get("final_state") or ""),
        commit=str(commit) if commit else None,
        routes=tuple(routes),
        verification=verification,
    )


def plan_delivery(request: DeliverRequest) -> DeliverDecision:
    """Decide whether ``request.run_dir`` may be delivered. Pure: reads files only."""
    run_dir = Path(request.run_dir)

    issue = request.issue_number
    if isinstance(issue, bool) or not isinstance(issue, int) or issue < 1:
        return _refuse(
            DeliverReason.INVALID_REQUEST,
            f"issue number must be a positive integer, got {issue!r}",
            run_dir,
        )
    if not request.base_branch.strip():
        return _refuse(DeliverReason.INVALID_REQUEST, "base branch must not be empty", run_dir)

    events_path = run_dir / EVENTS_FILE
    if not run_dir.is_dir() or not events_path.is_file():
        return _refuse(
            DeliverReason.RUN_NOT_FOUND, f"no run found at {run_dir} (missing {EVENTS_FILE})", None
        )

    # Read each file once: the checks, the commit and the digests describe these bytes.
    try:
        events_bytes = _read_bytes_nofollow(events_path)
        events = _parse_events_bytes(events_bytes, events_path)
    except (OrchestrationError, OSError, ValueError) as exc:
        return _refuse(
            DeliverReason.RECEIPT_INVALID,
            f"cannot read {EVENTS_FILE} for {run_dir.name}: {exc}",
            run_dir,
        )

    finished = [e for e in events if e.type == "run_finished"]
    if not finished:
        return _refuse(
            DeliverReason.RUN_IN_PROGRESS,
            f"run {run_dir.name} has not finished (no run_finished event)",
            run_dir,
        )
    claimed = str(finished[-1].data.get("outcome") or "")
    if claimed != RunOutcome.COMPLETE.value:
        return _refuse(
            DeliverReason.RUN_NOT_COMPLETE,
            f"run {run_dir.name} ended {claimed or 'without an outcome'}, not COMPLETE",
            run_dir,
        )

    receipt_path = run_dir / RECEIPT_FILE
    if not receipt_path.is_file():
        return _refuse(
            DeliverReason.RECEIPT_MISSING, f"run {run_dir.name} has no {RECEIPT_FILE}", run_dir
        )
    try:
        receipt_bytes = _read_bytes_nofollow(receipt_path)
        problems = verify_run_receipt_from_bytes(receipt_bytes, events_bytes, run_dir)
    except Exception as exc:
        # Rebuilding reads every payload in the log; what it cannot read is not verified.
        problems = [f"{type(exc).__name__}: {exc}"]
        receipt_bytes = b""
    if problems:
        return _refuse(
            DeliverReason.RECEIPT_INVALID,
            f"receipt for run {run_dir.name} does not verify: {'; '.join(problems)}",
            run_dir,
        )
    try:
        parsed: Any = json.loads(receipt_bytes)
    except ValueError as exc:
        return _refuse(
            DeliverReason.RECEIPT_INVALID, f"cannot parse {RECEIPT_FILE}: {exc}", run_dir
        )
    receipt = _as_mapping(parsed)

    review = _as_mapping(receipt.get("review"))
    review_status = str(review.get("status") or "MISSING")
    blocking_raw = review.get("blocking")
    blocking = (
        blocking_raw if isinstance(blocking_raw, int) and not isinstance(blocking_raw, bool) else 0
    )
    if review_status != _REVIEW_PASS or blocking:
        return _refuse(
            DeliverReason.REVIEW_FAILED,
            f"review gate not passed for run {run_dir.name}: status {review_status}, "
            f"{blocking} blocking finding(s)",
            run_dir,
        )
    reviewer_route = str(review.get("route_id") or "").strip()
    if not reviewer_route:
        return _refuse(
            DeliverReason.REVIEW_FAILED,
            f"review for run {run_dir.name} passed without naming the reviewer route, "
            "so its independence cannot be shown",
            run_dir,
        )

    outcome = str(receipt.get("outcome") or "")
    if outcome != RunOutcome.COMPLETE.value:
        return _refuse(
            DeliverReason.RUN_NOT_COMPLETE,
            f"receipt for run {run_dir.name} records outcome {outcome or 'none'}: "
            f"{receipt.get('reason', '')}",
            run_dir,
        )

    nodes = tuple(_node_summary(_as_mapping(n)) for n in receipt.get("nodes") or [])
    integration = integration_commit(events)
    implement_ids = {n.node_id for n in nodes if n.kind == NodeKind.IMPLEMENT.value}
    unchanged = {str(n) for n in receipt.get("no_change_nodes") or []}
    if not integration:
        return _refuse(
            DeliverReason.NOTHING_TO_DELIVER,
            f"run {run_dir.name} recorded no integration commit that passed its barrier and review",
            run_dir,
        )
    if implement_ids and implement_ids <= unchanged:
        return _refuse(
            DeliverReason.NOTHING_TO_DELIVER,
            f"run {run_dir.name} changed nothing: every implement node reported no change",
            run_dir,
        )

    implementer_routes = [r for n in nodes if n.kind == NodeKind.IMPLEMENT.value for r in n.routes]
    implementer_families = tuple(sorted({route_family(r) for r in implementer_routes}))
    openspec = _as_mapping(receipt.get("openspec"))
    change = openspec.get("openspec_change")
    run_id = str(receipt.get("run_id") or run_dir.name)
    return DeliverPlan(
        run_id=run_id,
        goal=str(receipt.get("goal") or ""),
        issue_number=issue,
        base_branch=request.base_branch.strip(),
        head_branch=head_branch_name(issue, request.issue_title),
        integration_commit=integration,
        receipt_path=receipt_path,
        receipt_digest="sha256:" + hashlib.sha256(receipt_bytes).hexdigest(),
        events_digest=str(receipt.get("events_digest") or ""),
        openspec_change=str(change) if change else None,
        nodes=nodes,
        review=ReviewEvidence(
            status=review_status,
            reviewer=str(review.get("reviewer") or ""),
            route_id=reviewer_route,
            blocking=blocking,
            level=review_independence_level(
                _review_level(receipt), reviewer_route, implementer_families
            ),
            implementer_families=implementer_families,
            reviewer_family=route_family(reviewer_route),
            head_sha=integration,
        ),
        repository=request.repository,
    )
