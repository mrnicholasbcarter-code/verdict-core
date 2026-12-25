"""Policy-gated local reproduction and check-rerun primitives."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class CiAdmission:
    """Admission settings under the ``ci`` policy namespace."""

    repair: bool = False


@dataclass(frozen=True)
class RepairPolicy:
    """Admission policy for CI-repair mutations; disabled unless explicitly enabled."""

    ci: CiAdmission = field(default_factory=CiAdmission)


class RepairPolicyError(RuntimeError):
    """Raised when a repair mutation is not admitted."""

    code = "repair_mutations_disabled"

    def __init__(self) -> None:
        super().__init__(self.code)


def require_repair_admission(policy: RepairPolicy | None) -> None:
    if not isinstance(policy, RepairPolicy) or not policy.ci.repair:
        raise RepairPolicyError()


@dataclass(frozen=True)
class ReproductionEvidence:
    command: tuple[str, ...]
    exit_code: int
    output_digest: str
    passed: bool


def reproduce_failure(
    command: Sequence[str],
    *,
    cwd: Path,
    command_exec: Callable[[Sequence[str], Path], Any],
    policy: RepairPolicy | None = None,
) -> ReproductionEvidence:
    """Run a check locally and keep only a content digest of its output."""
    require_repair_admission(policy)
    result = command_exec(tuple(command), Path(cwd))
    if isinstance(result, tuple) and len(result) == 2:
        exit_code, output = result
    else:
        exit_code = getattr(result, "returncode", None)
        output = getattr(result, "stdout", "") or ""
        stderr = getattr(result, "stderr", "") or ""
        output = f"{output}{stderr}"
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise ValueError("command_result_invalid")
    if isinstance(output, bytes):
        raw_output = output
    else:
        raw_output = str(output).encode("utf-8", errors="replace")
    return ReproductionEvidence(
        tuple(command),
        exit_code,
        "sha256:" + hashlib.sha256(raw_output).hexdigest(),
        exit_code == 0,
    )


@dataclass(frozen=True)
class RerunOutcome:
    classification: str
    passed: bool
    failed_checks: tuple[str, ...]


def rerun_checks(
    check_results: Sequence[Mapping[str, Any]],
    *,
    previous_failures: int,
    policy: RepairPolicy | None = None,
) -> RerunOutcome:
    """Classify checks without treating partial improvement as a passing run."""
    require_repair_admission(policy)
    if previous_failures < 0:
        raise ValueError("previous_failures_invalid")
    failures = tuple(
        str(result.get("name") or result.get("id") or "unknown")
        for result in check_results
        if str(result.get("conclusion") or result.get("status") or "").lower()
        not in {"success", "neutral", "skipped"}
    )
    if not failures:
        classification = "passed"
    elif len(failures) < previous_failures:
        classification = "progress"
    elif len(failures) > previous_failures:
        classification = "regression"
    else:
        classification = "no_progress"
    return RerunOutcome(classification, not failures, failures)
