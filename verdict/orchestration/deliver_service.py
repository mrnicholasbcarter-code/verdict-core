"""Single entry point for ``verdict deliver``: gate, render, publish, record.

``deliver_run`` composes the pure eligibility gate (``deliver``), the pure
renderer (``deliver_render``) and the git/``gh`` adapter (``deliver_publish``):

1. a refused run returns a ``REFUSED`` outcome and never reaches the publisher;
2. a run already delivered (a valid ``delivery.json`` that matches this run's id,
   integration commit and digests) returns the recorded PR without any command, so a
   repeated deliver is idempotent; a record for anything else is
   ``delivery_record_mismatch``;
3. ``dry_run`` returns the plan, title and body and runs no command at all;
4. otherwise the publisher runs, and only on success is the delivery record
   (``delivery.json`` plus ``delivery.sha256``) written next to the run's durable
   state. ``events.jsonl`` and ``receipt.json`` are never written.

See the ``verdict-deliver`` OpenSpec change.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.orchestration.ci_repair_evidence import diagnose_red_ci
from verdict.orchestration.contracts import ReviewResult
from verdict.orchestration.deliver import (
    DeliverPlan,
    DeliverReason,
    DeliverRefusal,
    DeliverRequest,
    plan_delivery,
)
from verdict.orchestration.deliver_guard import earlier_push_may_be_live, stops_cleanly_on_sigterm
from verdict.orchestration.deliver_publish import (
    DEFAULT_PUSH_TIMEOUT_S,
    CommandRunner,
    PrSnapshot,
    PublishError,
    PublishResult,
    find_intent_marker_pr,
    read_pr_snapshot,
    run_command,
)
from verdict.orchestration.deliver_publish import check_worktree_at_commit as _check_worktree
from verdict.orchestration.deliver_publish import publish_branch_and_pr as _publish
from verdict.orchestration.deliver_render import describes_run, render_pull_request
from verdict.orchestration.deliver_worktree import (
    DeliveryBusyError,
    DeliveryWorktree,
    ReviewCheckoutError,
    ReviewWorktree,
)
from verdict.orchestration.ready_gate import (
    DEFAULT_CI_DEADLINE_S,
    CrossFamilyReviewer,
    CrossFamilyReviewRequest,
    GateEvidence,
    PrReadyOutcome,
    PrReadyReason,
    collect_pr_ready_evidence,
    run_pr_ready_gate,
)
from verdict.orchestration.receipt import _parse_events_bytes
from verdict.paths import verdict_home
from verdict.repository_identity import OriginResolutionError, resolve_repository, same_repository
from verdict.story_lifecycle.review_coverage import _read_confined_bounded

DELIVERY_FILE = "delivery.json"
DELIVERY_DIGEST_FILE = "delivery.sha256"
DELIVERY_SCHEMA = "verdict.delivery/1"
DEFAULT_READ_RUN_BINDING: Callable[[str], RunBinding | Mapping[str, Any] | None] | None = None
READY_SKIPPED = "skipped"
PENDING_FILE = "delivery-pending.json"
PENDING_SCHEMA = "verdict.delivery-pending/v1"
EVIDENCE_FILE = "delivery-ready-evidence.json"
EVIDENCE_SCHEMA = "verdict.delivery-ready-evidence/v1"
JOURNAL_FILE = "delivery-replace.json"
JOURNAL_SCHEMA = "verdict.delivery-replace/v1"
ADOPTED_READY_REASON = "adopted_ready"
READY_GATE_PENDING_REASON = "ready_gate_pending"
_CHECK_GREEN = frozenset({"success", "neutral", "skipped"})
_REPAIR_FILE = "ci_repair.json"
_REPAIR_SHA_FILE = "ci_repair.sha256"
_PR_URL_RE = re.compile(r"https?://[^/\s]+/[^/\s]+/[^/\s]+/pull/\d+\Z")
_HEX40_RE = re.compile(r"[0-9a-f]{40}\Z")

Clock = Callable[[], datetime]


class DeliverStatus(str, Enum):
    DELIVERED = "delivered"
    ADOPTED_READY = "adopted_ready"
    ALREADY_DELIVERED = "already_delivered"
    DRY_RUN = "dry_run"
    REFUSED = "refused"
    FAILED = "failed"


class DeliverServiceReason(str, Enum):
    """Failure codes owned by the service (gate and publisher codes keep their own)."""

    DELIVERY_RECORD_INVALID = "delivery_record_invalid"
    DELIVERY_RECORD_MISMATCH = "delivery_record_mismatch"
    RECORD_WRITE_FAILED = "record_write_failed"
    READY_UNPROVEN = "ready_unproven"
    PR_NOT_OPEN = "pr_not_open"
    PR_NOT_DRAFT = "pr_not_draft"
    HEAD_MOVED = "head_moved"
    HEAD_NOT_CURRENT = "head_not_current"
    RECORD_INVALID = "record_invalid"
    DELIVERY_INTERNAL_ERROR = "delivery_internal_error"


@dataclass(frozen=True)
class DeliverRunRequest(DeliverRequest):
    """A ``DeliverRequest`` plus how to run it."""

    manual_unbound: bool = False
    dry_run: bool = False
    #: Explicit ``--push-from DIR`` (library ``repo_dir``): push from exactly this directory.
    repo_dir: Path | None = None
    #: Explicit ``--repo DIR``: checkout used to resolve origin identity (default cwd git root).
    repo_root: Path | None = None
    #: Expected intake content digest when known (checked against binding when present).
    content_digest: str | None = None
    #: The commit, receipt digest and events digest VERIFY sealed. Only that run is published.
    sealed_run: tuple[str, str, str] | None = None
    ci_deadline_s: float = DEFAULT_CI_DEADLINE_S
    ci_repair_attempts: int = 2
    run_ready_gate: bool = True
    push_timeout_s: float = DEFAULT_PUSH_TIMEOUT_S


@dataclass(frozen=True)
class RunBinding:
    """Verified run-to-repository binding supplied by the lifecycle port."""

    run_id: str
    repository: str
    issue_number: int
    content_digest: str
    integration_receipt_digest: str = ""


@dataclass(frozen=True)
class DeliveryRecord:
    run_id: str
    issue_number: int
    pr_url: str
    branch: str
    base_branch: str
    integration_commit: str
    receipt_digest: str
    events_digest: str
    delivered_at: str
    created: bool
    ready: bool = False
    ready_reason: str = ""
    review_level: str = ""
    reviewer_route: str = ""
    extra_review_ran: bool = False
    extra_review_route: str = ""
    extra_review_status: str = ""
    extra_review_findings: int = 0
    extra_review_blocking: int = 0
    extra_review_detail: str = ""
    ci_polls: int = 0
    retained_worktrees: tuple[str, ...] = ()
    binding: str = "bound"
    repository: str = ""
    evidence: str = ""
    ready_evidence_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DELIVERY_SCHEMA,
            **(
                {"ready_evidence_digest": self.ready_evidence_digest}
                if self.ready_evidence_digest
                else {}
            ),
            "run_id": self.run_id,
            "issue_number": self.issue_number,
            "pr_url": self.pr_url,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "integration_commit": self.integration_commit,
            "receipt_digest": self.receipt_digest,
            "events_digest": self.events_digest,
            "delivered_at": self.delivered_at,
            "created": self.created,
            "ready": self.ready,
            "ready_reason": self.ready_reason,
            "review_level": self.review_level,
            "reviewer_route": self.reviewer_route,
            "extra_review_ran": self.extra_review_ran,
            "extra_review_route": self.extra_review_route,
            "extra_review_status": self.extra_review_status,
            "extra_review_findings": self.extra_review_findings,
            "extra_review_blocking": self.extra_review_blocking,
            "extra_review_detail": self.extra_review_detail,
            "ci_polls": self.ci_polls,
            "retained_worktrees": list(self.retained_worktrees),
            "binding": self.binding,
            "repository": self.repository,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class DeliverOutcome:
    status: DeliverStatus
    reason: str = ""
    message: str = ""
    run_id: str = ""
    pr_url: str = ""
    branch: str = ""
    base_branch: str = ""
    integration_commit: str = ""
    title: str = ""
    body: str = ""
    delivered_at: str = ""
    created: bool = False
    record_path: Path | None = None
    ready: bool = False
    ready_reason: str = ""
    review_level: str = ""
    reviewer_route: str = ""
    extra_review_ran: bool = False
    extra_review_route: str = ""
    extra_review_status: str = ""
    extra_review_findings: int = 0
    extra_review_blocking: int = 0
    extra_review_detail: str = ""
    ci_polls: int = 0
    retained_worktrees: tuple[str, ...] = ()
    evidence: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {
            DeliverStatus.DELIVERED,
            DeliverStatus.ADOPTED_READY,
            DeliverStatus.ALREADY_DELIVERED,
            DeliverStatus.DRY_RUN,
        }

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form for the CLI."""
        return {
            "status": self.status.value,
            "ok": self.ok,
            "reason": self.reason,
            "message": self.message,
            "run_id": self.run_id,
            "pr_url": self.pr_url,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "integration_commit": self.integration_commit,
            "title": self.title,
            "body": self.body,
            "delivered_at": self.delivered_at,
            "created": self.created,
            "record_path": str(self.record_path) if self.record_path is not None else None,
            "ready": self.ready,
            "ready_reason": self.ready_reason,
            "review_level": self.review_level,
            "reviewer_route": self.reviewer_route,
            "extra_review_ran": self.extra_review_ran,
            "extra_review_route": self.extra_review_route,
            "extra_review_status": self.extra_review_status,
            "extra_review_findings": self.extra_review_findings,
            "extra_review_blocking": self.extra_review_blocking,
            "extra_review_detail": self.extra_review_detail,
            "ci_polls": self.ci_polls,
            "retained_worktrees": list(self.retained_worktrees),
            "evidence": self.evidence,
        }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(clock: Clock) -> str:
    moment = clock()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
        _fsync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def _unlink_fsynced(path: Path) -> None:
    path.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _prior_pair_digest(run_dir: Path) -> str | None:
    jp, sp = run_dir / DELIVERY_FILE, run_dir / DELIVERY_DIGEST_FILE
    has_json, has_sha = jp.exists(), sp.exists()
    if not has_json and not has_sha:
        return None
    if not has_json or not has_sha:
        raise ValueError("unverified prior delivery pair")
    jb = jp.read_bytes()
    digest = _digest(jb)
    if sp.read_text(encoding="utf-8").strip() != digest:
        raise ValueError("delivery.json does not match delivery.sha256")
    return digest


def write_delivery_record(run_dir: Path, record: DeliveryRecord) -> Path:
    """Journal-bound final replacement: journal -> delivery.sha256 -> delivery.json.

    Writes ``delivery-replace.json`` atomically first so an interrupted replacement
    is reconciled on the next entry under the run lock, replaces the digest first
    and JSON last (durable JSON rename commits), verifies the committed pair and
    only then removes the journal.
    """
    data = (json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    next_digest = _digest(data)
    prior_digest = _prior_pair_digest(run_dir)
    journal = {
        "schema": JOURNAL_SCHEMA,
        "run_id": record.run_id,
        "issue_number": record.issue_number,
        "prior_digest": prior_digest,
        "next_digest": next_digest,
    }
    journal_path = run_dir / JOURNAL_FILE
    _atomic_write(journal_path, (json.dumps(journal, sort_keys=True) + "\n").encode("utf-8"))
    _atomic_write(run_dir / DELIVERY_DIGEST_FILE, (next_digest + "\n").encode("utf-8"))
    path = run_dir / DELIVERY_FILE
    _atomic_write(path, data)
    # Verify the committed pair durably on disk before removing the journal.
    if _digest(path.read_bytes()) != next_digest:
        raise OSError("delivery pair verification failed after commit")
    if (run_dir / DELIVERY_DIGEST_FILE).read_text(encoding="utf-8").strip() != next_digest:
        raise OSError("delivery digest verification failed after commit")
    with contextlib.suppress(OSError):
        _unlink_fsynced(journal_path)
    return path


def _reconcile_delivery_journal(run_dir: Path, run_id: str, issue_number: int) -> None:
    """Reconcile a valid bound journal on entry under the lock; never authorize READY."""
    journal_path = run_dir / JOURNAL_FILE
    if not journal_path.exists():
        return
    raw = json.loads(journal_path.read_text(encoding="utf-8"))
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != JOURNAL_SCHEMA
        or raw.get("run_id") != run_id
        or raw.get("issue_number") != issue_number
    ):
        raise ValueError("delivery journal identity mismatch")
    prior_digest = raw.get("prior_digest")
    next_digest = raw.get("next_digest")
    if prior_digest is not None and (
        not isinstance(prior_digest, str) or not prior_digest.startswith("sha256:")
    ):
        raise ValueError("delivery journal malformed prior digest")
    if not isinstance(next_digest, str) or not next_digest.startswith("sha256:"):
        raise ValueError("delivery journal malformed next digest")

    jp, sp = run_dir / DELIVERY_FILE, run_dir / DELIVERY_DIGEST_FILE
    json_bytes = jp.read_bytes() if jp.exists() else None
    sha_text = sp.read_text(encoding="utf-8").strip() if sp.exists() else None
    json_digest = _digest(json_bytes) if json_bytes is not None else None

    if json_digest == prior_digest:
        # Uncommitted (or interrupted prior): keep/restore prior digest sidecar and prior JSON.
        if sha_text == next_digest and sha_text != prior_digest:
            if prior_digest is None:
                _unlink_fsynced(sp)
            else:
                _atomic_write(sp, (prior_digest + "\n").encode("utf-8"))
        elif sha_text != prior_digest:
            raise ValueError("unreachable delivery digest combination")
        _unlink_fsynced(journal_path)
        return

    if json_digest == next_digest and sha_text == next_digest and json_bytes is not None:
        record = read_delivery_record(run_dir)
        if (
            record is not None
            and record.run_id == run_id
            and record.issue_number == issue_number
            and sha_text == _digest(json_bytes)
        ):
            _unlink_fsynced(journal_path)
            return
    raise ValueError("unreachable delivery replacement combination")


def read_delivery_record(run_dir: Path) -> DeliveryRecord | None:
    """Return the verified record, ``None`` when absent. Raises ``ValueError`` if invalid."""
    path = run_dir / DELIVERY_FILE
    if not path.exists():
        return None
    try:
        data = path.read_bytes()
        expected = (run_dir / DELIVERY_DIGEST_FILE).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read delivery record: {exc}") from exc
    if expected != _digest(data):
        raise ValueError(f"{DELIVERY_FILE} does not match {DELIVERY_DIGEST_FILE}")
    try:
        raw: Any = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"{DELIVERY_FILE} is not valid JSON: {exc}") from exc
    if not isinstance(raw, Mapping) or raw.get("schema") != DELIVERY_SCHEMA:
        raise ValueError(f"{DELIVERY_FILE} has an unknown schema")
    issue = raw.get("issue_number")
    url = raw.get("pr_url")
    if isinstance(issue, bool) or not isinstance(issue, int) or not isinstance(url, str) or not url:
        raise ValueError(f"{DELIVERY_FILE} is missing the PR url or issue number")
    return DeliveryRecord(
        run_id=str(raw.get("run_id") or ""),
        issue_number=issue,
        pr_url=url,
        branch=str(raw.get("branch") or ""),
        base_branch=str(raw.get("base_branch") or ""),
        integration_commit=str(raw.get("integration_commit") or ""),
        receipt_digest=str(raw.get("receipt_digest") or ""),
        events_digest=str(raw.get("events_digest") or ""),
        delivered_at=str(raw.get("delivered_at") or ""),
        created=bool(raw.get("created")),
        ready=raw.get("ready") is True,
        ready_reason=str(raw.get("ready_reason") or ""),
        review_level=str(raw.get("review_level") or ""),
        reviewer_route=str(raw.get("reviewer_route") or ""),
        extra_review_ran=raw.get("extra_review_ran") is True,
        extra_review_route=str(raw.get("extra_review_route") or ""),
        extra_review_status=str(raw.get("extra_review_status") or ""),
        extra_review_findings=_count(raw.get("extra_review_findings")),
        extra_review_blocking=_count(raw.get("extra_review_blocking")),
        extra_review_detail=str(raw.get("extra_review_detail") or ""),
        ci_polls=_count(raw.get("ci_polls")),
        retained_worktrees=tuple(
            str(item) for item in raw.get("retained_worktrees", []) if isinstance(item, str)
        )
        if isinstance(raw.get("retained_worktrees", []), list)
        else (),
        binding=str(raw.get("binding") or "bound"),
        repository=str(raw.get("repository") or ""),
        evidence=str(raw.get("evidence") or ""),
        ready_evidence_digest=str(raw.get("ready_evidence_digest") or ""),
    )


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _outcome(plan: DeliverPlan, status: DeliverStatus, **fields: Any) -> DeliverOutcome:
    """Build an outcome carrying the plan's identity; ``fields`` override and extend it."""
    base: dict[str, Any] = {
        "run_id": plan.run_id,
        "branch": plan.head_branch,
        "base_branch": plan.base_branch,
        "integration_commit": plan.integration_commit,
    }
    return DeliverOutcome(status=status, **{**base, **fields})


def _refused(refusal: DeliverRefusal) -> DeliverOutcome:
    return DeliverOutcome(
        status=DeliverStatus.REFUSED, reason=refusal.code.value, message=refusal.message
    )


def _record_mismatches(
    record: DeliveryRecord, plan: DeliverPlan, expected_repository: str | None = None
) -> list[str]:
    """Identity fields where a stored record differs from the current run (repo case-insensitive)."""
    pairs: tuple[tuple[str, object, object], ...] = (
        ("issue_number", record.issue_number, plan.issue_number),
        ("run_id", record.run_id, plan.run_id),
        ("integration_commit", record.integration_commit, plan.integration_commit),
        ("receipt_digest", record.receipt_digest, plan.receipt_digest),
        ("events_digest", record.events_digest, plan.events_digest),
    )
    out = [name for name, stored, current in pairs if stored != current]
    want_repo = expected_repository or plan.repository
    if record.repository and want_repo and not same_repository(record.repository, want_repo):
        out.append("repository")
    return out


def _push_timeout_s(request: DeliverRunRequest | DeliverRequest) -> float | None:
    """The request's push timeout in seconds; ``None`` when it is not finite and positive."""
    try:
        seconds = float(getattr(request, "push_timeout_s", DEFAULT_PUSH_TIMEOUT_S))
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


class _IsolationRefusalError(ValueError):
    """Typed isolation refusal carrying a fixed reason code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def _home_in_checkout(home: Path, repo_root: Path) -> bool:
    if _within(home, repo_root) or _within(repo_root, home):
        return True
    listing = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode != 0:
        return True
    for line in listing.stdout.splitlines():
        if line.startswith("worktree "):
            wt = Path(line.removeprefix("worktree ")).resolve()
            if _within(home, wt):
                return True
    return False


def _validate_push_from(raw: Path, origin_root: Path) -> Path:
    expanded = raw.expanduser()
    resolved = expanded.resolve()
    if expanded.is_symlink():
        raise _IsolationRefusalError("push_worktree_not_isolated")
    if _within(resolved, origin_root) or _within(resolved, Path.cwd().resolve()):
        raise _IsolationRefusalError("push_worktree_not_isolated")
    if not resolved.is_dir():
        raise _IsolationRefusalError("push_worktree_not_isolated")
    return resolved


def _expected_run_digest(run_dir: Path, request: DeliverRunRequest | DeliverRequest) -> str | None:
    req_digest = getattr(request, "content_digest", None)
    if isinstance(req_digest, str) and req_digest:
        return req_digest
    for name in ("graph.json", "receipt.json"):
        try:
            data = json.loads((run_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            val = data.get("content_digest")
            if isinstance(val, str) and val:
                return val
    return None


def _attach_retained(outcome: DeliverOutcome, retained: tuple[str, ...]) -> DeliverOutcome:
    merged = list(dict.fromkeys([*outcome.retained_worktrees, *retained]))
    if not merged:
        return outcome
    existing_lines = set(outcome.message.splitlines())
    additions = [
        f"- {path}: git worktree remove --force {path}"
        for path in merged
        if f"- {path}: git worktree remove --force {path}" not in existing_lines
    ]
    lines = list(outcome.message.splitlines())
    if additions:
        lines.append(
            "retained worktrees (left in place; remove manually after checking quiescence):"
        )
        lines.extend(additions)
    return dataclasses.replace(
        outcome, message="\n".join(line for line in lines if line), retained_worktrees=tuple(merged)
    )


def _pr_number_from_url(url: str) -> int:
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    if not tail.isdigit():
        return 0
    n = int(tail)
    return n if n > 0 else 0


def _same_repo_safe(a: str, b: str) -> bool:
    try:
        return bool(same_repository(a, b))
    except (ValueError, OSError):
        return False


@dataclass(frozen=True)
class _DeliveryPending:
    run_id: str
    issue_number: int
    repository: str
    pr_url: str
    branch: str
    base_branch: str
    integration_commit: str
    receipt_digest: str
    events_digest: str
    head_sha: str
    created: bool
    created_at: str
    reason: str = READY_GATE_PENDING_REASON

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PENDING_SCHEMA,
            "run_id": self.run_id,
            "issue_number": self.issue_number,
            "repository": self.repository,
            "pr_url": self.pr_url,
            "branch": self.branch,
            "base_branch": self.base_branch,
            "integration_commit": self.integration_commit,
            "receipt_digest": self.receipt_digest,
            "events_digest": self.events_digest,
            "head_sha": self.head_sha,
            "ready": False,
            "reason": self.reason,
            "created": self.created,
            "created_at": self.created_at,
        }


def _write_delivery_pending(run_dir: Path, pending: _DeliveryPending) -> Path:
    data = (json.dumps(pending.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    path = run_dir / PENDING_FILE
    _atomic_write(path, data)
    return path


def _read_delivery_pending(run_dir: Path) -> _DeliveryPending | None:
    path = run_dir / PENDING_FILE
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("delivery-pending.json is not readable JSON") from exc
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != PENDING_SCHEMA
        or raw.get("ready") is not False
    ):
        raise ValueError("delivery-pending.json has invalid schema or ready flag")

    def _str_field(name: str) -> str:
        v = raw.get(name)
        if not isinstance(v, str) or not v:
            raise ValueError(f"delivery-pending.json missing {name}")
        return v

    issue = raw.get("issue_number")
    if isinstance(issue, bool) or not isinstance(issue, int) or issue < 1:
        raise ValueError("delivery-pending.json invalid issue_number")
    created = raw.get("created")
    if not isinstance(created, bool):
        raise ValueError("delivery-pending.json invalid created")
    reason = raw.get("reason")
    if reason != READY_GATE_PENDING_REASON:
        raise ValueError("delivery-pending.json invalid reason")
    created_at = raw.get("created_at")
    if not isinstance(created_at, str):
        raise ValueError("delivery-pending.json invalid created_at")
    head_sha = _str_field("head_sha").lower()
    if not _HEX40_RE.fullmatch(head_sha):
        raise ValueError("delivery-pending.json invalid head_sha")
    return _DeliveryPending(
        run_id=_str_field("run_id"),
        issue_number=issue,
        repository=_str_field("repository"),
        pr_url=_str_field("pr_url"),
        branch=_str_field("branch"),
        base_branch=_str_field("base_branch"),
        integration_commit=_str_field("integration_commit"),
        receipt_digest=_str_field("receipt_digest"),
        events_digest=_str_field("events_digest"),
        head_sha=head_sha,
        created=created,
        created_at=created_at,
        reason=reason,
    )


def _pending_mismatches(
    pending: _DeliveryPending, plan: DeliverPlan, origin_repo: str
) -> list[str]:
    pairs: tuple[tuple[str, object, object], ...] = (
        ("run_id", pending.run_id, plan.run_id),
        ("issue_number", pending.issue_number, plan.issue_number),
        ("branch", pending.branch, plan.head_branch),
        ("base_branch", pending.base_branch, plan.base_branch),
        ("integration_commit", pending.integration_commit, plan.integration_commit),
        ("receipt_digest", pending.receipt_digest, plan.receipt_digest),
        ("events_digest", pending.events_digest, plan.events_digest),
    )
    out = [name for name, stored, current in pairs if stored != current]
    if not _same_repo_safe(pending.repository, origin_repo):
        out.append("repository")
    if not _PR_URL_RE.fullmatch(pending.pr_url) or _pr_number_from_url(pending.pr_url) <= 0:
        out.append("pr_url")
    return out


@dataclass(frozen=True)
class _DeliveryEvidence:
    repository: str
    pr_url: str
    head_sha: str
    reviewer_route: str
    reviewer_family: str
    review_status: str
    review_digest: str
    checks: tuple[dict[str, str], ...]
    collected_at: str
    ci_polls: int
    producer_families: tuple[str, ...] | None = None
    fixer_families: tuple[str, ...] | None = None
    review_fields: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVIDENCE_SCHEMA,
            **self.review_fields,
            "repository": self.repository,
            "pr_url": self.pr_url,
            "head_sha": self.head_sha,
            "reviewer_route": self.reviewer_route,
            "reviewer_family": self.reviewer_family,
            "review_status": self.review_status,
            "review_digest": self.review_digest,
            "checks": [dict(item) for item in self.checks],
            "collected_at": self.collected_at,
            "ci_polls": self.ci_polls,
            "producer_families": (
                list(self.producer_families) if self.producer_families is not None else None
            ),
            "fixer_families": list(self.fixer_families)
            if self.fixer_families is not None
            else None,
        }


def _bind_review(
    run_dir: Path, plan: DeliverPlan, ev: _DeliveryEvidence, extra: ReviewResult | None
) -> _DeliveryEvidence:
    """Recover the successful OCR attempt, not the ready gate's summary hash."""
    attempts: tuple[Mapping[str, object], ...]
    ref: object
    summary_fields: dict[str, Any] = {}
    if extra is not None:
        attempts = extra.attempts
        ref = extra.raw_ref
        directory = "deliver-review"
    else:
        data = _read_confined_bounded(run_dir, "events.jsonl")
        if not data or _digest(data) != plan.events_digest:
            return ev
        try:
            events = _parse_events_bytes(data, run_dir / "events.jsonl")
        except (ValueError, TypeError, AttributeError, RecursionError):
            return ev
        review = next((e.data for e in reversed(events) if e.type == "review"), {})
        if review.get("status") != "PASS" or review.get("route_id") != ev.reviewer_route:
            return ev
        summary_fields = {
            "findings_lost": review.get("findings_lost"),
            "unresolved_findings": review.get("findings"),
        }
        ref = review.get("raw_ref")
        directory = "review"
        attempts = tuple(e.data for e in events if e.type == "review_attempt")
    attempt = next((a for a in reversed(attempts) if a.get("status") == "PASS"), {})
    relative = f"{directory}/ocr-raw.json"
    if (
        not isinstance(ref, str)
        or ref != attempt.get("raw_ref")
        # The reviewer records a resolved path, so a symlinked runs directory needs both forms.
        or ref
        not in {
            relative,
            str(run_dir / relative),
            str(run_dir.absolute() / relative),
            str(run_dir.resolve() / relative),
        }
        or attempt.get("route_id") != ev.reviewer_route
        or attempt.get("head_at_start") != ev.head_sha
        or attempt.get("head_at_end") != ev.head_sha
    ):
        return ev
    raw = _read_confined_bounded(run_dir, relative)
    if not raw or _digest(raw) != attempt.get("review_digest"):
        return ev
    fields = {
        **ev.review_fields,
        "head_at_start": attempt.get("head_at_start"),
        "head_at_end": attempt.get("head_at_end"),
        "diff_digest": attempt.get("diff_digest"),
        "findings_lost": (
            attempt["findings_lost"]
            if "findings_lost" in attempt
            else summary_fields.get("findings_lost")
        ),
        "unresolved_findings": (
            attempt["unresolved_findings"]
            if "unresolved_findings" in attempt
            else summary_fields.get("unresolved_findings")
        ),
    }
    return dataclasses.replace(
        ev, review_digest=_digest(raw), review_fields={**fields, "raw_ref": relative}
    )


def _write_delivery_evidence(run_dir: Path, evidence: _DeliveryEvidence) -> Path:
    data = (json.dumps(evidence.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    path = run_dir / EVIDENCE_FILE
    _atomic_write(path, data)
    return path


def _read_delivery_evidence(run_dir: Path) -> _DeliveryEvidence | None:
    path = run_dir / EVIDENCE_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = _read_confined_bounded(run_dir, EVIDENCE_FILE)
        if data is None:
            raise ValueError("unsafe evidence")
        raw = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError("delivery-ready-evidence.json unreadable") from exc
    if not isinstance(raw, dict) or raw.get("schema") != EVIDENCE_SCHEMA:
        raise ValueError("delivery-ready-evidence.json bad schema")

    def _s(name: str) -> str:
        v = raw.get(name)
        if not isinstance(v, str):
            raise ValueError(f"evidence missing {name}")
        return v

    head_sha = _s("head_sha").lower()
    if not _HEX40_RE.fullmatch(head_sha):
        raise ValueError("evidence bad head_sha")
    polls = raw.get("ci_polls")
    if isinstance(polls, bool) or not isinstance(polls, int) or polls < 0:
        raise ValueError("evidence bad ci_polls")
    checks_raw = raw.get("checks")
    if not isinstance(checks_raw, list):
        raise ValueError("evidence checks must be a list")
    checks: list[dict[str, str]] = []
    for item in checks_raw:
        if not isinstance(item, dict):
            raise ValueError("evidence check entry must be object")
        name, st, conc = item.get("name"), item.get("status"), item.get("conclusion")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(st, str)
            or not isinstance(conc, str)
        ):
            raise ValueError("evidence check fields malformed")
        checks.append({"name": name, "status": st, "conclusion": conc})
    values = {
        name: _s(name)
        for name in (
            "repository",
            "pr_url",
            "reviewer_route",
            "reviewer_family",
            "review_status",
            "review_digest",
            "collected_at",
        )
    }
    if not values["reviewer_family"].strip() or not values["collected_at"].strip():
        raise ValueError("evidence reviewer family and collected_at must be non-empty")
    if not checks or any(c["status"] != "completed" for c in checks):
        raise ValueError("evidence checks incomplete")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", values["review_digest"]):
        raise ValueError("evidence bad review_digest")
    return _DeliveryEvidence(
        repository=values["repository"],
        pr_url=values["pr_url"],
        head_sha=head_sha,
        reviewer_route=values["reviewer_route"],
        reviewer_family=values["reviewer_family"],
        review_status=values["review_status"],
        review_digest=values["review_digest"],
        checks=tuple(checks),
        collected_at=values["collected_at"],
        ci_polls=polls,
        producer_families=(
            tuple(raw["producer_families"])
            if isinstance(raw.get("producer_families"), list)
            and all(isinstance(item, str) for item in raw["producer_families"])
            else None
        ),
        fixer_families=(
            tuple(raw["fixer_families"])
            if isinstance(raw.get("fixer_families"), list)
            and all(isinstance(item, str) for item in raw["fixer_families"])
            else None
        ),
        review_fields={
            k: raw[k]
            for k in (
                "raw_ref",
                "head_at_start",
                "head_at_end",
                "diff_digest",
                "findings_lost",
                "unresolved_findings",
            )
            if k in raw
        },
    )


def read_ready_evidence(run_dir: Path) -> dict[str, Any] | None:
    """Return persisted exact-head ready evidence, or ``None`` when the file is absent."""
    evidence = _read_delivery_evidence(run_dir)
    return None if evidence is None else evidence.to_dict()


def ready_evidence_matches(run_dir: Path, *, repository: str, pr_url: str, head_sha: str) -> bool:
    """True only when persisted evidence binds this repository, pull request and head."""
    try:
        evidence = _read_delivery_evidence(run_dir)
    except ValueError:
        return False
    return _evidence_valid_for(evidence, repository=repository, pr_url=pr_url, head_sha=head_sha)


def _evidence_valid_for(
    ev: _DeliveryEvidence | None, *, repository: str, pr_url: str, head_sha: str
) -> bool:
    if ev is None:
        return False
    return (
        _same_repo_safe(ev.repository, repository)
        and ev.pr_url == pr_url
        and bool(_PR_URL_RE.fullmatch(ev.pr_url))
        and ev.head_sha == head_sha.lower()
        and ev.review_status == "PASS"
        and bool(ev.reviewer_route.strip())
        and bool(ev.reviewer_family.strip())
        and bool(ev.collected_at.strip())
        and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", ev.review_digest))
        and bool(ev.checks)
        and all(
            bool(c.get("name", "").strip())
            and c.get("status") == "completed"
            and c.get("conclusion") in _CHECK_GREEN
            for c in ev.checks
        )
    )


def _remove_transients(run_dir: Path) -> None:
    record = read_delivery_record(run_dir)
    names = (
        (PENDING_FILE,)
        if record and record.ready_evidence_digest
        else (PENDING_FILE, EVIDENCE_FILE)
    )
    for name in names:
        with contextlib.suppress(OSError):
            _unlink_fsynced(run_dir / name)


@dataclass(frozen=True)
class _RepairLineage:
    current_head: str
    recorded_heads: frozenset[str]


def _read_repair_lineage(run_dir: Path, integration_commit: str) -> _RepairLineage | None:
    path = run_dir / _REPAIR_FILE
    digest_path = run_dir / _REPAIR_SHA_FILE
    if not path.exists() and not digest_path.exists():
        return None
    try:
        raw_bytes = path.read_bytes()
        digest_text = digest_path.read_text(encoding="utf-8").strip()
        if digest_text != _digest(raw_bytes):
            raise ValueError("record_invalid")
        parsed = json.loads(raw_bytes)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("record_invalid") from exc
    if not isinstance(parsed, dict):
        raise ValueError("record_invalid")
    records = parsed.get("records")
    if records is None:
        records = parsed.get("lineage")
    if not isinstance(records, list) or not records:
        raise ValueError("record_invalid")

    allowed_origins = {"delivery", "loop_fix", "pipeline_autofix"}
    allowed_states = {"intended", "pushed", "observed", "superseded", "abandoned"}
    cur = integration_commit.lower()
    chain_tip = cur
    current_head = cur
    current_origin = "delivery"
    current_tip_proven = False
    all_heads: set[str] = {cur}

    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise ValueError("record_invalid")
        head = str(rec.get("head") or "").lower()
        parent_raw = rec.get("parent")
        parent = str(parent_raw).lower() if isinstance(parent_raw, str) else ""
        origin = rec.get("origin")
        state = rec.get("state")
        attempt = rec.get("attempt")
        tree = rec.get("tree_digest")
        if not _HEX40_RE.fullmatch(head):
            raise ValueError("record_invalid")
        if not isinstance(origin, str) or origin not in allowed_origins:
            raise ValueError("record_invalid")
        if not isinstance(state, str) or state not in allowed_states:
            raise ValueError("record_invalid")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
            raise ValueError("record_invalid")
        if not isinstance(tree, str):
            raise ValueError("record_invalid")
        if head in all_heads and not (index == 0 and origin == "delivery" and head == cur):
            raise ValueError("record_invalid")
        all_heads.add(head)
        if index == 0 and origin == "delivery" and head == cur:
            # Initial H0 record naming the delivery's own pushed head.
            current_origin = origin
            if state in ("pushed", "observed"):
                current_head = head
                current_tip_proven = True
            continue
        if not _HEX40_RE.fullmatch(parent) or parent != chain_tip:
            raise ValueError("record_invalid")
        if state in ("superseded", "pushed", "observed"):
            chain_tip = head
            if state in ("pushed", "observed"):
                current_head = head
                current_origin = origin
                current_tip_proven = True

    if not current_tip_proven or chain_tip != current_head or current_origin == "pipeline_autofix":
        raise ValueError("record_invalid")
    return _RepairLineage(current_head=current_head, recorded_heads=frozenset(all_heads))


def _row2_identity_reason(
    snapshot: PrSnapshot | None,
    *,
    plan: DeliverPlan,
    origin_repo: str,
    pending: _DeliveryPending | None,
    correlation_ok: bool,
    run_dir: Path,
) -> tuple[str, _RepairLineage | None]:
    """Decision-table row 2 ordered identity checks; (reason_code, lineage) with '' = pass."""
    # 1. PR open.
    if snapshot is None or snapshot.state != "OPEN":
        return DeliverServiceReason.PR_NOT_OPEN.value, None
    # 2. Base/head repository and base/head branch match run; unverifiable fields -> pr_not_draft.
    if (
        snapshot.is_draft is None
        or snapshot.number <= 0
        or not _PR_URL_RE.fullmatch(snapshot.url)
        or not snapshot.base_repo
        or not snapshot.head_repo
        or not _same_repo_safe(snapshot.base_repo, origin_repo)
        or not _same_repo_safe(snapshot.head_repo, origin_repo)
        or snapshot.base_branch != plan.base_branch
        or snapshot.head_branch != plan.head_branch
    ):
        return DeliverServiceReason.PR_NOT_DRAFT.value, None
    if pending is not None and (
        snapshot.url != pending.pr_url
        or snapshot.number != _pr_number_from_url(pending.pr_url)
        or pending.pr_url != snapshot.url
    ):
        return DeliverServiceReason.PR_NOT_DRAFT.value, None
    # 3. Accepted head (repair lineage only after repository and branch validation).
    try:
        lineage = _read_repair_lineage(run_dir, plan.integration_commit)
    except (ValueError, OSError):
        return DeliverServiceReason.RECORD_INVALID.value, None
    head = snapshot.head_sha.lower()
    if lineage is None:
        if head != plan.integration_commit.lower():
            return DeliverServiceReason.HEAD_MOVED.value, None
    elif head != lineage.current_head:
        code = (
            DeliverServiceReason.HEAD_NOT_CURRENT.value
            if head in lineage.recorded_heads
            else DeliverServiceReason.HEAD_MOVED.value
        )
        return code, lineage
    # 4. Matching pending PR or original intent marker (or verified non-ready final identity).
    if not correlation_ok:
        return DeliverServiceReason.PR_NOT_DRAFT.value, lineage
    return "", lineage


def _shows_sealed_run(
    snap: PrSnapshot,
    plan: DeliverPlan,
    *,
    pr_url: str,
    head_sha: str,
    origin_repo: str,
    run_dir: Path,
) -> bool:
    """True for the open pull request of this run, on its sealed or current repair head."""
    reason, _lineage = _row2_identity_reason(
        snap,
        plan=plan,
        origin_repo=origin_repo,
        pending=None,
        correlation_ok=snap.url == pr_url,
        run_dir=run_dir,
    )
    return (
        not reason and snap.head_sha.lower() == head_sha.lower() and describes_run(snap.body, plan)
    )


def _ready_head_proven(run_dir: Path, record: DeliveryRecord, head: str, repository: str) -> bool:
    """True when ``head`` is the one this ready record covers, not only the current repair head."""
    if not record.ready_evidence_digest:
        return head.lower() == record.integration_commit.lower()
    try:
        ev = _read_delivery_evidence(run_dir)
    except (ValueError, OSError):
        return False
    return (
        ev is not None
        and _digest(json.dumps(ev.to_dict(), sort_keys=True).encode())
        == record.ready_evidence_digest
        and _evidence_valid_for(ev, repository=repository, pr_url=record.pr_url, head_sha=head)
    )


def _record_shown_live(
    run_dir: Path, record: DeliveryRecord, plan: DeliverPlan, live: PrSnapshot | None, repo: str
) -> bool:
    """True when ``live`` is the recorded pull request, still showing the sealed run."""
    # A record that is not ready describes the draft that failed its checks.
    return (
        live is not None
        and live.is_draft is (not record.ready)
        and _shows_sealed_run(
            live,
            plan,
            pr_url=record.pr_url,
            head_sha=live.head_sha,
            origin_repo=repo,
            run_dir=run_dir,
        )
        and (not record.ready or _ready_head_proven(run_dir, record, live.head_sha, repo))
    )


def delivery_shown_live(
    request: DeliverRunRequest, *, runner: CommandRunner | None = None
) -> DeliveryRecord | None:
    """The delivery record, if GitHub shows its pull request as recorded. Changes nothing."""
    run_dir = Path(request.run_dir)
    plan = plan_delivery(request)
    if (
        not isinstance(plan, DeliverPlan)
        or (plan.integration_commit, plan.receipt_digest, plan.events_digest) != request.sealed_run
    ):
        return None
    identity = resolve_repository(Path(request.repo_root or Path.cwd()).expanduser())
    record = read_delivery_record(run_dir)
    if (
        record is None
        or not _same_repo_safe(request.repository or "", identity.repository)
        or _record_mismatches(record, plan, identity.repository)
    ):
        return None
    live = read_pr_snapshot(
        runner or run_command, record.pr_url, repository=identity.repository, cwd=identity.root
    )
    return record if _record_shown_live(run_dir, record, plan, live, identity.repository) else None


def _readback_confirms_ready(
    snap: PrSnapshot | None, *, plan: DeliverPlan, pr_url: str, head_sha: str, origin_repo: str
) -> bool:
    if snap is None:
        return False
    return (
        snap.state == "OPEN"
        and snap.is_draft is False
        and snap.url == pr_url
        and bool(_PR_URL_RE.fullmatch(snap.url))
        and snap.head_sha.lower() == head_sha.lower()
        and snap.base_branch == plan.base_branch
        and snap.head_branch == plan.head_branch
        and bool(snap.base_repo and snap.head_repo)
        and _same_repo_safe(snap.base_repo, origin_repo)
        and _same_repo_safe(snap.head_repo, origin_repo)
    )


def revalidate_head(
    plan: DeliverPlan,
    *,
    pr_url: str,
    head_sha: str,
    origin_root: Path,
    home: Path,
    repository: str,
    repository_key: str,
    reviewer: CrossFamilyReviewer | None,
    runner: CommandRunner | None = None,
    deadline_s: float = DEFAULT_CI_DEADLINE_S,
    holder_scan: Callable[[Path], bool] | None = None,
) -> tuple[GateEvidence, tuple[str, ...]]:
    """Re-run review (in a detached review worktree at ``head_sha``) and checks on exact head.

    When ``head_sha`` cannot be fetched and checked out exactly, returns a
    ``head_moved`` failure before running any review or collecting any checks.
    Never calls ``gh pr ready`` and never modifies the pull request.
    """
    active_runner = runner or run_command
    sha = head_sha.strip().lower()
    if not _HEX40_RE.fullmatch(sha):
        return (
            GateEvidence(
                passed=False,
                reason=PrReadyReason.HEAD_MOVED,
                message="accepted head sha is malformed",
                review_level=plan.review.level,
                head_sha=sha,
            ),
            (),
        )
    review_wt = ReviewWorktree(
        origin_root,
        home,
        plan.run_id,
        sha,
        runner=active_runner,
        repository_key=repository_key,
        holder_scan=holder_scan,
    )
    ev: GateEvidence | None = None
    try:
        with review_wt as wt_path:

            def scoped(request: CrossFamilyReviewRequest) -> ReviewResult:
                assert reviewer is not None
                return reviewer(dataclasses.replace(request, repo=wt_path))

            ev = collect_pr_ready_evidence(
                plan,
                pr_ref=pr_url,
                head_sha=sha,
                reviewer=scoped if reviewer is not None else None,
                runner=active_runner,
                cwd=origin_root,
                repository=repository,
                deadline_s=deadline_s,
                force_review=True,
            )
    except ReviewCheckoutError:
        ev = GateEvidence(
            passed=False,
            reason=PrReadyReason.HEAD_MOVED,
            message="accepted head could not be fetched and checked out exactly",
            review_level=plan.review.level,
            head_sha=sha,
        )
    assert ev is not None
    retained = tuple(dict.fromkeys(str(r.worktree_path) for r in review_wt.retained))
    return ev, retained


def _ready_fields_from_evidence(
    plan: DeliverPlan, ev: GateEvidence, *, ready: bool, ready_reason: str, evidence_mode: str = ""
) -> dict[str, Any]:
    summary = ev.extra_review
    return {
        "ready": ready,
        "ready_reason": ready_reason,
        "review_level": plan.review.level,
        "reviewer_route": plan.review.route_id,
        "extra_review_ran": ev.review_ran,
        "extra_review_route": summary.route_id if summary is not None else "",
        "extra_review_status": summary.status if summary is not None else "",
        "extra_review_findings": summary.findings if summary is not None else 0,
        "extra_review_blocking": summary.blocking if summary is not None else 0,
        "extra_review_detail": summary.detail if summary is not None else "",
        "ci_polls": ev.polls,
        "evidence": evidence_mode,
    }


def _write_final_or_outcome(
    run_dir: Path,
    plan: DeliverPlan,
    record: DeliveryRecord,
    *,
    ready_fields: dict[str, Any],
    retained: tuple[str, ...],
    title: str,
    body: str,
    success_status: DeliverStatus,
    success_message: str,
) -> DeliverOutcome:
    record = dataclasses.replace(record, retained_worktrees=retained)
    try:
        if record.ready:
            persisted = _read_delivery_evidence(run_dir)
            if persisted and persisted.review_fields:
                record = dataclasses.replace(
                    record,
                    ready_evidence_digest=_digest(
                        json.dumps(persisted.to_dict(), sort_keys=True).encode()
                    ),
                )
        record_path = write_delivery_record(run_dir, record)
    except OSError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message=f"pull request {record.pr_url} exists but the delivery record failed",
                pr_url=record.pr_url,
                title=title,
                body=body,
                created=record.created,
                branch=record.branch,
                delivered_at=record.delivered_at,
                **ready_fields,
            ),
            retained,
        )
    except ValueError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.DELIVERY_RECORD_INVALID.value,
                message="prior delivery pair is not trustworthy",
                pr_url=record.pr_url,
                title=title,
                body=body,
                created=record.created,
                branch=record.branch,
            ),
            retained,
        )
    return _attach_retained(
        _outcome(
            plan,
            success_status,
            message=success_message,
            pr_url=record.pr_url,
            title=title,
            body=body,
            delivered_at=record.delivered_at,
            created=record.created,
            record_path=record_path,
            branch=record.branch,
            **ready_fields,
        ),
        retained,
    )


def _ready_fields_from_pr(
    plan: DeliverPlan,
    gate: PrReadyOutcome,
    *,
    ready: bool,
    ready_reason: str,
    evidence_mode: str = "",
) -> dict[str, Any]:
    summary = gate.extra_review
    return {
        "ready": ready,
        "ready_reason": ready_reason,
        "review_level": plan.review.level,
        "reviewer_route": plan.review.route_id,
        "extra_review_ran": gate.review_ran,
        "extra_review_route": summary.route_id if summary is not None else "",
        "extra_review_status": summary.status if summary is not None else "",
        "extra_review_findings": summary.findings if summary is not None else 0,
        "extra_review_blocking": summary.blocking if summary is not None else 0,
        "extra_review_detail": summary.detail if summary is not None else "",
        "ci_polls": gate.polls,
        "evidence": evidence_mode,
    }


def _gate_and_mark_draft(
    plan: DeliverPlan,
    request: DeliverRunRequest | DeliverRequest,
    *,
    pr_url: str,
    branch: str,
    head_sha: str,
    created_flag: bool,
    binding_status: str,
    origin_root: Path,
    home: Path,
    origin_repo: str,
    identity_key: str,
    reviewer: CrossFamilyReviewer | None,
    active_runner: CommandRunner,
    deadline_s: float,
    clock: Clock | None,
    holder_scan: Callable[[Path], bool] | None,
    run_gate: bool,
) -> DeliverOutcome:
    run_dir = Path(request.run_dir)
    title_body = render_pull_request(plan)
    title, body = title_body.title, title_body.body
    raw_repo_dir = getattr(request, "repo_dir", None)
    gate_cwd = (
        Path(str(raw_repo_dir)).expanduser().resolve() if raw_repo_dir is not None else origin_root
    )
    stamp = _timestamp(clock or _utc_now)

    def build_record(rf: dict[str, Any]) -> DeliveryRecord:
        return DeliveryRecord(
            run_id=plan.run_id,
            issue_number=plan.issue_number,
            pr_url=pr_url,
            branch=branch,
            base_branch=plan.base_branch,
            integration_commit=plan.integration_commit,
            receipt_digest=plan.receipt_digest,
            events_digest=plan.events_digest,
            delivered_at=stamp,
            created=created_flag,
            binding=binding_status,
            repository=origin_repo,
            **rf,
        )

    if not run_gate:
        gate0 = PrReadyOutcome(ready=False)
        rf0 = _ready_fields_from_pr(plan, gate0, ready=False, ready_reason=READY_SKIPPED)
        return _write_final_or_outcome(
            run_dir,
            plan,
            build_record(rf0),
            ready_fields=rf0,
            retained=(),
            title=title,
            body=body,
            success_status=DeliverStatus.DELIVERED,
            success_message="draft pull request recorded without ready gate",
        )

    sealed = getattr(request, "sealed_run", None) is not None
    not_sealed = False
    review_wt: ReviewWorktree | None = None
    gate: PrReadyOutcome
    extra: ReviewResult | None = None
    try:
        with contextlib.ExitStack() as review_stack:
            if plan.review.level != "family" and reviewer is not None:
                review_wt = ReviewWorktree(
                    origin_root,
                    home,
                    plan.run_id,
                    head_sha,
                    runner=active_runner,
                    repository_key=identity_key,
                    holder_scan=holder_scan,
                )
                wt_path = review_stack.enter_context(review_wt)

                def scoped(request: CrossFamilyReviewRequest) -> ReviewResult:
                    nonlocal extra
                    assert reviewer is not None
                    extra = reviewer(dataclasses.replace(request, repo=wt_path))
                    return extra

                gate_reviewer: CrossFamilyReviewer | None = scoped
            else:
                gate_reviewer = reviewer

            def persist_evidence(ev: GateEvidence) -> PrReadyOutcome | None:
                if ev.review_status != "PASS":
                    return PrReadyOutcome(
                        False,
                        PrReadyReason.REVIEW_FAILED,
                        "review did not pass",
                        review_ran=ev.review_ran,
                        polls=ev.polls,
                        extra_review=ev.extra_review,
                    )
                # Review and CI took a while; the pull request was last read before them.
                if sealed:
                    nonlocal not_sealed
                    live = read_pr_snapshot(
                        active_runner, pr_url, repository=origin_repo, cwd=gate_cwd
                    )
                    if (
                        live is None
                        or live.is_draft is not True
                        or not _shows_sealed_run(
                            live,
                            plan,
                            pr_url=pr_url,
                            head_sha=head_sha,
                            origin_repo=origin_repo,
                            run_dir=run_dir,
                        )
                    ):
                        not_sealed = True
                        return PrReadyOutcome(
                            False,
                            PrReadyReason.INVALID_REQUEST,
                            "the pull request no longer shows the sealed run",
                            review_ran=ev.review_ran,
                            polls=ev.polls,
                            extra_review=ev.extra_review,
                        )
                # Review worktree removed (or retained if holders exist) before gh pr ready.
                review_stack.close()
                evidence = _DeliveryEvidence(
                    repository=origin_repo,
                    pr_url=pr_url,
                    head_sha=head_sha.lower(),
                    reviewer_route=ev.review_route or plan.review.route_id,
                    reviewer_family=ev.review_family,
                    review_status=ev.review_status,
                    review_digest=ev.review_digest,
                    checks=ev.checks,
                    collected_at=stamp,
                    ci_polls=ev.polls,
                    producer_families=plan.review.implementer_families,
                    fixer_families=(),
                )
                evidence = _bind_review(run_dir, plan, evidence, extra)
                has_raw_review = bool(evidence.review_fields.get("raw_ref"))
                if not has_raw_review and getattr(request, "content_digest", None):
                    return PrReadyOutcome(
                        False, PrReadyReason.REVIEW_FAILED, "review_coverage_unverified"
                    )
                try:
                    _write_delivery_evidence(run_dir, evidence)
                except OSError:
                    return PrReadyOutcome(
                        False,
                        PrReadyReason.RECORD_WRITE_FAILED,
                        "gate evidence write failed before marking pull request ready",
                        review_ran=ev.review_ran,
                        polls=ev.polls,
                        extra_review=ev.extra_review,
                    )
                return None

            gate = run_pr_ready_gate(
                plan,
                pr_ref=pr_url,
                head_sha=head_sha,
                reviewer=gate_reviewer,
                runner=active_runner,
                cwd=gate_cwd,
                repository=origin_repo,
                deadline_s=deadline_s,
                before_mark_ready=persist_evidence,
            )
    except ReviewCheckoutError:
        gate = PrReadyOutcome(
            False, PrReadyReason.HEAD_MOVED, "review head could not be checked out at exact commit"
        )

    # Review worktree context has fully exited here; collect any retained paths after exit.
    rev_retained = (
        tuple(dict.fromkeys(str(r.worktree_path) for r in review_wt.retained))
        if review_wt is not None
        else ()
    )

    if not_sealed:
        # No finished record: the pending one lets a retry go on once the pull request is right.
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
                message=gate.message,
                pr_url=pr_url,
                title=title,
                body=body,
                created=created_flag,
                branch=branch,
            ),
            rev_retained,
        )

    if gate.reason == PrReadyReason.RECORD_WRITE_FAILED:
        rf_err = _ready_fields_from_pr(
            plan, gate, ready=False, ready_reason=DeliverServiceReason.RECORD_WRITE_FAILED.value
        )
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message="gate evidence write failed before marking pull request ready",
                pr_url=pr_url,
                title=title,
                body=body,
                created=created_flag,
                branch=branch,
                **rf_err,
            ),
            rev_retained,
        )

    if not gate.ready:
        if gate.reason is PrReadyReason.CI_RED:
            with contextlib.suppress(Exception):
                diagnose_red_ci(
                    active_runner,
                    head_sha=head_sha,
                    repository=origin_repo,
                    run_dir=run_dir,
                    cwd=gate_cwd,
                    attempts_cap=int(getattr(request, "ci_repair_attempts", 2)),
                )
        gate_reason = gate.reason.value if gate.reason is not None else ""
        rf = _ready_fields_from_pr(plan, gate, ready=False, ready_reason=gate_reason)
        return _write_final_or_outcome(
            run_dir,
            plan,
            build_record(rf),
            ready_fields=rf,
            retained=rev_retained,
            title=title,
            body=body,
            success_status=DeliverStatus.DELIVERED,
            success_message="draft pull request recorded with non-ready gate outcome",
        )

    # `gh pr ready` ran inside gate after durable evidence: verify exact-head readback now.
    snap2 = read_pr_snapshot(active_runner, pr_url, repository=origin_repo, cwd=gate_cwd)
    if not _readback_confirms_ready(
        snap2, plan=plan, pr_url=pr_url, head_sha=head_sha, origin_repo=origin_repo
    ) or (sealed and not describes_run(snap2.body if snap2 is not None else None, plan)):
        rf_u = _ready_fields_from_pr(
            plan, gate, ready=False, ready_reason=DeliverServiceReason.READY_UNPROVEN.value
        )
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.READY_UNPROVEN.value,
                message="pull request not proven ready at evidenced head after ready command",
                pr_url=pr_url,
                title=title,
                body=body,
                created=created_flag,
                branch=branch,
                **rf_u,
            ),
            rev_retained,
        )

    rf_ok = _ready_fields_from_pr(plan, gate, ready=True, ready_reason="")
    record_ok = build_record(rf_ok)
    out = _write_final_or_outcome(
        run_dir,
        plan,
        record_ok,
        ready_fields=rf_ok,
        retained=rev_retained,
        title=title,
        body=body,
        success_status=DeliverStatus.DELIVERED,
        success_message="pull request marked ready at exact evidenced head",
    )
    if out.record_path is not None and out.status is DeliverStatus.DELIVERED and out.ready:
        # Remove transients only after a ready delivery.json was successfully written.
        _remove_transients(run_dir)
    return out


def _adopt_ready_pr(
    plan: DeliverPlan,
    request: DeliverRunRequest | DeliverRequest,
    *,
    snapshot: PrSnapshot,
    binding_status: str,
    origin_root: Path,
    home: Path,
    origin_repo: str,
    identity_key: str,
    reviewer: CrossFamilyReviewer | None,
    active_runner: CommandRunner,
    deadline_s: float,
    clock: Clock | None,
    holder_scan: Callable[[Path], bool] | None,
    lineage: _RepairLineage | None,
    created_flag: bool,
) -> DeliverOutcome:
    run_dir = Path(request.run_dir)
    title_body = render_pull_request(plan)
    title, body = title_body.title, title_body.body
    stamp = _timestamp(clock or _utc_now)
    try:
        recorded_ev = _read_delivery_evidence(run_dir)
    except (ValueError, OSError):
        recorded_ev = None

    if (
        _evidence_valid_for(
            recorded_ev, repository=origin_repo, pr_url=snapshot.url, head_sha=snapshot.head_sha
        )
        and recorded_ev is not None
    ):
        rf: dict[str, Any] = {
            "ready": True,
            "ready_reason": ADOPTED_READY_REASON,
            "review_level": plan.review.level,
            "reviewer_route": recorded_ev.reviewer_route,
            "extra_review_ran": False,
            "extra_review_route": "",
            "extra_review_status": "",
            "extra_review_findings": 0,
            "extra_review_blocking": 0,
            "extra_review_detail": "",
            "ci_polls": recorded_ev.ci_polls,
            "evidence": "recorded",
        }
        record = DeliveryRecord(
            run_id=plan.run_id,
            issue_number=plan.issue_number,
            pr_url=snapshot.url,
            branch=plan.head_branch,
            base_branch=plan.base_branch,
            integration_commit=plan.integration_commit,
            receipt_digest=plan.receipt_digest,
            events_digest=plan.events_digest,
            delivered_at=stamp,
            created=created_flag,
            binding=binding_status,
            repository=origin_repo,
            **rf,
        )
        out = _write_final_or_outcome(
            run_dir,
            plan,
            record,
            ready_fields=rf,
            retained=(),
            title=title,
            body=body,
            success_status=DeliverStatus.ADOPTED_READY,
            success_message="adopted ready pull request with recorded evidence",
        )
        if out.status is DeliverStatus.ADOPTED_READY and out.record_path is not None:
            out = dataclasses.replace(out, reason=ADOPTED_READY_REASON)
            _remove_transients(run_dir)
        return out

    if lineage is not None:
        # With repair lineage only persisted exact-head evidence reconciles READY.
        return _outcome(
            plan,
            DeliverStatus.FAILED,
            reason=DeliverServiceReason.READY_UNPROVEN.value,
            message="repair lineage present without matching persisted ready evidence",
            pr_url=snapshot.url,
            ready=False,
            ready_reason=DeliverServiceReason.READY_UNPROVEN.value,
            title=title,
            body=body,
            created=created_flag,
            branch=plan.head_branch,
        )

    # Ordinary revalidation on current accepted head without calling `gh pr ready`.
    extra: ReviewResult | None = None

    def capture(request: CrossFamilyReviewRequest) -> ReviewResult:
        nonlocal extra
        assert reviewer is not None
        extra = reviewer(request)
        return extra

    ev, rev_retained = revalidate_head(
        plan,
        pr_url=snapshot.url,
        head_sha=snapshot.head_sha,
        origin_root=origin_root,
        home=home,
        repository=origin_repo,
        repository_key=identity_key,
        reviewer=capture if reviewer is not None else None,
        runner=active_runner,
        deadline_s=deadline_s,
        holder_scan=holder_scan,
    )
    if not ev.passed or ev.review_status != "PASS":
        reason_code = ev.reason.value if ev.reason is not None else "review_failed"
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=reason_code,
                message=ev.message or reason_code,
                pr_url=snapshot.url,
                ready=False,
                title=title,
                body=body,
                created=created_flag,
                branch=plan.head_branch,
            ),
            rev_retained,
        )

    # The review and checks take minutes; record only what the pull request still shows.
    current = read_pr_snapshot(active_runner, snapshot.url, repository=origin_repo, cwd=origin_root)
    confirmed = _readback_confirms_ready(
        current, plan=plan, pr_url=snapshot.url, head_sha=snapshot.head_sha, origin_repo=origin_repo
    )
    if confirmed and current is not None and getattr(request, "sealed_run", None) is not None:
        confirmed = describes_run(current.body, plan)
    if not confirmed:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.READY_UNPROVEN.value,
                message="the pull request changed while its head was revalidated",
                pr_url=snapshot.url,
                ready=False,
                ready_reason=DeliverServiceReason.READY_UNPROVEN.value,
                title=title,
                body=body,
                created=created_flag,
                branch=plan.head_branch,
            ),
            rev_retained,
        )

    evidence = _DeliveryEvidence(
        repository=origin_repo,
        pr_url=snapshot.url,
        head_sha=snapshot.head_sha.lower(),
        reviewer_route=ev.review_route,
        reviewer_family=ev.review_family,
        review_status=ev.review_status,
        review_digest=ev.review_digest,
        checks=ev.checks,
        collected_at=stamp,
        ci_polls=ev.polls,
    )
    try:
        _write_delivery_evidence(run_dir, _bind_review(run_dir, plan, evidence, extra))
    except OSError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message="revalidated evidence write failed",
                pr_url=snapshot.url,
                title=title,
                body=body,
                created=created_flag,
                branch=plan.head_branch,
            ),
            rev_retained,
        )

    rf = _ready_fields_from_evidence(
        plan, ev, ready=True, ready_reason=ADOPTED_READY_REASON, evidence_mode="revalidated"
    )
    record = DeliveryRecord(
        run_id=plan.run_id,
        issue_number=plan.issue_number,
        pr_url=snapshot.url,
        branch=plan.head_branch,
        base_branch=plan.base_branch,
        integration_commit=plan.integration_commit,
        receipt_digest=plan.receipt_digest,
        events_digest=plan.events_digest,
        delivered_at=stamp,
        created=created_flag,
        binding=binding_status,
        repository=origin_repo,
        retained_worktrees=rev_retained,
        **rf,
    )
    out = _write_final_or_outcome(
        run_dir,
        plan,
        record,
        ready_fields=rf,
        retained=rev_retained,
        title=title,
        body=body,
        success_status=DeliverStatus.ADOPTED_READY,
        success_message="adopted ready pull request after exact-head revalidation",
    )
    if out.status is DeliverStatus.ADOPTED_READY and out.record_path is not None:
        out = dataclasses.replace(out, reason=ADOPTED_READY_REASON)
        _remove_transients(run_dir)
    return out


def _run_fresh_delivery(
    plan: DeliverPlan,
    request: DeliverRunRequest | DeliverRequest,
    *,
    origin_root: Path,
    home: Path,
    origin_repo: str,
    identity_key: str,
    binding_status: str,
    reviewer: CrossFamilyReviewer | None,
    active_runner: CommandRunner,
    push_runner: CommandRunner | None,
    deadline_s: float,
    clock: Clock | None,
    holder_scan: Callable[[Path], bool] | None,
    push_timeout_s: float,
) -> DeliverOutcome:
    run_dir = Path(request.run_dir)
    repo_dir = getattr(request, "repo_dir", None)
    rendered = render_pull_request(plan)
    run_ready_flag = bool(getattr(request, "run_ready_gate", True))
    if run_ready_flag and plan.review.level != "family" and reviewer is None:
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason=PrReadyReason.NO_CROSS_FAMILY_REVIEWER.value,
            message="no cross-family reviewer is available; nothing was published",
            title=rendered.title,
            body=rendered.body,
        )

    pub: PublishResult | PublishError | None = None
    worktree_error_out: DeliverOutcome | None = None
    wt_owner: DeliveryWorktree | None = None
    try:
        with contextlib.ExitStack() as push_stack:
            if repo_dir is not None:
                cwd: Path = _validate_push_from(Path(repo_dir), origin_root)
            else:
                wt_owner = DeliveryWorktree(
                    origin_root,
                    home,
                    plan.run_id,
                    plan.integration_commit,
                    runner=active_runner,
                    repository_key=identity_key,
                    acquire_lock=False,
                    holder_scan=holder_scan,
                )
                cwd = push_stack.enter_context(wt_owner)

            worktree_error = _check_worktree(plan, active_runner, cwd)
            if worktree_error is not None:
                worktree_error_out = _outcome(
                    plan,
                    DeliverStatus.FAILED,
                    reason=worktree_error.reason.value,
                    message=worktree_error.message,
                    title=rendered.title,
                    body=rendered.body,
                )
            else:
                pub = _publish(
                    plan,
                    rendered.title,
                    rendered.body,
                    runner=active_runner,
                    push_runner=(
                        wt_owner.tracking(push_runner) if wt_owner and push_runner else push_runner
                    ),
                    cwd=cwd,
                    intent=run_dir / "pr-create.intent",
                    repository=origin_repo,
                    expected_origin=origin_repo,
                )
    except _IsolationRefusalError as exc:
        return _outcome(plan, DeliverStatus.REFUSED, reason=exc.code, message=exc.code)
    except (OSError, ValueError, RuntimeError) as exc:
        code = (
            str(exc)
            if str(exc)
            in {
                "origin_credentials_in_url",
                "origin_unresolved",
                "origin_ambiguous",
                "origin_changed",
            }
            else ""
        )
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason=code or "push_worktree_not_isolated",
            message=code or "push_worktree_not_isolated",
        )

    # Push worktree context has exited here: worktree removed before ready gate/CI wait.
    retained_push = (
        tuple(str(r.worktree_path) for r in wt_owner.retained) if wt_owner is not None else ()
    )
    if worktree_error_out is not None:
        return _attach_retained(worktree_error_out, retained_push)
    assert pub is not None
    if isinstance(pub, PublishError):
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=pub.reason.value,
                message=pub.message,
                title=rendered.title,
                body=rendered.body,
            ),
            retained_push,
        )

    pr_number = _pr_number_from_url(pub.pr_url)
    if not pub.pr_url or not _PR_URL_RE.fullmatch(pub.pr_url) or pr_number <= 0:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.REFUSED,
                reason=DeliverServiceReason.PR_NOT_DRAFT.value,
                message="published pull request URL does not match resolved repository",
                title=rendered.title,
                body=rendered.body,
            ),
            retained_push,
        )

    if getattr(request, "sealed_run", None) is not None:
        # GitHub cannot create a pull request for a head only if it is still that head, so the
        # branch can move after the push, and the lookup can return a fork's pull request.
        # Check what GitHub has now, and record nothing that is not the sealed run.
        # A draft left on another head stays open: what to do with it is #1793.
        live = read_pr_snapshot(active_runner, pub.pr_url, repository=origin_repo, cwd=origin_root)
        identity_reason, _lineage = _row2_identity_reason(
            live,
            plan=plan,
            origin_repo=origin_repo,
            pending=None,
            correlation_ok=live is not None and live.url == pub.pr_url,
            run_dir=run_dir,
        )
        # A repair head is fine when a delivery resumes, but it is not what was just published.
        if not identity_reason and (
            live is None or live.head_sha.lower() != plan.integration_commit.lower()
        ):
            identity_reason = DeliverServiceReason.HEAD_MOVED.value
        # Only the ready gate may take the pull request out of draft, and it has not run yet.
        if not identity_reason and (live is None or live.is_draft is not True):
            identity_reason = DeliverServiceReason.PR_NOT_DRAFT.value
        # A draft found by its branch may describe an earlier run that ended on the same commit,
        # and the description of a new one can be replaced before it is read back.
        if not identity_reason and (live is None or not describes_run(live.body, plan)):
            identity_reason = DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value
        if identity_reason:
            return _attach_retained(
                _outcome(
                    plan,
                    DeliverStatus.REFUSED,
                    reason=identity_reason,
                    message="the published pull request does not carry the sealed run",
                    pr_url=pub.pr_url,
                    title=rendered.title,
                    body=rendered.body,
                    created=pub.created,
                    branch=pub.branch,
                ),
                retained_push,
            )

    stamp = _timestamp(clock or _utc_now)
    pending = _DeliveryPending(
        run_id=plan.run_id,
        issue_number=plan.issue_number,
        repository=origin_repo,
        pr_url=pub.pr_url,
        branch=pub.branch,
        base_branch=plan.base_branch,
        integration_commit=plan.integration_commit,
        receipt_digest=plan.receipt_digest,
        events_digest=plan.events_digest,
        head_sha=plan.integration_commit.lower(),
        created=pub.created,
        created_at=stamp,
    )
    try:
        _write_delivery_pending(run_dir, pending)
    except OSError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message="delivery-pending.json write failed before ready gate; pull request left draft",
                pr_url=pub.pr_url,
                title=rendered.title,
                body=rendered.body,
                created=pub.created,
                branch=pub.branch,
            ),
            retained_push,
        )

    out = _gate_and_mark_draft(
        plan,
        request,
        pr_url=pub.pr_url,
        branch=pub.branch,
        head_sha=plan.integration_commit.lower(),
        created_flag=pub.created,
        binding_status=binding_status,
        origin_root=origin_root,
        home=home,
        origin_repo=origin_repo,
        identity_key=identity_key,
        reviewer=reviewer,
        active_runner=active_runner,
        deadline_s=deadline_s,
        clock=clock,
        holder_scan=holder_scan,
        run_gate=run_ready_flag,
    )
    return _attach_retained(out, retained_push)


def _run_resume_delivery(
    plan: DeliverPlan,
    request: DeliverRunRequest | DeliverRequest,
    *,
    pending: _DeliveryPending | None,
    existing: DeliveryRecord | None,
    binding_status: str,
    origin_root: Path,
    home: Path,
    origin_repo: str,
    identity_key: str,
    reviewer: CrossFamilyReviewer | None,
    active_runner: CommandRunner,
    deadline_s: float,
    clock: Clock | None,
    holder_scan: Callable[[Path], bool] | None,
) -> DeliverOutcome:
    run_dir = Path(request.run_dir)
    intent_path = run_dir / "pr-create.intent"
    has_intent = os.path.lexists(intent_path)

    if pending is not None:
        candidate_ref = pending.pr_url
    elif existing is not None and not existing.ready:
        candidate_ref = existing.pr_url
    elif has_intent:
        marker_url = find_intent_marker_pr(
            plan, intent_path, runner=active_runner, cwd=origin_root, repository=origin_repo
        )
        if marker_url is None:
            # Once intent exists, never issue another create and never push.
            return _outcome(
                plan,
                DeliverStatus.FAILED,
                reason="creation_unconfirmed",
                message="PR creation unconfirmed; no new create attempted. Reconcile the original PR.",
            )
        candidate_ref = marker_url
    else:
        candidate_ref = plan.head_branch

    snapshot = read_pr_snapshot(
        active_runner, candidate_ref, repository=origin_repo, cwd=origin_root
    )

    pending_correlation = (
        pending is not None and snapshot is not None and snapshot.url == pending.pr_url
    )
    marker_ok = False
    if has_intent and snapshot is not None and snapshot.body is not None:
        try:
            token = intent_path.read_text(encoding="ascii")
        except (OSError, UnicodeError):
            token = ""
        if re.fullmatch(r"[0-9a-f]{32}", token):
            marker_line = f"<!-- verdict-create:{token} -->"
            marker_ok = marker_line in snapshot.body.splitlines()
    correlation_ok = pending_correlation or marker_ok

    reason_code, lineage = _row2_identity_reason(
        snapshot,
        plan=plan,
        origin_repo=origin_repo,
        pending=pending,
        correlation_ok=correlation_ok,
        run_dir=run_dir,
    )
    # A repair head counts only after a finished delivery, and a ready pull request only after a
    # pending one: that is the order in which they are written. An unsealed delivery writes the
    # same records without reading the description, so a sealed one always checks it.
    if (
        not reason_code
        and snapshot is not None
        and getattr(request, "sealed_run", None) is not None
    ):
        if existing is None and snapshot.head_sha.lower() != plan.integration_commit.lower():
            reason_code = DeliverServiceReason.HEAD_MOVED.value
        elif existing is None and pending is None and snapshot.is_draft is not True:
            reason_code = DeliverServiceReason.PR_NOT_DRAFT.value
        elif not describes_run(snapshot.body, plan):
            reason_code = DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value
    if reason_code:
        status = (
            DeliverStatus.FAILED
            if reason_code
            in {
                DeliverServiceReason.RECORD_INVALID.value,
                DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
            }
            else DeliverStatus.REFUSED
        )
        return _outcome(
            plan,
            status,
            reason=reason_code,
            message=f"pull request retry identity check failed: {reason_code}",
            pr_url=snapshot.url if snapshot is not None else "",
        )

    if snapshot is None or snapshot.is_draft is None:
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason=DeliverServiceReason.PR_NOT_DRAFT.value,
            message=DeliverServiceReason.PR_NOT_DRAFT.value,
        )
    stamp = _timestamp(clock or _utc_now)
    created_flag = (
        existing.created if existing is not None else (pending.created if pending else False)
    )
    if pending is None:
        persist = _DeliveryPending(
            run_id=plan.run_id,
            issue_number=plan.issue_number,
            repository=origin_repo,
            pr_url=snapshot.url,
            branch=plan.head_branch,
            base_branch=plan.base_branch,
            integration_commit=plan.integration_commit,
            receipt_digest=plan.receipt_digest,
            events_digest=plan.events_digest,
            head_sha=snapshot.head_sha,
            created=created_flag,
            created_at=stamp,
        )
        try:
            _write_delivery_pending(run_dir, persist)
        except OSError:
            return _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message="delivery-pending.json write failed before gate",
                pr_url=snapshot.url,
            )

    run_ready_flag = bool(getattr(request, "run_ready_gate", True))
    if snapshot.is_draft:
        return _gate_and_mark_draft(
            plan,
            request,
            pr_url=snapshot.url,
            branch=plan.head_branch,
            head_sha=snapshot.head_sha,
            created_flag=created_flag,
            binding_status=binding_status,
            origin_root=origin_root,
            home=home,
            origin_repo=origin_repo,
            identity_key=identity_key,
            reviewer=reviewer,
            active_runner=active_runner,
            deadline_s=deadline_s,
            clock=clock,
            holder_scan=holder_scan,
            run_gate=run_ready_flag,
        )
    return _adopt_ready_pr(
        plan,
        request,
        snapshot=snapshot,
        binding_status=binding_status,
        origin_root=origin_root,
        home=home,
        origin_repo=origin_repo,
        identity_key=identity_key,
        reviewer=reviewer,
        active_runner=active_runner,
        deadline_s=deadline_s,
        clock=clock,
        holder_scan=holder_scan,
        lineage=lineage,
        created_flag=created_flag,
    )


@stops_cleanly_on_sigterm
def deliver_run(
    request: DeliverRunRequest | DeliverRequest,
    *,
    runner: CommandRunner | None = None,
    clock: Clock | None = None,
    reviewer: CrossFamilyReviewer | None = None,
    read_run_binding: Callable[[str], RunBinding | Mapping[str, Any] | None] | None = None,
    holder_scan: Callable[[Path], bool] | None = None,
) -> DeliverOutcome:
    """Deliver a verified COMPLETE run through binding, publish, gate and final records."""
    attempts_cap = getattr(request, "ci_repair_attempts", 2)
    if (
        isinstance(attempts_cap, bool)
        or not isinstance(attempts_cap, int)
        or not 0 <= attempts_cap <= 2
    ):
        return _refused(
            DeliverRefusal(
                DeliverReason.INVALID_REQUEST,
                f"the repair attempt cap must be an integer from 0 through 2, got {attempts_cap!r}",
                Path(request.run_dir),
            )
        )
    deadline_s = float(getattr(request, "ci_deadline_s", DEFAULT_CI_DEADLINE_S))
    if not math.isfinite(deadline_s) or deadline_s <= 0:
        return _refused(
            DeliverRefusal(
                DeliverReason.INVALID_REQUEST,
                f"the checks deadline must be a finite number of seconds above zero, "
                f"got {deadline_s!r}",
                Path(request.run_dir),
            )
        )
    push_timeout_s = _push_timeout_s(request)
    if push_timeout_s is None:
        return _refused(
            DeliverRefusal(
                DeliverReason.INVALID_REQUEST,
                "the push timeout must be a finite number of seconds above zero, got "
                f"{getattr(request, 'push_timeout_s', None)!r}",
                Path(request.run_dir),
            )
        )
    decision = plan_delivery(request)
    if isinstance(decision, DeliverRefusal):
        return _refused(decision)
    plan = decision
    sealed = getattr(request, "sealed_run", None)
    planned = (plan.integration_commit, plan.receipt_digest, plan.events_digest)
    if sealed is not None and planned != sealed:
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason="receipt_mismatch",
            message="the run changed after it was sealed",
        )
    run_dir = Path(request.run_dir)
    dry_run = bool(getattr(request, "dry_run", False))
    repo_root = getattr(request, "repo_root", None)

    if dry_run:
        rendered_dry = render_pull_request(plan)
        return _outcome(
            plan,
            DeliverStatus.DRY_RUN,
            message="dry run: nothing was pushed or created",
            title=rendered_dry.title,
            body=rendered_dry.body,
        )

    origin_base = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    try:
        identity = resolve_repository(origin_base)
    except OriginResolutionError as exc:
        return _outcome(plan, DeliverStatus.REFUSED, reason=exc.code, message=exc.code)
    except OSError:
        return _outcome(
            plan, DeliverStatus.REFUSED, reason="origin_unresolved", message="origin_unresolved"
        )
    origin_root = identity.root
    origin_repo = identity.repository
    if request.repository and not _same_repo_safe(request.repository, origin_repo):
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason="run_repository_mismatch",
            message="requested repository differs from origin",
        )

    home = verdict_home().expanduser().resolve()
    if _home_in_checkout(home, origin_root):
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason="home_inside_checkout",
            message="home_inside_checkout",
        )

    active_runner = runner or run_command

    try:
        with contextlib.ExitStack() as outer_stack:
            lock_dir = home / "repos" / identity.key / "deliver"
            lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_dir.chmod(0o700)
            lock_file = (lock_dir / f"{plan.run_id}.lock").open("a+b")
            outer_stack.callback(lock_file.close)
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeliveryBusyError("delivery_in_progress") from None
            except OSError:
                return _outcome(
                    plan,
                    DeliverStatus.REFUSED,
                    reason="delivery_protection_unavailable",
                    message="the run lock cannot be taken; nothing was published",
                )
            # Closed, never unlocked: a push that outlives delivery keeps the lock.

            # Reconcile any interrupted journal and read records under the run lock.
            try:
                _reconcile_delivery_journal(run_dir, plan.run_id, plan.issue_number)
                existing = read_delivery_record(run_dir)
            except (OSError, ValueError):
                return _outcome(
                    plan,
                    DeliverStatus.FAILED,
                    reason=DeliverServiceReason.DELIVERY_RECORD_INVALID.value,
                    message=f"delivery record for run {plan.run_id} is not trustworthy",
                )
            if existing is not None:
                mismatched = _record_mismatches(existing, plan, origin_repo)
                if mismatched:
                    return _outcome(
                        plan,
                        DeliverStatus.FAILED,
                        reason=DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
                        message=f"stored delivery record differs ({', '.join(mismatched)})",
                        pr_url=existing.pr_url,
                    )
                if existing.ready:
                    # An unsealed delivery records a pull request without reading what it says.
                    live = sealed and read_pr_snapshot(
                        active_runner, existing.pr_url, repository=origin_repo, cwd=origin_root
                    )
                    if sealed and not _record_shown_live(
                        run_dir, existing, plan, live or None, origin_repo
                    ):
                        return _outcome(
                            plan,
                            DeliverStatus.FAILED,
                            reason=DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
                            message="the delivered pull request does not show the sealed run",
                            pr_url=existing.pr_url,
                        )
                    _remove_transients(run_dir)
                    return _outcome(
                        plan,
                        DeliverStatus.ALREADY_DELIVERED,
                        message=f"run {plan.run_id} was already delivered",
                        pr_url=existing.pr_url,
                        delivered_at=existing.delivered_at,
                        created=existing.created,
                        record_path=run_dir / DELIVERY_FILE,
                        branch=existing.branch or plan.head_branch,
                        ready=existing.ready,
                        ready_reason=existing.ready_reason,
                        review_level=existing.review_level,
                        reviewer_route=existing.reviewer_route,
                        extra_review_ran=existing.extra_review_ran,
                        extra_review_route=existing.extra_review_route,
                        extra_review_status=existing.extra_review_status,
                        extra_review_findings=existing.extra_review_findings,
                        extra_review_blocking=existing.extra_review_blocking,
                        extra_review_detail=existing.extra_review_detail,
                        ci_polls=existing.ci_polls,
                        retained_worktrees=existing.retained_worktrees,
                        evidence=existing.evidence,
                    )

            # Row 4 binding availability check (preflight: leaves records unchanged).
            manual_unbound = bool(getattr(request, "manual_unbound", False))
            reader = read_run_binding if read_run_binding is not None else DEFAULT_READ_RUN_BINDING
            if reader is None:
                return _outcome(
                    plan,
                    DeliverStatus.REFUSED,
                    reason="run_binding_missing",
                    message="run_binding_missing",
                )
            try:
                raw_binding = reader(plan.run_id)
            except Exception:
                return _outcome(
                    plan,
                    DeliverStatus.REFUSED,
                    reason="run_binding_missing",
                    message="run_binding_missing",
                )
            binding_status = "bound"
            if raw_binding is None:
                if not manual_unbound:
                    return _outcome(
                        plan,
                        DeliverStatus.REFUSED,
                        reason="run_binding_missing",
                        message="no run binding exists",
                    )
                binding_status = "manual_unbound"
            else:
                try:
                    if isinstance(raw_binding, Mapping):
                        raw_binding = RunBinding(
                            run_id=raw_binding["run_id"],
                            repository=raw_binding["repository"],
                            issue_number=raw_binding["issue_number"],
                            content_digest=raw_binding["content_digest"],
                            integration_receipt_digest=str(
                                raw_binding.get("integration_receipt_digest") or ""
                            ),
                        )
                    if not isinstance(raw_binding, RunBinding):
                        raise ValueError("malformed binding")
                    if (
                        not all(
                            isinstance(value, str) and value.strip()
                            for value in (
                                raw_binding.run_id,
                                raw_binding.repository,
                                raw_binding.content_digest,
                            )
                        )
                        or isinstance(raw_binding.issue_number, bool)
                        or not isinstance(raw_binding.issue_number, int)
                        or not isinstance(raw_binding.integration_receipt_digest, str)
                    ):
                        raise ValueError("malformed binding")
                except (KeyError, TypeError, ValueError):
                    return _outcome(
                        plan,
                        DeliverStatus.REFUSED,
                        reason="run_binding_missing",
                        message="run_binding_missing",
                    )
                expected_digest = _expected_run_digest(run_dir, request)
                if (
                    raw_binding.run_id != plan.run_id
                    or not _same_repo_safe(raw_binding.repository, origin_repo)
                    or raw_binding.issue_number != plan.issue_number
                    or (
                        bool(raw_binding.integration_receipt_digest)
                        and raw_binding.integration_receipt_digest != plan.receipt_digest
                    )
                    or (
                        expected_digest is not None
                        and raw_binding.content_digest != expected_digest
                    )
                ):
                    return _outcome(
                        plan,
                        DeliverStatus.REFUSED,
                        reason="run_repository_mismatch",
                        message="run_repository_mismatch",
                    )

            # Pending record validation: mismatch rejects before any gh/push command.
            try:
                pending = _read_delivery_pending(run_dir)
            except (ValueError, OSError):
                return _outcome(
                    plan,
                    DeliverStatus.FAILED,
                    reason=DeliverServiceReason.DELIVERY_RECORD_INVALID.value,
                    message="delivery-pending.json is not trustworthy",
                )
            if pending is not None:
                pm = _pending_mismatches(pending, plan, origin_repo)
                if pm:
                    return _outcome(
                        plan,
                        DeliverStatus.FAILED,
                        reason=DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
                        message=f"pending delivery record differs ({', '.join(pm)})",
                        pr_url=pending.pr_url,
                    )

            has_resume_source = (
                pending is not None
                or (existing is not None and not existing.ready)
                or os.path.lexists(run_dir / "pr-create.intent")
            )
            if has_resume_source:
                return _run_resume_delivery(
                    plan,
                    request,
                    pending=pending,
                    existing=existing,
                    binding_status=binding_status,
                    origin_root=origin_root,
                    home=home,
                    origin_repo=origin_repo,
                    identity_key=identity.key,
                    reviewer=reviewer,
                    active_runner=active_runner,
                    deadline_s=deadline_s,
                    clock=clock,
                    holder_scan=holder_scan,
                )
            if runner is not None and not getattr(runner, "holds_push_lock", False):
                return _outcome(
                    plan,
                    DeliverStatus.REFUSED,
                    reason="delivery_protection_unavailable",
                    message="the command runner cannot hand the run lock to the push",
                )
            if earlier_push_may_be_live(lock_dir / plan.run_id):
                raise DeliveryBusyError("delivery_in_progress")
            push_runner = (
                None
                if runner is not None
                else functools.partial(
                    run_command, timeout=push_timeout_s, pass_fds=(lock_file.fileno(),)
                )
            )
            return _run_fresh_delivery(
                plan,
                request,
                origin_root=origin_root,
                home=home,
                origin_repo=origin_repo,
                identity_key=identity.key,
                binding_status=binding_status,
                reviewer=reviewer,
                active_runner=active_runner,
                push_runner=push_runner,
                deadline_s=deadline_s,
                clock=clock,
                holder_scan=holder_scan,
                push_timeout_s=push_timeout_s,
            )
    except DeliveryBusyError:
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason="delivery_in_progress",
            message="another delivery is in progress for this run",
        )
    except _IsolationRefusalError as exc:
        return _outcome(plan, DeliverStatus.REFUSED, reason=exc.code, message=exc.code)
    except (OSError, ValueError, RuntimeError) as exc:
        # Never surface raw exception text (could embed origin URLs or credentials).
        code = (
            str(exc)
            if str(exc)
            in {
                "origin_credentials_in_url",
                "origin_unresolved",
                "origin_ambiguous",
                "origin_changed",
            }
            else ""
        )
        if code:
            return _outcome(plan, DeliverStatus.REFUSED, reason=code, message=code)
        return _outcome(
            plan,
            DeliverStatus.FAILED,
            reason=DeliverServiceReason.DELIVERY_INTERNAL_ERROR.value,
            message="unexpected delivery failure",
        )


__all__ = [
    "ADOPTED_READY_REASON",
    "DELIVERY_DIGEST_FILE",
    "DELIVERY_FILE",
    "EVIDENCE_FILE",
    "PENDING_FILE",
    "DeliverOutcome",
    "DeliverReason",
    "DeliverRunRequest",
    "DeliverServiceReason",
    "DeliverStatus",
    "DeliveryRecord",
    "RunBinding",
    "deliver_run",
    "read_delivery_record",
    "revalidate_head",
    "write_delivery_record",
]
