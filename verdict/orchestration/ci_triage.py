"""Classify a red CI head as infra, flake, code, or stop.

The triage wraps the existing deterministic classifier. Missing job identity,
conclusion or an empty failure set fails closed as ``stop``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from verdict.orchestration.ci_repair_classify import ClassifyResult, FailureJob, classify_failures

_CATEGORY_BY_VERDICT: dict[tuple[str, str], str] = {
    ("repair", "repair"): "code",
    ("rerun", "infra"): "infra",
    ("rerun", "flake"): "flake",
}


def normalise_touched(touched: object) -> tuple[str, ...] | None:
    """Return validated touched paths, or ``None`` when the value is malformed."""
    if isinstance(touched, (str, bytes, bytearray)) or not isinstance(touched, Sequence):
        return None
    items = tuple(touched)
    if not all(isinstance(item, str) for item in items):
        return None
    return items


def normalise_triage(action: object, reason: object) -> tuple[str, str]:
    """Return one atomic ``(category, action)`` pair; anything unrecognised stops."""
    if not isinstance(action, str) or not isinstance(reason, str):
        return "stop", "stop"
    category = _CATEGORY_BY_VERDICT.get((action, reason))
    if category is None:
        return "stop", "stop"
    return category, action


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
    files = normalise_touched(touched)
    if files is None:
        return TriageResult("stop", "stop", "missing_touched")
    checked: list[FailureJob] = []
    for job in jobs:
        if not isinstance(job, FailureJob):
            return TriageResult("stop", "stop", "malformed_job")
        if (
            not isinstance(job.name, str)
            or not job.name.strip()
            or not isinstance(job.conclusion, str)
            or not job.conclusion.strip()
            or not isinstance(job.log, str)
            or isinstance(job.failed_steps, (str, bytes))
            or not isinstance(job.failed_steps, Sequence)
            or not all(isinstance(step, str) for step in job.failed_steps)
        ):
            return TriageResult("stop", "stop", "missing_job_fields")
        checked.append(job)
    verdict: ClassifyResult = classify_failures(
        checked, touched=files, flakes=flakes, base_red_jobs=base_red_jobs
    )
    category, action = normalise_triage(verdict.action, verdict.reason)
    return TriageResult(category, action, verdict.reason, verdict.locations)
