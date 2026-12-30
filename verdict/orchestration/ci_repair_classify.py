"""Deterministic CI failure classification. Logs are untrusted data."""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from verdict.ci_policy import INFRA_CONCLUSIONS, INFRA_PATTERNS

_RUFF = re.compile(r"^([A-Za-z0-9_./-]+):(\d+):(\d+): ([A-Z][A-Z0-9]+)\b")
_MYPY = re.compile(r"^([A-Za-z0-9_./-]+):(\d+): error: (.+)$")
_PYTEST_FAILED = re.compile(r"^FAILED ([A-Za-z0-9_./-]+)::([A-Za-z0-9_]+)\b")
_PYTEST_FRAME = re.compile(r"^([A-Za-z0-9_./-]+):(\d+):")
_SECRET = re.compile(
    r"(?i)(secret|credential|token|password|resource not accessible by integration|\b401\b|\b403\b)"
)
_PROCESS_STEPS = ("definition-of-done", "openspec", "proof-path", "reachability", "claims")
_PROTECTED = (
    ".github/**",
    "scripts/check_*",
    "scripts/ci_*",
    "pyproject.toml",
    "uv.lock",
    "config/**",
    "verdict/openspec_vendor/**",
    "docs/proof/**",
    "openspec/**",
    "verdict/operator_policy/**",
    "verdict/orchestration/ready_gate.py",
    "verdict/orchestration/deliver_*.py",
    "verdict/orchestration/ci_repair*.py",
    "verdict/orchestration/ci_triage.py",
    "verdict/orchestration/merge_*.py",
    "verdict/orchestration/worker_isolation.py",
    "verdict/ci_policy.py",
    "**/conftest.py",
    "conftest.py",
)
_LINT_JOBS = frozenset({"lint"})
_TYPE_JOBS = frozenset({"type-check", "typecheck", "mypy"})
_TEST_JOBS = frozenset({"test", "test-shard", "pytest"})
_SECRET_JOBS = frozenset({"security", "osv-security / osv-scan"})
_FLAKE_FILE = Path("config/known_flaky_checks.json")


@dataclass(frozen=True)
class FailureJob:
    name: str
    conclusion: str
    log: str
    failed_steps: tuple[str, ...] = ()


@dataclass(frozen=True)
class PytestLocations:
    failed: tuple[tuple[str, str], ...]
    frames: tuple[str, ...]


@dataclass(frozen=True)
class ClassifyResult:
    action: str
    reason: str
    locations: tuple[str, ...] = ()


def parse_ruff(log: str) -> tuple[tuple[str, int, int, str], ...]:
    found: list[tuple[str, int, int, str]] = []
    for line in log.splitlines():
        match = _RUFF.match(line.strip())
        if match and _safe_path(match.group(1)):
            found.append((match.group(1), int(match.group(2)), int(match.group(3)), match.group(4)))
    return tuple(found)


def parse_mypy(log: str) -> tuple[tuple[str, int, str], ...]:
    found: list[tuple[str, int, str]] = []
    for line in log.splitlines():
        match = _MYPY.match(line.strip())
        if match and _safe_path(match.group(1)):
            found.append((match.group(1), int(match.group(2)), match.group(3)))
    return tuple(found)


def parse_pytest(log: str) -> PytestLocations:
    failed: list[tuple[str, str]] = []
    frames: list[str] = []
    for line in log.splitlines():
        stripped = line.strip()
        failed_match = _PYTEST_FAILED.match(stripped)
        if failed_match and _safe_path(failed_match.group(1)):
            failed.append((failed_match.group(1), failed_match.group(2)))
            continue
        frame = _PYTEST_FRAME.match(stripped)
        if frame and _safe_path(frame.group(1)):
            frames.append(frame.group(1))
    return PytestLocations(tuple(failed), tuple(dict.fromkeys(frames)))


def load_known_flakes(root: Path | None) -> tuple[dict[str, object], ...]:
    if root is None:
        return ()
    path = Path(root) / _FLAKE_FILE
    if not path.is_file():
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, list):
        return ()
    flakes: list[dict[str, object]] = []
    for item in payload:
        if isinstance(item, Mapping) and item.get("job") and item.get("test"):
            flakes.append(dict(item))
    return tuple(flakes)


def classify_failures(
    jobs: Sequence[FailureJob],
    *,
    touched: Sequence[str],
    flakes: Sequence[Mapping[str, object]] = (),
    base_red_jobs: Sequence[str] = (),
) -> ClassifyResult:
    """Classify each failing job; any stop-class job stops the whole set."""
    if not jobs:
        return ClassifyResult("stop", "gh_failed")
    verdicts = [
        _classify_one(job, touched=touched, flakes=flakes, base_red_jobs=base_red_jobs)
        for job in jobs
    ]
    stops = [item for item in verdicts if item.action == "stop"]
    if stops:
        secret = next((item for item in stops if item.reason == "secret_class"), None)
        return secret or stops[0]
    if any(item.action == "repair" for item in verdicts):
        return next(item for item in verdicts if item.action == "repair")
    return verdicts[0]


def _classify_one(
    job: FailureJob,
    *,
    touched: Sequence[str],
    flakes: Sequence[Mapping[str, object]],
    base_red_jobs: Sequence[str],
) -> ClassifyResult:
    name = job.name.strip()
    conclusion = job.conclusion.strip().upper()
    if name in _SECRET_JOBS or _SECRET.search(job.log or ""):
        return ClassifyResult("stop", "secret_class")
    locations = _locations(job)
    if any(_protected(path) for path in locations):
        return ClassifyResult("stop", "protected_path", locations)
    lowered = name.lower()
    if conclusion in INFRA_CONCLUSIONS or any(pattern in lowered for pattern in INFRA_PATTERNS):
        return ClassifyResult("rerun", "infra")
    if _flake(job, flakes):
        return ClassifyResult("rerun", "flake")
    if name in base_red_jobs:
        return ClassifyResult("stop", "base_red", locations)
    if any(
        step in _PROCESS_STEPS or any(token in step for token in _PROCESS_STEPS)
        for step in job.failed_steps
    ):
        return ClassifyResult("stop", "out_of_scope")
    if name not in _LINT_JOBS | _TYPE_JOBS | _TEST_JOBS:
        return ClassifyResult("stop", "out_of_scope", locations)
    if not locations:
        return ClassifyResult("stop", "unattributable")
    if name in _TEST_JOBS:
        if _test_attributable(job, touched):
            return ClassifyResult("repair", "repair", locations)
        return ClassifyResult("stop", "out_of_scope", locations)
    if all(_in_touched(path, touched) for path in locations):
        return ClassifyResult("repair", "repair", locations)
    return ClassifyResult("stop", "out_of_scope", locations)


def _locations(job: FailureJob) -> tuple[str, ...]:
    if job.name in _LINT_JOBS:
        return tuple(item[0] for item in parse_ruff(job.log))
    if job.name in _TYPE_JOBS:
        return tuple(item[0] for item in parse_mypy(job.log))
    if job.name in _TEST_JOBS:
        parsed = parse_pytest(job.log)
        return tuple(dict.fromkeys([path for path, _test in parsed.failed] + list(parsed.frames)))
    ruff = tuple(item[0] for item in parse_ruff(job.log))
    mypy = tuple(item[0] for item in parse_mypy(job.log))
    parsed = parse_pytest(job.log)
    pytest_paths = tuple(path for path, _test in parsed.failed) + parsed.frames
    return tuple(dict.fromkeys([*ruff, *mypy, *pytest_paths]))


def _flake(job: FailureJob, flakes: Sequence[Mapping[str, object]]) -> bool:
    parsed = parse_pytest(job.log)
    ids = {f"{path}::{test}" for path, test in parsed.failed}
    for item in flakes:
        if str(item.get("job") or "") == job.name and str(item.get("test") or "") in ids:
            return True
    return False


def _protected(path: str) -> bool:
    name = PurePosixPath(path).name
    return any(
        fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern) for pattern in _PROTECTED
    )


def _in_touched(path: str, touched: Sequence[str]) -> bool:
    return path in touched


def _test_attributable(job: FailureJob, touched: Sequence[str]) -> bool:
    parsed = parse_pytest(job.log)
    files = [path for path, _test in parsed.failed] + list(parsed.frames)
    return any(path in touched for path in files)


def _safe_path(path: str) -> bool:
    parsed = PurePosixPath(path)
    return bool(path) and not parsed.is_absolute() and ".." not in parsed.parts
