"""CI installs the project and its dev tools from ``uv.lock``, never with ``pip install -e``.

``pip install -e ".[dev,server,dashboard]"`` resolves the newest releases that
satisfy ``pyproject.toml`` on every run, so a new ruff or mypy release can turn a
green branch red with no change in the repository. ``uv sync --frozen`` installs
exactly what ``uv.lock`` records. These pins keep the drift from coming back.

Out of scope on purpose: ``install-smoke`` and ``build`` in ci.yml test the way a
user installs the package with pip, and the publish workflows build artifacts with
build tools.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

# (workflow file, job) pairs that install the project to lint, type-check, test or gate it.
LOCKED_JOBS = (
    ("ci.yml", "test"),
    ("ci.yml", "test-shard"),
    ("ci.yml", "shard-union"),
    ("ci.yml", "lint"),
    ("ci.yml", "type-check"),
    ("lint.yml", "docs-and-dead-code"),
    ("gate-drills.yml", "gate-drills"),
    ("acceptance-gates.yml", "acceptance-gates"),
)

EDITABLE_PIP = re.compile(r"\bpip3?\s+install\b[^\n]*(?:\s-e\b|--editable)")
LOCKED_SYNC = re.compile(r"\buv\s+sync\b")


def _jobs(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded["jobs"]


def _runs(job: dict[str, Any]) -> list[str]:
    return [str(step["run"]) for step in job.get("steps", []) if "run" in step]


def _workflow_files() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.glob("*.y*ml"))


@pytest.mark.parametrize("name", _workflow_files())
def test_no_workflow_job_installs_the_project_with_pip_install_e(name: str) -> None:
    offenders = [
        f"{job_id}: {line.strip()}"
        for job_id, job in _jobs(name).items()
        for run in _runs(job)
        for line in run.splitlines()
        if EDITABLE_PIP.search(line)
    ]
    assert not offenders, (
        f"{name} installs the project with pip install -e, which ignores uv.lock; "
        f"use `uv sync --frozen`: {offenders}"
    )


@pytest.mark.parametrize(("name", "job_id"), LOCKED_JOBS)
def test_in_scope_job_syncs_from_the_lock(name: str, job_id: str) -> None:
    runs = _runs(_jobs(name)[job_id])
    syncs = [line for run in runs for line in run.splitlines() if LOCKED_SYNC.search(line)]
    assert len(syncs) == 1, f"{name}:{job_id} must run uv sync exactly once, found {syncs}"
    sync = syncs[0]
    assert "--frozen" in sync, f"{name}:{job_id} must sync with --frozen: {sync.strip()}"
    for extra in ("dev", "server"):
        assert f"--extra {extra}" in sync, f"{name}:{job_id} must sync --extra {extra}"
    pip_installs = [r for r in runs if re.search(r"\bpip3?\s+install\b", r)]
    assert not pip_installs, f"{name}:{job_id} must not pip install: {pip_installs}"


@pytest.mark.parametrize(("name", "job_id"), LOCKED_JOBS)
def test_in_scope_job_installs_uv_before_it_syncs(name: str, job_id: str) -> None:
    steps = _jobs(name)[job_id]["steps"]
    uv = [
        i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
    ]
    sync = [i for i, s in enumerate(steps) if LOCKED_SYNC.search(str(s.get("run", "")))]
    assert len(uv) == 1 and sync, f"{name}:{job_id} must install uv, then sync"
    assert uv[0] < sync[0], f"{name}:{job_id} must install uv before it syncs"


def test_matrix_jobs_sync_the_matrix_python() -> None:
    for name, job_id in (("ci.yml", "test"), ("ci.yml", "shard-union")):
        sync = next(r for r in _runs(_jobs(name)[job_id]) if LOCKED_SYNC.search(r))
        assert "--python ${{ matrix.python-version }}" in sync, f"{name}:{job_id}: {sync}"


def test_every_uv_sync_in_the_workflows_that_gate_a_change_is_frozen() -> None:
    for name, _ in LOCKED_JOBS:
        for job_id, job in _jobs(name).items():
            for run in _runs(job):
                for line in run.splitlines():
                    if LOCKED_SYNC.search(line):
                        assert "--frozen" in line, f"{name}:{job_id}: {line.strip()}"
