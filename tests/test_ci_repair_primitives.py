from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.ci_repair_repro import (
    CiAdmission,
    RepairPolicy,
    RepairPolicyError,
    reproduce_failure,
    rerun_checks,
)
from verdict.orchestration.ci_repair_store import (
    ensure_ci_repair_record,
    record_ci_repair_exhausted,
    start_ci_repair_attempt,
)
from verdict.orchestration.ci_repair_worktree import create_repair_worktree

HEAD = "a" * 40


def enabled() -> RepairPolicy:
    return RepairPolicy(ci=CiAdmission(repair=True))


def test_default_policy_refuses_each_mutation_primitive(tmp_path: Path) -> None:
    calls: list[Any] = []
    with pytest.raises(RepairPolicyError, match="repair_mutations_disabled"):
        reproduce_failure(["pytest", "-q"], cwd=tmp_path, command_exec=lambda *a: calls.append(a))
    with pytest.raises(RepairPolicyError, match="repair_mutations_disabled"):
        create_repair_worktree(
            repo=tmp_path,
            head_sha=HEAD,
            worktree_root=tmp_path / "wt",
            create=lambda *a: calls.append(a),
        )
    with pytest.raises(RepairPolicyError, match="repair_mutations_disabled"):
        rerun_checks([], previous_failures=1)
    with pytest.raises(RepairPolicyError, match="repair_mutations_disabled"):
        record_ci_repair_exhausted(
            tmp_path / "run", attempts_spent=2, attempts_cap=2, last_failure={"reason": "red"}
        )
    assert calls == []
    assert not (tmp_path / "run").exists()
    assert not (tmp_path / "wt").exists()


def test_reproduction_records_command_failure_and_digest(tmp_path: Path) -> None:
    result = reproduce_failure(
        ["pytest", "tests/test_x.py"],
        cwd=tmp_path,
        policy=enabled(),
        command_exec=lambda argv, cwd: (1, "assertion failed"),
    )
    assert result.exit_code == 1
    assert result.output_digest.startswith("sha256:")
    assert result.output_digest != "sha256:" + "0" * 64
    assert result.passed is False


def test_rerun_classifies_progress_and_regression() -> None:
    progress = rerun_checks(
        [{"name": "unit", "conclusion": "failure"}], previous_failures=2, policy=enabled()
    )
    regression = rerun_checks(
        [{"name": "unit", "conclusion": "failure"}, {"name": "lint", "conclusion": "failure"}],
        previous_failures=1,
        policy=enabled(),
    )
    assert progress.classification == "progress"
    assert regression.classification == "regression"
    assert progress.passed is False
    assert regression.passed is False


def test_repair_worktree_is_exact_head_and_deduplicated(tmp_path: Path) -> None:
    calls: list[tuple[str, Path]] = []

    def create(head: str, destination: Path) -> Path:
        calls.append((head, destination))
        destination.mkdir(parents=True)
        return destination

    first = create_repair_worktree(
        repo=tmp_path,
        head_sha=HEAD,
        worktree_root=tmp_path / "worktrees",
        policy=enabled(),
        create=create,
    )
    second = create_repair_worktree(
        repo=tmp_path,
        head_sha=HEAD,
        worktree_root=tmp_path / "worktrees",
        policy=enabled(),
        create=create,
    )
    assert first == second
    assert len(calls) == 1
    assert calls[0][0] == HEAD


def test_exhausted_record_keeps_spent_attempts_and_last_failure(tmp_path: Path) -> None:
    failure = {"head_sha": HEAD, "check": "unit", "exit_code": 1}
    run_dir = tmp_path / "run"
    ensure_ci_repair_record(run_dir, head_sha=HEAD, attempts_cap=2)
    start_ci_repair_attempt(run_dir)
    start_ci_repair_attempt(run_dir)
    outcome = record_ci_repair_exhausted(
        run_dir, attempts_spent=2, attempts_cap=2, last_failure=failure, policy=enabled()
    )
    assert outcome["status"] == "exhausted"
    assert outcome["attempts_spent"] == 2
    assert outcome["last_failure"] == failure
    assert outcome["passed"] is False
