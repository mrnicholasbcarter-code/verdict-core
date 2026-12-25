"""Durable CI repair accounting: digest, lock, attempt bound, crash resume."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from verdict.orchestration.ci_repair_store import (
    CiRepairLock,
    CiRepairRecordError,
    ensure_ci_repair_record,
    load_ci_repair_record,
    start_ci_repair_attempt,
)

HEAD = "a" * 40


def test_ensure_writes_digest_bound_record_in_run_dir(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    record = ensure_ci_repair_record(run_dir, head_sha=HEAD, attempts_cap=2)
    assert record["attempts"] == 0
    assert record["attempts_cap"] == 2
    assert record["records"][0]["head"] == HEAD
    assert (run_dir / "ci_repair.json").is_file()
    assert (run_dir / "ci_repair.sha256").is_file()
    assert not (cwd / "ci_repair.json").exists()
    loaded = load_ci_repair_record(run_dir)
    assert loaded == record


def test_tampered_record_fails_closed(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ensure_ci_repair_record(run_dir, head_sha=HEAD)
    (run_dir / "ci_repair.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(CiRepairRecordError, match="record_invalid"):
        load_ci_repair_record(run_dir)


def test_attempt_cap_cannot_be_raised_above_two(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with pytest.raises(CiRepairRecordError, match="attempts_cap"):
        ensure_ci_repair_record(run_dir, head_sha=HEAD, attempts_cap=3)
    assert not (run_dir / "ci_repair.json").exists()


def test_started_attempt_survives_reload_and_is_not_reset(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ensure_ci_repair_record(run_dir, head_sha=HEAD)
    started = start_ci_repair_attempt(run_dir)
    assert started["attempts"] == 1
    assert started["attempt_state"] == "started"
    again = load_ci_repair_record(run_dir)
    assert again["attempts"] == 1
    second = start_ci_repair_attempt(run_dir)
    assert second["attempts"] == 2
    with pytest.raises(CiRepairRecordError, match="attempts_exhausted"):
        start_ci_repair_attempt(run_dir)
    assert load_ci_repair_record(run_dir)["attempts"] == 2


def test_second_lock_holder_changes_nothing(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ensure_ci_repair_record(run_dir, head_sha=HEAD)
    before = (run_dir / "ci_repair.json").read_bytes()
    holder = CiRepairLock(run_dir)
    holder.__enter__()
    try:
        with pytest.raises(CiRepairRecordError, match="loop_locked"):
            CiRepairLock(run_dir).__enter__()
        with pytest.raises(CiRepairRecordError, match="loop_locked"):
            start_ci_repair_attempt(run_dir)
        assert (run_dir / "ci_repair.json").read_bytes() == before
    finally:
        holder.__exit__(None, None, None)
    start_ci_repair_attempt(run_dir)
    assert load_ci_repair_record(run_dir)["attempts"] == 1


def test_diagnose_persists_accounting_without_spending_an_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.ci_repair_evidence import diagnose_red_ci
    from verdict.orchestration.deliver_publish import CommandResult

    monkeypatch.chdir(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    class Runner:
        def __call__(self, argv: object, cwd: Path | None) -> CommandResult:
            args = [str(item) for item in argv]  # type: ignore[union-attr]
            if args[:2] == ["gh", "api"] and "check-runs" in args[2]:
                payload = {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 11,
                            "name": "lint",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_sha": HEAD,
                        }
                    ],
                }
                return CommandResult(0, json.dumps(payload), "")
            if args[:2] == ["gh", "api"] and args[2].endswith("/logs"):
                return CommandResult(0, "src/app.py:1:1: F401 unused\n", "")
            if args[:2] == ["gh", "api"] and "/actions/jobs/" in args[2]:
                return CommandResult(0, json.dumps({"steps": []}), "")
            if args[:3] == ["git", "diff", "--name-only"]:
                return CommandResult(0, "src/app.py\n", "")
            return CommandResult(1, "", "unexpected")

    diagnose_red_ci(
        Runner(), head_sha=HEAD, repository="acme/widgets", run_dir=run_dir, attempts_cap=0
    )
    record = load_ci_repair_record(run_dir)
    assert record["attempts"] == 0
    assert record["attempts_cap"] == 0
    assert record["head_sha"] == HEAD
    assert not (tmp_path / "ci_repair.json").exists()


def test_attempt_count_never_exceeds_two(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ensure_ci_repair_record(run_dir, head_sha=HEAD, attempts_cap=2)
    for _ in range(5):
        try:
            start_ci_repair_attempt(run_dir)
        except CiRepairRecordError as exc:
            assert exc.code == "attempts_exhausted"
    assert load_ci_repair_record(run_dir)["attempts"] == 2


def test_killed_lock_holder_releases_lock_and_keeps_spent_attempts(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ensure_ci_repair_record(run_dir, head_sha=HEAD)
    start_ci_repair_attempt(run_dir)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "from pathlib import Path\n"
            "from verdict.orchestration.ci_repair_store import CiRepairLock\n"
            "lock = CiRepairLock(Path(sys.argv[1]))\n"
            "lock.__enter__()\n"
            "print('locked', flush=True)\n"
            "time.sleep(30)\n",
            str(run_dir),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(CiRepairRecordError, match="loop_locked"):
            start_ci_repair_attempt(run_dir)
    finally:
        holder.kill()
        holder.wait(timeout=5)
    again = start_ci_repair_attempt(run_dir)
    assert again["attempts"] == 2
