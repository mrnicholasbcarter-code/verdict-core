"""Deterministic CI repair classification: parsers, scope, mixed stops."""

from __future__ import annotations

from pathlib import Path

from verdict.orchestration.ci_repair_classify import (
    FailureJob,
    classify_failures,
    load_known_flakes,
    parse_mypy,
    parse_pytest,
    parse_ruff,
)


def test_known_flaky_registry_seeds_issue_1475() -> None:
    root = Path(__file__).resolve().parents[1]
    flakes = load_known_flakes(root)
    assert any(item.get("issue") == 1475 for item in flakes)


def test_parse_ruff_mypy_and_pytest_locations() -> None:
    ruff = parse_ruff("verdict/story_run.py:12:5: F401 unused import\n")
    mypy = parse_mypy("verdict/story_run.py:20: error: Incompatible types\n")
    pytest = parse_pytest(
        "FAILED tests/test_widget.py::test_ok - AssertionError\n"
        "tests/test_widget.py:8: AssertionError\n"
        "pkg/widget.py:4: in helper\n"
    )
    assert ruff == (("verdict/story_run.py", 12, 5, "F401"),)
    assert mypy == (("verdict/story_run.py", 20, "Incompatible types"),)
    assert ("tests/test_widget.py", "test_ok") in pytest.failed
    assert "pkg/widget.py" in pytest.frames


def test_unparseable_log_is_unattributable() -> None:
    verdict = classify_failures(
        [FailureJob("lint", "failure", "something went wrong", ())],
        touched=("verdict/story_run.py",),
    )
    assert verdict.action == "stop"
    assert verdict.reason == "unattributable"


def test_lint_in_touched_file_is_repair() -> None:
    verdict = classify_failures(
        [FailureJob("lint", "failure", "verdict/story_run.py:12:5: F401 unused import\n", ())],
        touched=("verdict/story_run.py",),
    )
    assert verdict.action == "repair"
    assert verdict.reason == "repair"


def test_untouched_file_is_out_of_scope() -> None:
    verdict = classify_failures(
        [FailureJob("lint", "failure", "verdict/api.py:1:1: F401 unused\n", ())],
        touched=("verdict/story_run.py",),
    )
    assert verdict.action == "stop"
    assert verdict.reason == "out_of_scope"


def test_protected_path_stops() -> None:
    verdict = classify_failures(
        [FailureJob("lint", "failure", ".github/workflows/ci.yml:1:1: F401 unused\n", ())],
        touched=(".github/workflows/ci.yml",),
    )
    assert verdict.action == "stop"
    assert verdict.reason == "protected_path"


def test_timed_out_job_is_rerun() -> None:
    verdict = classify_failures(
        [FailureJob("test", "TIMED_OUT", "", ())], touched=("verdict/story_run.py",)
    )
    assert verdict.action == "rerun"
    assert verdict.reason == "infra"


def test_known_flake_is_rerun() -> None:
    verdict = classify_failures(
        [
            FailureJob(
                "test", "failure", "FAILED tests/test_relay.py::test_flake - TimeoutError\n", ()
            )
        ],
        touched=("tests/test_relay.py",),
        flakes=({"job": "test", "test": "tests/test_relay.py::test_flake", "issue": 1475},),
    )
    assert verdict.action == "rerun"
    assert verdict.reason == "flake"


def test_security_job_is_secret_class_and_mixed_stops() -> None:
    secret = classify_failures(
        [FailureJob("security", "failure", "secret found", ())], touched=("verdict/story_run.py",)
    )
    mixed = classify_failures(
        [
            FailureJob("lint", "failure", "verdict/story_run.py:12:5: F401 unused import\n", ()),
            FailureJob("security", "failure", "secret found", ()),
        ],
        touched=("verdict/story_run.py",),
    )
    assert secret.reason == "secret_class"
    assert mixed.action == "stop"
    assert mixed.reason == "secret_class"


def test_touched_source_breaking_untouched_test_is_repair() -> None:
    verdict = classify_failures(
        [
            FailureJob(
                "test",
                "failure",
                "FAILED tests/test_widget.py::test_ok - AssertionError\n"
                "pkg/widget.py:4: in helper\n",
                (),
            )
        ],
        touched=("pkg/widget.py",),
    )
    assert verdict.action == "repair"
    assert verdict.reason == "repair"


def test_base_red_and_process_gate_stop() -> None:
    base = classify_failures(
        [FailureJob("lint", "failure", "verdict/story_run.py:12:5: F401 unused import\n", ())],
        touched=("verdict/story_run.py",),
        base_red_jobs=("lint",),
    )
    process = classify_failures(
        [FailureJob("lint", "failure", "check_doc_links failed\n", ("definition-of-done",))],
        touched=("verdict/story_run.py",),
    )
    assert base.reason == "base_red"
    assert process.reason == "out_of_scope"
