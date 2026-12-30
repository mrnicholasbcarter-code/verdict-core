"""Read-only collection of failing CI checks and sanitised job logs."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verdict.orchestration.ci_repair_classify import ClassifyResult, FailureJob, load_known_flakes
from verdict.orchestration.ci_repair_store import observe_ci_repair
from verdict.orchestration.ci_triage import normalise_touched, normalise_triage, triage_ci_failures
from verdict.orchestration.deliver_publish import CommandResult, CommandRunner
from verdict.security import redact_text

LOG_CAP_BYTES = 256 * 1024
EVIDENCE_FILE = "ci_repair_evidence.json"
_CHECK_GREEN = frozenset({"success", "neutral", "skipped"})
_AGGREGATE = frozenset({"ci-ok"})
_SECRET_JOBS = frozenset({"security", "osv-security / osv-scan"})
_PER_PAGE = 100
_MAX_PAGES = 20


@dataclass(frozen=True)
class JobEvidence:
    job_id: int
    name: str
    conclusion: str
    log: str
    failed_steps: tuple[str, ...] = ()


@dataclass(frozen=True)
class FailureEvidence:
    head_sha: str
    jobs: tuple[JobEvidence, ...]
    stop: str | None = None
    detail: str = ""


def sanitise(raw: str) -> str:
    """Redact secrets, strip control/format characters, and cap to the last 256 KiB."""
    text = redact_text(raw)
    cleaned = "".join(
        ch for ch in text if ch in {"\n", "\t"} or (unicodedata.category(ch) not in {"Cc", "Cf"})
    )
    encoded = cleaned.encode("utf-8")
    if len(encoded) > LOG_CAP_BYTES:
        encoded = encoded[-LOG_CAP_BYTES:]
        cleaned = encoded.decode("utf-8", errors="ignore")
    return cleaned


def fetch_failure_logs(
    runner: CommandRunner, *, head_sha: str, repository: str, cwd: Path | None = None
) -> FailureEvidence:
    """Read failing check runs for ``head_sha`` and fetch each failing job log."""
    runs, complete, failure = _read_check_runs(runner, head_sha, cwd, repository)
    if failure is not None or not complete:
        detail = "" if failure is None else (failure.stderr or failure.stdout)
        return FailureEvidence(head_sha, (), "gh_failed", detail)
    failing = [
        run
        for run in runs
        if isinstance(run, Mapping)
        and str(run.get("status") or "").lower() == "completed"
        and str(run.get("conclusion") or "").lower() not in _CHECK_GREEN
        and str(run.get("head_sha") or head_sha) == head_sha
    ]
    underlying = [run for run in failing if str(run.get("name") or "") not in _AGGREGATE]
    aggregate_red = any(str(run.get("name") or "") in _AGGREGATE for run in failing)
    if aggregate_red and not underlying:
        return FailureEvidence(head_sha, (), "gh_failed", "red aggregate without evidence")
    jobs: list[JobEvidence] = []
    for run in underlying:
        job_id = run.get("id")
        if isinstance(job_id, bool) or not isinstance(job_id, int):
            return FailureEvidence(head_sha, (), "gh_failed", "check run id missing")
        name = str(run.get("name") or "")
        conclusion = str(run.get("conclusion") or "")
        if name in _SECRET_JOBS:
            jobs.append(JobEvidence(job_id, name, conclusion, "", ()))
            continue
        log_result = runner(["gh", "api", f"repos/{repository}/actions/jobs/{job_id}/logs"], cwd)
        if log_result.returncode != 0 or _unavailable(log_result):
            return FailureEvidence(head_sha, (), "log_unavailable", log_result.stderr)
        jobs.append(
            JobEvidence(
                job_id,
                name,
                conclusion,
                sanitise(log_result.stdout),
                _failed_steps(runner, repository, job_id, cwd),
            )
        )
    return FailureEvidence(head_sha, tuple(jobs))


def diagnose_red_ci(
    runner: CommandRunner,
    *,
    head_sha: str,
    repository: str,
    run_dir: Path,
    cwd: Path | None = None,
    touched: Sequence[str] | None = None,
    attempts_cap: int = 2,
) -> ClassifyResult:
    """Collect, classify and record red-CI evidence. No rerun, comment, or push."""
    evidence = fetch_failure_logs(runner, head_sha=head_sha, repository=repository, cwd=cwd)
    files: tuple[str, ...] = ()
    stop = evidence.stop
    if touched is None:
        files = _touched_files(runner, cwd)
    elif (validated := normalise_touched(touched)) is not None:
        files = validated
    else:
        stop = "missing_touched"
    category = "stop"
    if stop is not None:
        verdict = ClassifyResult("stop", stop)
    else:
        jobs = [
            FailureJob(job.name, job.conclusion, job.log, job.failed_steps) for job in evidence.jobs
        ]
        triage = triage_ci_failures(jobs, touched=files, flakes=load_known_flakes(cwd))
        category, action = normalise_triage(triage.action, triage.reason)
        verdict = ClassifyResult(action, triage.reason, triage.locations)
    _write_evidence(run_dir, evidence, verdict, files, category=category)
    observe_ci_repair(run_dir, head_sha=head_sha, attempts_cap=attempts_cap)
    return verdict


def evidence_payload(evidence: FailureEvidence) -> dict[str, Any]:
    jobs = []
    for job in evidence.jobs:
        item: dict[str, Any] = {
            "job_id": job.job_id,
            "name": job.name,
            "conclusion": job.conclusion,
            "failed_steps": list(job.failed_steps),
        }
        if job.name not in _SECRET_JOBS:
            item["log"] = job.log
        jobs.append(item)
    return {
        "head_sha": evidence.head_sha,
        "stop": evidence.stop,
        "detail": evidence.detail,
        "jobs": jobs,
    }


def _unavailable(result: CommandResult) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "404" in text or "410" in text or "expired" in text


def _read_check_runs(
    runner: CommandRunner, head_sha: str, cwd: Path | None, repository: str
) -> tuple[list[Any], bool, CommandResult | None]:
    runs: list[Any] = []
    total = 0
    for page in range(1, _MAX_PAGES + 1):
        result = runner(
            [
                "gh",
                "api",
                f"repos/{repository}/commits/{head_sha}/check-runs"
                f"?per_page={_PER_PAGE}&page={page}",
            ],
            cwd,
        )
        if result.returncode != 0:
            return [], False, result
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            return [], False, CommandResult(1, "", "unexpected check-runs response from gh")
        batch = payload.get("check_runs") if isinstance(payload, Mapping) else None
        count = payload.get("total_count") if isinstance(payload, Mapping) else None
        if not isinstance(batch, list) or isinstance(count, bool) or not isinstance(count, int):
            return [], False, CommandResult(1, "", "unexpected check-runs response from gh")
        runs.extend(batch)
        total = count
        if len(runs) >= total or not batch:
            break
    return runs, len(runs) >= total, None


def _failed_steps(
    runner: CommandRunner, repository: str, job_id: int, cwd: Path | None
) -> tuple[str, ...]:
    result = runner(["gh", "api", f"repos/{repository}/actions/jobs/{job_id}"], cwd)
    if result.returncode != 0:
        return ()
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return ()
    steps = payload.get("steps") if isinstance(payload, Mapping) else None
    if not isinstance(steps, list):
        return ()
    failed: list[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        if str(step.get("conclusion") or "").lower() in _CHECK_GREEN:
            continue
        if str(step.get("status") or "").lower() != "completed":
            continue
        name = str(step.get("name") or "").strip()
        if name:
            failed.append(name)
    return tuple(failed)


def _touched_files(runner: CommandRunner, cwd: Path | None) -> tuple[str, ...]:
    result = runner(["git", "diff", "--name-only", "HEAD"], cwd)
    if result.returncode != 0:
        return ()
    paths = []
    for line in result.stdout.splitlines():
        path = line.strip()
        if path and not path.startswith("/") and ".." not in Path(path).parts:
            paths.append(path)
    return tuple(paths)


def _write_evidence(
    run_dir: Path,
    evidence: FailureEvidence,
    verdict: ClassifyResult,
    touched: Sequence[str],
    *,
    category: str = "stop",
) -> None:
    payload = evidence_payload(evidence)
    payload["classification"] = {
        "action": verdict.action,
        "reason": verdict.reason,
        "category": category,
        "locations": list(verdict.locations),
    }
    payload["touched"] = list(touched)
    data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    path = Path(run_dir) / EVIDENCE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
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
