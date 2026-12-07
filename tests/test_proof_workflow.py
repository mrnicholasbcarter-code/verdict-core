"""Tests for the proof workflow, its contract and its documentation (issue #1307).

They read ``.github/workflows/proof.yml``, ``proof/contract.yaml`` and
``proof/README.md`` as files, so a workflow edited without the contract (or the
reverse) fails here, before CI.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.proof.contract import load_contract

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "proof.yml"
CONTRACT = ROOT / "proof" / "contract.yaml"
README = ROOT / "proof" / "README.md"

# The steps of the single `proof-full` job on origin/main (34c10464), up to the one that
# runs the proof. Every leg repeats them, so a leg runs the dependency set, the tools and
# the history depth the single job ran with.
RECORDED_SETUP_STEPS: list[dict[str, Any]] = [
    {"uses": "actions/checkout@v7", "with": {"fetch-depth": 0}},
    {
        "name": "Set up Python",
        "uses": "actions/setup-python@v7",
        "with": {"python-version": "3.13", "cache": "pip"},
    },
    {"name": "Install uv", "uses": "astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78"},
    {"name": "Install dependencies", "run": "uv sync --extra dev --extra server --extra dashboard"},
    {"name": "Install Semgrep CE (isolated tool, not in the project venv)", "run": None},
    {"name": "Install build tooling", "run": "uv pip install build"},
]
RECORDED_SEMGREP_RUN = 'uv tool install semgrep\nuv tool dir --bin >> "$GITHUB_PATH"\n'
RECORDED_PROOF_FLAGS = [
    "--mode full",
    "--no-cache",
    "--otel",
    "--targets tests/test_proof_pipeline.py",
]


def _workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _jobs() -> dict[str, dict[str, Any]]:
    jobs = _workflow()["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _shards() -> int:
    declared = load_contract(CONTRACT).shards
    assert declared is not None
    return declared


def _step_text(step: dict[str, Any]) -> str:
    return str(step.get("run", ""))


def _proof_step(job: dict[str, Any]) -> dict[str, Any]:
    steps = [s for s in job["steps"] if "scripts/proof/run.py" in _step_text(s)]
    assert len(steps) == 1
    return steps[0]


def test_the_leg_job_exists_and_the_matrix_lists_exactly_the_declared_legs() -> None:
    jobs = _jobs()
    assert "proof-shard" in jobs
    strategy = jobs["proof-shard"]["strategy"]
    assert strategy["matrix"]["shard"] == list(range(1, _shards() + 1))
    assert set(strategy["matrix"]) == {"shard"}
    assert strategy["fail-fast"] is False


def test_the_leg_job_waits_for_nothing_and_is_time_bounded() -> None:
    jobs = _jobs()
    assert "proof-shard" in jobs
    leg = jobs["proof-shard"]
    assert "needs" not in leg
    assert isinstance(leg["timeout-minutes"], int)
    assert 0 < leg["timeout-minutes"] < 360


def test_the_aggregate_is_named_proof_full_and_always_runs() -> None:
    jobs = _jobs()
    assert "proof-full" in jobs
    aggregate = jobs["proof-full"]
    assert aggregate.get("name", "proof-full") == "proof-full"
    assert _needs(aggregate) == ["proof-shard"]
    assert str(aggregate["if"]).strip() == "always()"
    assert isinstance(aggregate["timeout-minutes"], int)
    assert 0 < aggregate["timeout-minutes"] < 360


def test_the_leg_uploads_its_files_even_after_a_failure_and_can_be_re_run() -> None:
    jobs = _jobs()
    assert "proof-shard" in jobs
    uploads = [
        s
        for s in jobs["proof-shard"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    upload = uploads[0]
    assert upload["uses"] == "actions/upload-artifact@v7"
    assert str(upload["if"]).strip() == "always()"
    assert upload["with"]["overwrite"] is True
    assert upload["with"]["name"] == "proof-shard-${{ matrix.shard }}"
    assert upload["with"]["path"] == "proof-shard-${{ matrix.shard }}/"
    assert upload["with"]["if-no-files-found"] == "warn"


def test_every_leg_repeats_the_setup_the_single_job_had() -> None:
    jobs = _jobs()
    assert "proof-shard" in jobs
    steps = jobs["proof-shard"]["steps"]
    for recorded, actual in zip(RECORDED_SETUP_STEPS, steps, strict=False):
        for key, value in recorded.items():
            if key == "run" and value is None:
                assert actual["run"] == RECORDED_SEMGREP_RUN
            elif key == "uses" and "setup-uv" in value:
                assert actual["uses"].startswith(value)
            else:
                assert actual.get(key) == value, (recorded.get("name"), key)
    assert len(steps) >= len(RECORDED_SETUP_STEPS) + 1


def test_every_leg_runs_the_proof_with_todays_flags_and_its_own_index() -> None:
    jobs = _jobs()
    assert "proof-shard" in jobs
    step = _proof_step(jobs["proof-shard"])
    assert step["env"]["PYTEST_ADDOPTS"] == "-p xdist -n auto"
    command = " ".join(step["run"].replace("\\\n", " ").split())
    assert command.startswith("uv run python scripts/proof/run.py")
    for flag in RECORDED_PROOF_FLAGS:
        assert flag in command
    assert "--shard ${{ matrix.shard }}" in command
    assert "--report proof-shard-${{ matrix.shard }}/proof-report-full.json" in command
    assert command.endswith("--json")
    assert "--llm-boundary" not in command


def test_the_aggregate_downloads_the_legs_and_runs_the_aggregate_script() -> None:
    jobs = _jobs()
    assert "proof-full" in jobs
    steps = jobs["proof-full"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    setup = next(s for s in steps if str(s.get("uses", "")).startswith("actions/setup-python@"))
    assert setup["with"]["python-version"] == "3.13"
    deps = next(s for s in steps if "uv sync" in _step_text(s))
    assert deps["run"] == "uv sync --extra dev --extra server --extra dashboard"
    download = next(
        s for s in steps if str(s.get("uses", "")).startswith("actions/download-artifact@")
    )
    assert download["uses"] == "actions/download-artifact@v8"
    assert download["with"]["pattern"] == "proof-shard-*"
    assert download["with"]["path"] == "proof-legs"
    assert download.get("continue-on-error") is True
    assert download["with"].get("merge-multiple") in (None, False)
    run = next(s for s in steps if "scripts/proof/aggregate.py" in _step_text(s))
    command = " ".join(run["run"].replace("\\\n", " ").split())
    assert "--reports proof-legs" in command
    assert '--leg-result "${{ needs.proof-shard.result }}"' in command
    assert '--expected-sha "$GITHUB_SHA"' in command
    assert "--report proof-report-full.json" in command
    assert "--json" in command
    assert "PYTEST_ADDOPTS" not in str(run.get("env", {}))


def test_the_aggregate_uploads_the_merged_report_even_when_it_failed() -> None:
    jobs = _jobs()
    assert "proof-full" in jobs
    uploads = [
        s
        for s in jobs["proof-full"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    assert str(uploads[0]["if"]).strip() == "always()"
    assert uploads[0]["with"]["name"] == "proof-report-full"
    assert uploads[0]["with"]["path"] == "proof-report-full.json"
    # "Re-run all jobs" uploads the merged report again into the same run.
    assert uploads[0]["with"]["overwrite"] is True


def test_the_targeted_job_is_kept_and_nothing_waits_on_it() -> None:
    jobs = _jobs()
    assert "proof-targeted" in jobs
    for name, job in jobs.items():
        assert "proof-targeted" not in _needs(job), name


def test_the_matrix_freshness_job_is_still_there() -> None:
    assert "proof-matrix-freshness" in _jobs()


_PROTECTION_NEEDLES = ("required_status_checks", "/protection")

# ``gh api`` is a GET unless it is given a method other than GET or a body flag
# (``-f``, ``-F``, ``--field``, ``--raw-field``, ``--input`` turn it into a POST).
_WRITE_METHOD = re.compile(r"(?i)(?:-X|--method)[\s=\"',\[\]()]*(?!GET\b)[A-Za-z]")
_WRITE_VERB = re.compile(r"\b(?:PATCH|PUT|POST|DELETE)\b|\.(?:patch|put|post|delete)\(")
_BODY_FLAG = re.compile(r"(?:--(?:raw-)?field|--input)\b|(?<![\w-])-[fF](?![\w-])")


def _writes_branch_protection(text: str) -> bool:
    """True when ``text`` names the protection endpoints and can change them.

    Naming the endpoint is not a write: ``verdict/closeout/onmain.py`` reads the required
    checks with a bare ``gh api`` GET. A file that also carries a write method or a body
    flag is a write, whatever it is called.
    """
    if not any(n in text for n in _PROTECTION_NEEDLES):
        return False
    return bool(_WRITE_METHOD.search(text) or _WRITE_VERB.search(text) or _BODY_FLAG.search(text))


@pytest.mark.parametrize(
    "text",
    [
        "run: gh api -X PATCH repos/o/r/branches/main/protection/required_status_checks",
        'argv = ("gh", "api", "--method", "PUT", "repos/o/r/branches/main/protection")',
        'argv = ["gh", "api", "-XDELETE", "repos/o/r/branches/main/protection"]',
        "gh api --method=patch repos/o/r/branches/main/protection/required_status_checks",
        "gh api repos/o/r/branches/main/protection/required_status_checks --input body.json",
        "gh api repos/o/r/branches/main/protection/required_status_checks -f strict=true",
        'argv = ("gh", "api", "repos/o/r/branches/main/protection", "-F", "x=1")',
        'requests.post(url + "/protection/required_status_checks")',
        'requests.request("PUT", url + "/protection")',
    ],
)
def test_a_protection_write_is_detected(text: str) -> None:
    assert _writes_branch_protection(text)


@pytest.mark.parametrize(
    "text",
    [
        'argv = ("gh", "api", "repos/{owner}/{repo}/branches/main/protection/required_status_checks")',
        "gh api --method GET repos/o/r/branches/main/protection/required_status_checks",
        "gh api -X GET repos/o/r/branches/main/protection/required_status_checks",
        'argv = ("gh", "api", "--paginate", "x", "--jq", ".a")  # no endpoint named here',
        "gh api -X PATCH repos/o/r/issues/1",
    ],
)
def test_a_protection_read_or_unrelated_write_is_not_flagged(text: str) -> None:
    assert not _writes_branch_protection(text)


def test_no_workflow_or_script_writes_branch_protection() -> None:
    candidates = [*(ROOT / ".github").rglob("*.yml"), *(ROOT / "scripts").rglob("*.py")]
    candidates += list((ROOT / "verdict").rglob("*.py"))
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in candidates
        if _writes_branch_protection(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert offenders == []


# ---------------------------------------------------------------------------
# proof/README.md: the legs, the aggregate and the operator's commands
# ---------------------------------------------------------------------------


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def test_the_readme_gives_the_operator_the_apply_read_back_and_rollback_commands() -> None:
    text = _readme()
    assert "`proof-full`" in text
    assert "gh api -X PATCH" in text
    assert "branches/main/protection/required_status_checks" in text
    assert '{"context": "ci-ok", "app_id": 15368}' in text
    assert '{"context": "osv-security / osv-scan", "app_id": 15368}' in text
    assert '{"context": "proof-full", "app_id": 15368}' in text
    assert "--jq" in text
    block = text[text.index("### Rollback") :].split("```")[1]
    assert '"ci-ok"' in block and '"osv-security / osv-scan"' in block
    assert '"proof-full"' not in block


def test_the_readme_says_the_operator_applies_them_after_the_aggregate_is_green_on_main() -> None:
    text = " ".join(_readme().split())
    assert "operator" in text
    assert re.search(r"(?i)green on main", text)
    assert re.search(r"(?i)no (task|automation|workflow|script)[^.]*appl", text)


def test_the_readme_documents_the_legs_the_timing_gate_the_aggregate_and_local_runs() -> None:
    text = " ".join(_readme().split())
    for needle in (
        "--shard",
        "unit_timing",
        "shard_aggregate",
        "`shards`",
        "Re-run all jobs",
        "modes.full.shards",
        "ids-",
        "JUnit",
        "env_clear",
        "-p no:xdist",
    ):
        assert needle in text, needle
    assert re.search(r"(?i)local runs? (are|is) unsharded", text)
    for check in ("A0", "A1", "A2", "A3", "A4", "A5", "A6"):
        assert check in text, check


def test_the_readme_still_documents_the_unsharded_local_entry_point() -> None:
    assert "python scripts/proof/run.py --mode full --no-cache" in _readme()
