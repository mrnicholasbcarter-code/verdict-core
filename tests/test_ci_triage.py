"""CI triage separates infra, flake, code and fail-closed stops."""

from __future__ import annotations

from verdict.orchestration.ci_repair_classify import FailureJob
from verdict.orchestration.ci_triage import triage_ci_failures


def test_timed_out_job_is_infra() -> None:
    result = triage_ci_failures(
        [FailureJob("test", "TIMED_OUT", "", ())], touched=("verdict/story_run.py",)
    )
    assert result.category == "infra"
    assert result.action == "rerun"
    assert result.reason == "infra"


def test_known_flake_is_flake_not_code() -> None:
    result = triage_ci_failures(
        [
            FailureJob(
                "test", "failure", "FAILED tests/test_relay.py::test_flake - TimeoutError\n", ()
            )
        ],
        touched=("tests/test_relay.py",),
        flakes=({"job": "test", "test": "tests/test_relay.py::test_flake", "issue": 1475},),
    )
    assert result.category == "flake"
    assert result.action == "rerun"


def test_lint_in_touched_file_is_code() -> None:
    result = triage_ci_failures(
        [FailureJob("lint", "failure", "verdict/story_run.py:12:5: F401 unused import\n", ())],
        touched=("verdict/story_run.py",),
    )
    assert result.category == "code"
    assert result.action == "repair"


def test_missing_jobs_or_touched_fail_closed() -> None:
    assert triage_ci_failures(None, touched=("a.py",)).reason == "missing_jobs"
    assert triage_ci_failures([], touched=("a.py",)).category == "stop"
    assert (
        triage_ci_failures(
            [FailureJob("lint", "failure", "a.py:1:1: F401 unused\n", ())], touched=None
        ).reason
        == "missing_touched"
    )


def test_missing_job_fields_fail_closed() -> None:
    result = triage_ci_failures([FailureJob("", "failure", "log", ())], touched=("a.py",))
    assert result.category == "stop"
    assert result.reason == "missing_job_fields"
    empty_conclusion = triage_ci_failures([FailureJob("lint", "", "log", ())], touched=("a.py",))
    assert empty_conclusion.reason == "missing_job_fields"


def test_secret_class_stops_rather_than_repair() -> None:
    result = triage_ci_failures(
        [FailureJob("security", "failure", "secret found", ())], touched=("verdict/story_run.py",)
    )
    assert result.category == "stop"
    assert result.action == "stop"


def test_triage_rejects_malformed_log_failed_steps_and_touched() -> None:
    bad_log = triage_ci_failures([FailureJob("lint", "failure", None, ())], touched=("a.py",))  # type: ignore[arg-type]
    assert bad_log.category == "stop"
    assert bad_log.reason == "missing_job_fields"

    bad_steps = triage_ci_failures(
        [FailureJob("lint", "failure", "log", "step")], touched=("a.py",)
    )  # type: ignore[arg-type]
    assert bad_steps.category == "stop"
    assert bad_steps.reason == "missing_job_fields"

    bad_touched = triage_ci_failures([FailureJob("lint", "failure", "log", ())], touched="a.py")  # type: ignore[arg-type]
    assert bad_touched.category == "stop"
    assert bad_touched.reason == "missing_touched"
