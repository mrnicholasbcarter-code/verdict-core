"""Build-issue intake orchestration and its verified decision handoff."""

from __future__ import annotations

import re
import warnings
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.intake_dependencies import check_dependencies, extract_dependencies
from verdict.intake_reads import (
    STATUS_FAILED,
    STATUS_OK,
    IntakeReads,
    Outcome,
    TextParse,
    run_staged_reads,
)
from verdict.intake_record import (
    Claim,
    IntakeStore,
    IntakeVerificationError,
    VerifiedIntake,
    decision_digest,
)
from verdict.intake_text import ParsedText, parse_issue_text
from verdict.orchestration.deliver_publish import CommandResult, CommandRunner
from verdict.repository_identity import resolve_repository, same_repository


@dataclass(frozen=True)
class IntakeExpectation:
    """The immutable newest acceptance a consumer expects to authorize."""

    seq: int
    digest: str

    def __post_init__(self) -> None:
        if isinstance(self.seq, bool) or not isinstance(self.seq, int) or self.seq < 1:
            raise ValueError("expected sequence must be positive")
        if not isinstance(self.digest, str) or re.fullmatch(r"[0-9a-f]{64}", self.digest) is None:
            raise ValueError("expected digest must be a lowercase SHA-256")


@dataclass(frozen=True)
class EligibilityResult:
    """A recheck result; only eligible carries the verified entry to authorize."""

    status: str
    reason: str | None = None
    detail: str = ""
    entry: VerifiedIntake | None = None


def build_decision(
    result: IntakeReads, *, claim: Claim, parsed: ParsedText | None, finished_at: str
) -> dict[str, Any]:
    """Create the versioned storage payload without retaining refused issue text."""
    outcome = result.outcome
    status = "accepted" if outcome.status == STATUS_OK else outcome.status
    decision: dict[str, Any] = {
        "schema_version": 1,
        "repository": claim.repository,
        "issue_number": claim.issue_number,
        "seq": claim.seq,
        "status": "refused" if outcome.status == "refused" else status,
        "reasons": list(outcome.reasons),
        "reason": outcome.reason,
        "started_at": claim.started_at,
        "finished_at": finished_at,
    }
    if outcome.status == STATUS_FAILED and outcome.code:
        decision["failure"] = {"code": outcome.code, "detail": outcome.detail}
    if outcome.changed:
        decision["changed"] = list(outcome.changed)
    if result.standing is not None:
        decision["operator"] = {
            "login": result.standing.viewer.login,
            "id": result.standing.viewer.database_id,
        }
    if result.metadata is not None:
        decision["issue_updated_at"] = result.metadata.updated_at
        decision["issue_url"] = f"https://github.com/{claim.repository}/issues/{claim.issue_number}"
        decision["labels"] = list(result.metadata.tags)
    if parsed is not None and parsed.stripped is not None:
        decision["stripped"] = {
            "comments": parsed.stripped.html_comments,
            "invisible": parsed.stripped.invisible,
            "link_definitions": parsed.stripped.link_definitions,
        }
    if outcome.status == "ok":
        if (
            parsed is None
            or parsed.title is None
            or parsed.sections is None
            or result.dependencies is None
        ):
            raise ValueError("accepted intake lacks parsed text or dependency facts")
        sections = {
            "goal": parsed.sections.goal,
            "outcome": parsed.sections.outcome,
            "acceptance_check": parsed.sections.acceptance_check,
        }
        blockers = [
            {"number": blocker.number, "repository": {"nameWithOwner": blocker.repository}}
            for blocker in (result.metadata.blockers if result.metadata is not None else ())
        ]
        resolution = check_dependencies(
            parsed.depends_on,
            blockers,
            {f"d{i}": fact for i, fact in enumerate(result.dependencies.facts)},
            repository=claim.repository,
        )
        dependencies = resolution.accepted_dependencies()
        if dependencies is None:
            raise ValueError("accepted intake lacks verified dependencies")
        decision.update(
            untrusted=True,
            title=parsed.title,
            sections=sections,
            content_digest=decision_digest(sections),
            dependencies=dependencies,
        )
    return decision


def _read_issue(
    repository: str, issue: int, runner: CommandRunner, root: Path
) -> tuple[IntakeReads, ParsedText | None]:
    parsed_results: list[ParsedText] = []

    def parse(text: Any) -> TextParse:
        parsed = parse_issue_text(text)
        parsed_results.append(parsed)
        if parsed.depends_on is None:
            identities: tuple[tuple[str, int], ...] = ()
            dependency_reasons: tuple[str, ...] = ()
        else:
            plan = extract_dependencies(parsed.depends_on, (), repository=repository)
            identities = tuple((item.repository, item.number) for item in plan.identities)
            dependency_reasons = (
                ("dependency_unverifiable",)
                if plan.prose_line_numbers
                or plan.ambiguous_line_numbers
                or plan.invalid_reference_lines
                or plan.over_limit
                else ()
            )
        return TextParse(
            reasons=parsed.reasons, dependencies=identities, dependency_reasons=dependency_reasons
        )

    reads = run_staged_reads(repository, issue, parse=parse, runner=runner, cwd=root)
    return reads, parsed_results[0] if parsed_results else None


def run_intake(
    number: int,
    *,
    home: Path,
    root: Path,
    runner: CommandRunner | None = None,
    now: Callable[[], datetime | str] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Resolve one issue, record one decision, and return its safe public fields."""
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 2**31 - 1:
        return {
            "status": "refused",
            "reason": "invalid_request",
            "reasons": ["invalid_request"],
        }, None
    try:
        identity = resolve_repository((root or Path.cwd()).resolve())
    except (ValueError, OSError):
        return {
            "status": "failed",
            "reason": "repository_unknown",
            "reasons": [],
            "failure": {"code": "repository_unknown", "detail": ""},
        }, None

    target_home = home
    store = IntakeStore(target_home, identity.repository, number)
    try:
        claim = store.claim(started_at=_timestamp(now))
    except IntakeVerificationError as exc:
        return {
            "status": "failed",
            "reason": exc.code,
            "reasons": [],
            "failure": {"code": exc.code, "detail": exc.detail},
            "record_path": None,
        }, None

    try:
        reads, parsed = _read_issue(
            identity.repository, number, runner or _run_command, identity.root
        )
    except Exception:
        return {
            "status": "failed",
            "reason": "unexpected_exception",
            "reasons": [],
            "failure": {"code": "unexpected_exception", "detail": "intake aborted"},
            "record_path": str(claim.path),
        }, claim.path
    try:
        decision = build_decision(reads, claim=claim, parsed=parsed, finished_at=_timestamp(now))
        store.write_decision(claim, decision)
        store.complete(claim, decision)
    except IntakeVerificationError as exc:
        return {
            "status": "failed",
            "reason": exc.code,
            "reasons": [],
            "error": exc.detail,
            "record_path": str(claim.path),
        }, claim.path
    except Exception:
        return {
            "status": "failed",
            "reason": "unexpected_exception",
            "reasons": [],
            "failure": {"code": "unexpected_exception", "detail": "intake aborted"},
            "record_path": str(claim.path),
        }, claim.path
    if decision["status"] == "accepted":
        try:
            verify_intake(identity.repository, number, home, expected_seq=claim.seq)
        except (IntakeVerificationError, OSError) as exc:
            reason = exc.code if isinstance(exc, IntakeVerificationError) else type(exc).__name__
            warnings.warn(
                f"committed intake read-back failed: {reason}", RuntimeWarning, stacklevel=2
            )
    return {**decision, "record_path": str(claim.path)}, claim.path


def verify_intake(
    repository: str,
    issue: int,
    home: Path,
    *,
    expected_seq: int | None = None,
    expected_digest: str | None = None,
) -> VerifiedIntake:
    """Return the newest verified accepted entry, never an older one."""
    return IntakeStore(home, repository, issue).verify_intake(
        expected_seq=expected_seq, expected_digest=expected_digest
    )


def _result_failure(code: str, detail: str) -> IntakeReads:
    from verdict.intake_reads import _DRIVER_TOKEN

    return IntakeReads(Outcome(STATUS_FAILED, code=code, detail=detail), _token=_DRIVER_TOKEN)


def _timestamp(now: Callable[[], datetime | str] | None) -> str:
    if now is None:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    value = now()
    return (
        value.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        if isinstance(value, datetime)
        else str(value)
    )


def _run_command(argv: Sequence[str], cwd: Path | None) -> CommandResult:
    from verdict.orchestration.deliver_publish import run_command

    return run_command(argv, cwd=cwd)


def recheck_eligibility(
    repository: str,
    issue: int,
    *,
    home: Path,
    root: Path,
    expected: IntakeExpectation,
    authorize: Callable[[VerifiedIntake], Any],
    runner: CommandRunner | None = None,
    now: Callable[[], datetime | str] | None = None,
) -> EligibilityResult:
    """Revalidate GitHub state, then confirm the same acceptance under its issue lock.

    The callback runs only while the per-issue lock is held, after a fresh expected-entry check.
    """
    store = IntakeStore(home, repository, issue)

    def expected_entry() -> VerifiedIntake:
        newest = store.entries()
        if newest and newest[-1].status == "accepted" and newest[-1].seq > expected.seq:
            raise IntakeVerificationError("newer_acceptance")
        return store.verify_intake(expected_seq=expected.seq, expected_digest=expected.digest)

    try:
        entry = expected_entry()
    except IntakeVerificationError as exc:
        return EligibilityResult("refused", "intake_superseded", exc.code)

    try:
        identity = resolve_repository(root.resolve())
    except (ValueError, OSError):
        return EligibilityResult("failed", "repository_unknown")
    if not same_repository(identity.repository, repository):
        return EligibilityResult("failed", "repository_unknown")

    reads, parsed = _read_issue(identity.repository, issue, runner or _run_command, identity.root)
    if reads.outcome.status == STATUS_FAILED:
        return EligibilityResult("failed", reads.outcome.code, reads.outcome.detail)
    if reads.outcome.status != "ok":
        return EligibilityResult("refused", reads.outcome.reason or "github_response_invalid")
    if (
        parsed is None
        or parsed.sections is None
        or parsed.title is None
        or reads.dependencies is None
    ):
        return EligibilityResult("failed", "github_response_invalid")
    fresh_sections = {
        "goal": parsed.sections.goal,
        "outcome": parsed.sections.outcome,
        "acceptance_check": parsed.sections.acceptance_check,
    }
    if decision_digest(fresh_sections) != entry.decision.get(
        "content_digest"
    ) or parsed.title != entry.decision.get("title"):
        return EligibilityResult("refused", "content_changed")

    fresh_plan = extract_dependencies(
        parsed.depends_on,
        [
            {"number": blocker.number, "repository": {"nameWithOwner": blocker.repository}}
            for blocker in (reads.metadata.blockers if reads.metadata is not None else ())
        ],
        repository=identity.repository,
    )
    expected_dependencies = entry.decision.get("dependencies")
    if not isinstance(expected_dependencies, list):
        return EligibilityResult("failed", "github_response_invalid")
    expected_keys: list[tuple[str, int]] = []
    for dependency in expected_dependencies:
        if not isinstance(dependency, dict) or not isinstance(dependency.get("identity"), str):
            return EligibilityResult("failed", "github_response_invalid")
        name, separator, raw_number = dependency["identity"].rpartition("#")
        if not separator or not raw_number.isdigit():
            return EligibilityResult("failed", "github_response_invalid")
        expected_keys.append((name.lower(), int(raw_number)))
    actual_keys = [(item.repository.lower(), item.number) for item in fresh_plan.identities]
    if expected_keys != actual_keys:
        return EligibilityResult("refused", "content_changed")

    try:
        with store.lock():
            try:
                confirmed = expected_entry()
            except IntakeVerificationError as exc:
                return EligibilityResult("refused", "intake_superseded", exc.code)
            if confirmed.decision_digest != entry.decision_digest:
                return EligibilityResult("refused", "intake_superseded", "intake_digest_mismatch")
            authorize(confirmed)
    except IntakeVerificationError as exc:
        if exc.code == "lock_unavailable":
            return EligibilityResult("failed", exc.code, exc.detail)
        raise
    return EligibilityResult("eligible", entry=confirmed)
