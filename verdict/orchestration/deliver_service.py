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
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.orchestration.deliver import (
    DeliverPlan,
    DeliverReason,
    DeliverRefusal,
    DeliverRequest,
    plan_delivery,
)
from verdict.orchestration.deliver_publish import (
    DEFAULT_PUSH_TIMEOUT_S,
    CommandRunner,
    PublishError,
    PublishResult,
    run_command,
)
from verdict.orchestration.deliver_publish import check_worktree_at_commit as _check_worktree
from verdict.orchestration.deliver_publish import find_ready_pr as _find_ready_pr
from verdict.orchestration.deliver_publish import publish_branch_and_pr as _publish
from verdict.orchestration.deliver_render import render_pull_request
from verdict.orchestration.deliver_worktree import DeliveryBusyError, DeliveryWorktree
from verdict.orchestration.ready_gate import (
    DEFAULT_CI_DEADLINE_S,
    CrossFamilyReviewer,
    run_pr_ready_gate,
)
from verdict.paths import verdict_home
from verdict.repository_identity import OriginResolutionError, resolve_repository, same_repository

DELIVERY_FILE = "delivery.json"
DELIVERY_DIGEST_FILE = "delivery.sha256"
DELIVERY_SCHEMA = "verdict.delivery/1"
DEFAULT_READ_RUN_BINDING: Callable[[str], RunBinding | Mapping[str, Any] | None] | None = None
READY_SKIPPED = "skipped"

Clock = Callable[[], datetime]


class DeliverStatus(str, Enum):
    DELIVERED = "delivered"
    ALREADY_DELIVERED = "already_delivered"
    DRY_RUN = "dry_run"
    REFUSED = "refused"
    FAILED = "failed"


class DeliverServiceReason(str, Enum):
    """Failure codes owned by the service (gate and publisher codes keep their own)."""

    DELIVERY_RECORD_INVALID = "delivery_record_invalid"
    DELIVERY_RECORD_MISMATCH = "delivery_record_mismatch"
    RECORD_WRITE_FAILED = "record_write_failed"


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
    ci_deadline_s: float = DEFAULT_CI_DEADLINE_S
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DELIVERY_SCHEMA,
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

    @property
    def ok(self) -> bool:
        return self.status in {
            DeliverStatus.DELIVERED,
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
        }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(clock: Clock) -> str:
    moment = clock()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def write_delivery_record(run_dir: Path, record: DeliveryRecord) -> Path:
    """Write ``delivery.sha256`` then ``delivery.json`` atomically; return the json path.

    The digest goes first so a crash in between leaves no ``delivery.json``, which
    reads as "not delivered" rather than as a corrupt record.
    """
    data = (json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write(run_dir / DELIVERY_DIGEST_FILE, (_digest(data) + "\n").encode("utf-8"))
    path = run_dir / DELIVERY_FILE
    _atomic_write(path, data)
    return path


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
    if not retained:
        return outcome
    lines = [
        outcome.message,
        "retained worktrees (left in place; remove manually after checking quiescence):",
    ]
    for path in retained:
        lines.append(f"- {path}: git worktree remove --force {path}")
    return dataclasses.replace(
        outcome, message="\n".join(line for line in lines if line), retained_worktrees=retained
    )


def deliver_run(
    request: DeliverRunRequest | DeliverRequest,
    *,
    runner: CommandRunner | None = None,
    clock: Clock | None = None,
    reviewer: CrossFamilyReviewer | None = None,
    read_run_binding: Callable[[str], RunBinding | Mapping[str, Any] | None] | None = None,
    holder_scan: Callable[[Path], bool] | None = None,
) -> DeliverOutcome:
    """Deliver a verified COMPLETE run as a draft pull request. Never raises on refusal."""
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
    run_dir = Path(request.run_dir)
    dry_run = bool(getattr(request, "dry_run", False))
    repo_dir = getattr(request, "repo_dir", None)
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

    # Resolve strict origin identity once from explicit --repo root or git root of cwd.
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
    if request.repository and not same_repository(request.repository, origin_repo):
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

    try:
        existing = read_delivery_record(run_dir)
    except ValueError:
        return _outcome(
            plan,
            DeliverStatus.FAILED,
            reason=DeliverServiceReason.DELIVERY_RECORD_INVALID.value,
            message=f"delivery record for run {plan.run_id} is not trustworthy",
        )
    if existing is not None:
        mismatched = _record_mismatches(existing, plan, request.repository or origin_repo)
        if mismatched:
            return _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.DELIVERY_RECORD_MISMATCH.value,
                message=f"stored delivery record differs ({', '.join(mismatched)})",
                pr_url=existing.pr_url,
            )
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
        )

    rendered = render_pull_request(plan)
    manual_unbound = bool(getattr(request, "manual_unbound", False))
    reader = read_run_binding if read_run_binding is not None else DEFAULT_READ_RUN_BINDING
    # Row 4: missing store/adapter is never confirmed absence, in either mode.
    if reader is None:
        return _outcome(
            plan, DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
        )
    try:
        raw_binding = reader(plan.run_id)
    except Exception:
        return _outcome(
            plan, DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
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
            or not same_repository(raw_binding.repository, origin_repo)
            or raw_binding.issue_number != plan.issue_number
            or (
                bool(raw_binding.integration_receipt_digest)
                and raw_binding.integration_receipt_digest != plan.receipt_digest
            )
            or (expected_digest is not None and raw_binding.content_digest != expected_digest)
        ):
            return _outcome(
                plan,
                DeliverStatus.REFUSED,
                reason="run_repository_mismatch",
                message="run_repository_mismatch",
            )

    active_runner = runner or run_command
    push_runner = (
        None if runner is not None else functools.partial(run_command, timeout=push_timeout_s)
    )
    worktree_owner: DeliveryWorktree | None = None
    outcome_after: DeliverOutcome | None = None
    result: PublishResult | PublishError | None = None
    adopted_ready = False
    try:
        with contextlib.ExitStack() as stack:
            lock_dir = home / "repos" / identity.key / "deliver"
            lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_dir.chmod(0o700)
            lock_file = (lock_dir / f"{plan.run_id}.lock").open("a+b")
            stack.callback(lock_file.close)
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeliveryBusyError("delivery_in_progress") from None
            stack.callback(lambda: fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN))

            if repo_dir is not None:
                cwd: Path = _validate_push_from(Path(repo_dir), origin_root)
            else:
                worktree_owner = DeliveryWorktree(
                    origin_root,
                    home,
                    plan.run_id,
                    plan.integration_commit,
                    runner=active_runner,
                    repository_key=identity.key,
                    acquire_lock=False,
                    holder_scan=holder_scan,
                )
                cwd = stack.enter_context(worktree_owner)

            worktree_error = _check_worktree(plan, active_runner, cwd)
            if worktree_error is not None:
                outcome_after = _outcome(
                    plan,
                    DeliverStatus.FAILED,
                    reason=worktree_error.reason.value,
                    message=worktree_error.message,
                    title=rendered.title,
                    body=rendered.body,
                )
            else:
                adopted = _find_ready_pr(plan, active_runner, cwd, origin_repo)
                if adopted is not None:
                    result = adopted
                    adopted_ready = True
                else:
                    result = _publish(
                        plan,
                        rendered.title,
                        rendered.body,
                        runner=active_runner,
                        push_runner=push_runner,
                        cwd=cwd,
                        intent=run_dir / "pr-create.intent",
                        repository=origin_repo,
                        expected_origin=origin_repo,
                    )
                    adopted_ready = False
    except DeliveryBusyError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.REFUSED,
                reason="delivery_in_progress",
                message="another delivery is in progress for this run",
            ),
            tuple(str(r.worktree_path) for r in worktree_owner.retained)
            if worktree_owner is not None
            else (),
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
        return _outcome(
            plan,
            DeliverStatus.REFUSED,
            reason=code or "push_worktree_not_isolated",
            message=code or "push_worktree_not_isolated",
        )

    retained = (
        tuple(str(item.worktree_path) for item in worktree_owner.retained)
        if worktree_owner is not None
        else ()
    )
    if outcome_after is not None:
        return _attach_retained(outcome_after, retained)
    assert result is not None
    if isinstance(result, PublishError):
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=result.reason.value,
                message=result.message,
                title=rendered.title,
                body=rendered.body,
            ),
            retained,
        )

    ready_fields: dict[str, Any] = {
        "ready": adopted_ready,
        "ready_reason": "adopted_ready_pr" if adopted_ready else READY_SKIPPED,
        "review_level": plan.review.level,
        "reviewer_route": plan.review.route_id,
        "extra_review_ran": False,
        "extra_review_route": "",
        "extra_review_status": "",
        "extra_review_findings": 0,
        "extra_review_blocking": 0,
        "extra_review_detail": "",
        "ci_polls": 0,
    }
    gate_cwd = Path(repo_dir).expanduser().resolve() if repo_dir is not None else origin_root
    if bool(getattr(request, "run_ready_gate", True)) and not adopted_ready:
        gate = run_pr_ready_gate(
            plan,
            pr_ref=result.pr_url,
            head_sha=plan.integration_commit,
            reviewer=reviewer,
            runner=active_runner,
            cwd=gate_cwd,
            repository=origin_repo,
            deadline_s=deadline_s,
        )
        ready_fields.update(
            ready=gate.ready,
            ready_reason=gate.reason.value if gate.reason is not None else "",
            extra_review_ran=gate.review_ran,
            ci_polls=gate.polls,
        )
        if gate.extra_review is not None:
            ready_fields.update(
                extra_review_route=gate.extra_review.route_id,
                extra_review_status=gate.extra_review.status,
                extra_review_findings=gate.extra_review.findings,
                extra_review_blocking=gate.extra_review.blocking,
                extra_review_detail=gate.extra_review.detail,
            )

    stamp = _timestamp(clock or _utc_now)
    record = DeliveryRecord(
        run_id=plan.run_id,
        issue_number=plan.issue_number,
        pr_url=result.pr_url,
        branch=result.branch,
        base_branch=plan.base_branch,
        integration_commit=plan.integration_commit,
        receipt_digest=plan.receipt_digest,
        events_digest=plan.events_digest,
        delivered_at=stamp,
        created=result.created,
        binding=binding_status,
        repository=origin_repo,
        retained_worktrees=retained,
        **ready_fields,
    )
    try:
        record_path = write_delivery_record(run_dir, record)
    except OSError:
        return _attach_retained(
            _outcome(
                plan,
                DeliverStatus.FAILED,
                reason=DeliverServiceReason.RECORD_WRITE_FAILED.value,
                message=f"pull request {result.pr_url} exists but the delivery record failed",
                pr_url=result.pr_url,
                title=rendered.title,
                body=rendered.body,
                created=result.created,
                branch=result.branch,
                **ready_fields,
            ),
            retained,
        )
    return _attach_retained(
        _outcome(
            plan,
            DeliverStatus.DELIVERED,
            message=(
                "created draft pull request" if result.created else "reused open pull request"
            ),
            pr_url=result.pr_url,
            title=rendered.title,
            body=rendered.body,
            delivered_at=stamp,
            created=result.created,
            record_path=record_path,
            branch=result.branch,
            **ready_fields,
        ),
        retained,
    )


__all__ = [
    "DELIVERY_DIGEST_FILE",
    "DELIVERY_FILE",
    "DeliverOutcome",
    "DeliverReason",
    "DeliverRunRequest",
    "DeliverServiceReason",
    "DeliverStatus",
    "DeliveryRecord",
    "RunBinding",
    "deliver_run",
    "read_delivery_record",
    "write_delivery_record",
]
