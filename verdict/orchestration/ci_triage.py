"""Classify a red CI head as infra, flake, code, or stop.

The triage wraps the existing deterministic classifier. Missing job identity,
conclusion or an empty failure set fails closed as ``stop``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from verdict.orchestration.ci_repair_classify import ClassifyResult, FailureJob, classify_failures

_CATEGORY_BY_REASON = {"infra": "infra", "flake": "flake", "repair": "code"}


@dataclass(frozen=True)
class TriageResult:
    category: str
    action: str
    reason: str
    locations: tuple[str, ...] = ()


def triage_ci_failures(
    jobs: Sequence[FailureJob] | None,
    *,
    touched: Sequence[str] | None,
    flakes: Sequence[Mapping[str, object]] = (),
    base_red_jobs: Sequence[str] = (),
) -> TriageResult:
    """Return infra/flake/code/stop for the failing jobs on one exact head."""
    if not jobs:
        return TriageResult("stop", "stop", "missing_jobs")
    if touched is None:
        return TriageResult("stop", "stop", "missing_touched")
    checked: list[FailureJob] = []
    for job in jobs:
        if not isinstance(job, FailureJob):
            return TriageResult("stop", "stop", "malformed_job")
        if not str(job.name or "").strip() or not str(job.conclusion or "").strip():
            return TriageResult("stop", "stop", "missing_job_fields")
        checked.append(job)
    verdict: ClassifyResult = classify_failures(
        checked, touched=tuple(touched), flakes=flakes, base_red_jobs=base_red_jobs
    )
    category = _CATEGORY_BY_REASON.get(verdict.reason, "stop")
    if verdict.action == "repair":
        category = "code"
    elif verdict.action == "rerun" and verdict.reason in {"infra", "flake"}:
        category = verdict.reason
    elif verdict.action != "repair" and verdict.action != "rerun":
        category = "stop"
    return TriageResult(category, verdict.action, verdict.reason, verdict.locations)
