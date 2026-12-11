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

REQUIRED_EXTRAS = ("dev", "server", "dashboard")

# Any pip install: pip, pip3, pip3.13, `python -m pip`.
PIP_INSTALL = re.compile(r"\bpip[0-9.]*\s+install\b")
# The editable flag, also inside a cluster of short flags (-e, -qe, -eq) or --editable.
EDITABLE_FLAG = re.compile(r"\s-[A-Za-z]*e[A-Za-z]*(?=\s|$)|\s--editable\b")
LOCKED_SYNC = re.compile(r"\buv\s+sync\b")
# A tool installed outside the lock: `uv tool install ruff==0.17.7`, `uvx ruff`.
TOOL_INSTALL = re.compile(r"\buv\s+tool\s+install\b|\buvx\b|\buv\s+tool\s+run\b")
# A run of one of the gate tools in command position: at the start of a line, after a
# shell separator, or after `uv run [flags]` / `python -m`. A tool name inside a string or
# a path (``'mypy'`` in a Python heredoc, ``.venv/bin/ruff``) is not a run.
TOOL_RUN = re.compile(
    r"(?:^|[;&|(]\s*|\buv\s+run\s+(?:-\S+\s+)*|\bpython3?\s+-m\s+)(?:ruff|mypy|pytest|vulture)(?![\w-])"
)
SHA_REF = re.compile(r"^[0-9a-f]{40}$")


def _lines(run: str) -> list[str]:
    """A run script's command lines: continuations joined, comments and blanks dropped."""
    joined = run.replace("\\\n", " ")
    return [
        ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")
    ]


def _job_lines(job: dict[str, Any]) -> list[str]:
    return [ln for step in job.get("steps", []) if "run" in step for ln in _lines(str(step["run"]))]


def _load(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded["jobs"]


def _workflow_files() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.glob("*.y*ml"))


def editable_pip_lines(job: dict[str, Any]) -> list[str]:
    return [ln for ln in _job_lines(job) if PIP_INSTALL.search(ln) and EDITABLE_FLAG.search(ln)]


def locked_job_problems(job: dict[str, Any]) -> list[str]:
    """Why a job that must install from the lock does not (empty when it does)."""
    problems: list[str] = []
    lines = _job_lines(job)
    syncs = [ln for ln in lines if LOCKED_SYNC.search(ln)]
    if len(syncs) != 1:
        return [f"must run uv sync exactly once, found {syncs}"]
    sync = syncs[0]
    if "--frozen" not in sync:
        problems.append(f"uv sync must be --frozen: {sync}")
    problems += [
        f"uv sync must install --extra {e}" for e in REQUIRED_EXTRAS if f"--extra {e}" not in sync
    ]
    problems += [f"installs outside the lock: {ln}" for ln in lines if PIP_INSTALL.search(ln)]
    problems += [
        f"installs a tool outside the lock: {ln}" for ln in lines if TOOL_INSTALL.search(ln)
    ]
    uses = [str(s.get("uses", "")) for s in job["steps"]]
    sync_at = next(
        i for i, s in enumerate(job["steps"]) if LOCKED_SYNC.search(str(s.get("run", "")))
    )
    setup = [i for i, u in enumerate(uses) if u.startswith("astral-sh/setup-uv@")]
    if len(setup) != 1 or setup[0] > sync_at:
        problems.append("must install uv with astral-sh/setup-uv before it syncs")
    else:
        ref = uses[setup[0]].split("@", 1)[1].split()[0]
        if not SHA_REF.match(ref):
            problems.append(f"setup-uv must be pinned by a full commit SHA, got {ref}")
        if not job["steps"][setup[0]].get("with", {}).get("version"):
            problems.append("setup-uv must pin the uv version (with: version:)")
    return problems


def unlocked_tool_jobs(jobs: dict[str, Any], name: str) -> list[str]:
    """Jobs outside LOCKED_JOBS that run a gate tool without syncing from the lock."""
    found = []
    for job_id, job in jobs.items():
        if (name, job_id) in LOCKED_JOBS:
            continue
        lines = _job_lines(job)
        if any(TOOL_RUN.search(ln) for ln in lines) and not any(
            LOCKED_SYNC.search(ln) for ln in lines
        ):
            found.append(f"{name}:{job_id}")
    return found


@pytest.mark.parametrize("name", _workflow_files())
def test_no_workflow_job_installs_the_project_with_pip_install_e(name: str) -> None:
    offenders = [
        f"{job_id}: {ln}" for job_id, job in _load(name).items() for ln in editable_pip_lines(job)
    ]
    assert not offenders, (
        f"{name} installs the project with pip install -e, which ignores uv.lock; "
        f"use `uv sync --frozen`: {offenders}"
    )


@pytest.mark.parametrize(("name", "job_id"), LOCKED_JOBS)
def test_in_scope_job_installs_from_the_lock(name: str, job_id: str) -> None:
    assert locked_job_problems(_load(name)[job_id]) == []


@pytest.mark.parametrize("name", _workflow_files())
def test_every_job_that_runs_a_gate_tool_syncs_from_the_lock(name: str) -> None:
    """A new job running ruff, mypy, pytest or vulture must be in LOCKED_JOBS or sync itself."""
    assert unlocked_tool_jobs(_load(name), name) == []


def test_matrix_jobs_sync_the_matrix_python() -> None:
    for name, job_id in (("ci.yml", "test"), ("ci.yml", "shard-union")):
        sync = next(ln for ln in _job_lines(_load(name)[job_id]) if LOCKED_SYNC.search(ln))
        assert "--python ${{ matrix.python-version }}" in sync, f"{name}:{job_id}: {sync}"


def lock_check_precedes_sync(lines: list[str]) -> bool:
    check = next(
        (i for i, ln in enumerate(lines) if re.search(r"\buv\s+lock\s+--check\b", ln)), None
    )
    sync = next((i for i, ln in enumerate(lines) if LOCKED_SYNC.search(ln)), None)
    return check is not None and sync is not None and check < sync


def test_lint_job_checks_the_lock_matches_pyproject_before_syncing() -> None:
    """`uv sync --frozen` trusts uv.lock; a stale lock must fail lint, not slip through."""
    assert lock_check_precedes_sync(_job_lines(_load("ci.yml")["lint"]))


def test_a_lock_check_after_the_sync_does_not_count() -> None:
    assert lock_check_precedes_sync(["uv lock --check", _SYNC])
    assert not lock_check_precedes_sync([_SYNC, "uv lock --check"])
    assert not lock_check_precedes_sync([_SYNC])


EXACT_VERSION = re.compile(r"^\d+\.\d+\.\d+$")


def unpinned_setup_uv_steps(jobs: dict[str, Any]) -> list[str]:
    """setup-uv steps whose `with: version:` is missing or not an exact x.y.z."""
    found = []
    for job_id, job in jobs.items():
        for step in job.get("steps", []):
            if not str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                continue
            version = str((step.get("with") or {}).get("version", ""))
            if not EXACT_VERSION.match(version):
                found.append(f"{job_id}: version={version!r}")
    return found


@pytest.mark.parametrize("name", _workflow_files())
def test_every_setup_uv_step_pins_an_exact_uv_version(name: str) -> None:
    """An unpinned setup-uv installs the newest uv, which then reads uv.lock."""
    assert unpinned_setup_uv_steps(_load(name)) == []


@pytest.mark.parametrize("version", ["", "latest", "0.13", ">=0.13.0", "0.13.x"])
def test_setup_uv_version_must_be_exact(version: str) -> None:
    step = (
        {"uses": "astral-sh/setup-uv@" + "a" * 40, "with": {"version": version}}
        if version
        else {"uses": "astral-sh/setup-uv@v7"}
    )
    assert unpinned_setup_uv_steps({"j": {"steps": [step]}})


def test_the_pinned_uv_version_is_the_same_in_every_workflow() -> None:
    versions = {
        str(step["with"]["version"])
        for name in _workflow_files()
        for job in _load(name).values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    }
    assert len(versions) == 1, versions


def test_lint_job_prints_the_ruff_version_before_it_runs_ruff() -> None:
    lines = _job_lines(_load("ci.yml")["lint"])
    version = next(i for i, ln in enumerate(lines) if re.search(r"\bruff\s+--version\b", ln))
    first_ruff = next(i for i, ln in enumerate(lines) if re.match(r"ruff\s+(check|format)\b", ln))
    assert version < first_ruff


def test_dependabot_updates_the_uv_lock_not_pip() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = [u["package-ecosystem"] for u in config["updates"]]
    assert "uv" in ecosystems and "pip" not in ecosystems, ecosystems


# Each of these once slipped past the plain `pip install -e` / `uv sync --frozen` checks.
_SYNC = "uv sync --frozen --extra dev --extra server --extra dashboard"
_UV_STEP = {"uses": "astral-sh/setup-uv@" + "a" * 40 + " # v7", "with": {"version": "0.13.13"}}


def _job(*runs: str, setup: dict[str, Any] | None = None) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [setup or _UV_STEP]
    steps += [{"run": r} for r in runs]
    return {"steps": steps}


@pytest.mark.parametrize(
    "line",
    [
        'pip install -qe ".[dev]"',
        'pip install -eq ".[dev]"',
        'pip install \\\n  -e ".[dev]"',
        'pip3.13 install -e ".[dev]"',
        'python -m pip install --editable ".[dev]"',
    ],
)
def test_editable_pip_is_detected_however_it_is_spelled(line: str) -> None:
    assert editable_pip_lines(_job(line))


def test_a_commented_out_editable_install_is_not_an_install() -> None:
    assert not editable_pip_lines(_job('# pip install -e ".[dev]"'))


@pytest.mark.parametrize(
    ("job", "needle"),
    [
        (_job(_SYNC, "uv tool install ruff==0.17.7"), "tool outside the lock"),
        (_job(_SYNC, "uvx ruff check ."), "tool outside the lock"),
        (_job(_SYNC, 'pip install ".[dev]"'), "outside the lock"),
        (_job("uv sync --frozen --extra dev --extra server"), "--extra dashboard"),
        (_job("uv sync --extra dev --extra server --extra dashboard"), "--frozen"),
        (
            _job(_SYNC, setup={"uses": "astral-sh/setup-uv@v7", "with": {"version": "0.13.13"}}),
            "full commit SHA",
        ),
        (_job(_SYNC, setup={"uses": _UV_STEP["uses"]}), "pin the uv version"),
    ],
)
def test_locked_job_checker_rejects_each_bypass(job: dict[str, Any], needle: str) -> None:
    assert any(needle in p for p in locked_job_problems(job)), locked_job_problems(job)


def test_locked_job_checker_accepts_a_correct_job() -> None:
    assert locked_job_problems(_job(_SYNC)) == []


def test_a_new_job_that_runs_a_gate_tool_outside_locked_jobs_is_flagged() -> None:
    jobs = {"new-lint": _job('pip install ".[dev]"', "ruff check .")}
    assert unlocked_tool_jobs(jobs, "ci.yml") == ["ci.yml:new-lint"]
    assert unlocked_tool_jobs({"ok": _job(_SYNC, "uv run mypy verdict")}, "ci.yml") == []
