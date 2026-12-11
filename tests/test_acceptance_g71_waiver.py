"""The G7.1 operator waiver is narrow: one gate, one variable, recorded as WAIVED."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import generate_gates_report as generator
from scripts import verify_gates
from scripts.verify_gates import (
    GATE_IDS,
    REPORT_NAME,
    WAIVER_ENV,
    GateValidationError,
    validate_gates,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_report(root: Path, statuses: dict[str, str]) -> None:
    gates = []
    for gate_id in GATE_IDS:
        path = f"checks/{gate_id}.txt"
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"evidence for {gate_id}\n", encoding="utf-8")
        gates.append({"id": gate_id, "status": statuses.get(gate_id, "PASS"), "evidence": [path]})
    report = {
        "schema_version": 1,
        "repository": "mrnicholasbcarter-code/verdict-core",
        "commit": "0" * 40,
        "gates": gates,
    }
    (root / REPORT_NAME).write_bytes(
        (json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    )


def test_waived_g71_counts_toward_release_only_while_the_variable_is_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_report(tmp_path, {"G7.1": "WAIVED"})
    monkeypatch.setenv(WAIVER_ENV, "true")

    summary = validate_gates(tmp_path)

    assert summary["waived"] == 1
    assert summary["passed"] == len(GATE_IDS) - 1
    assert summary["all_passed"] is True


@pytest.mark.parametrize("value", [None, "", "false", "TRUE", "1"])
def test_waived_g71_is_invalid_without_the_exact_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    _write_report(tmp_path, {"G7.1": "WAIVED"})
    if value is None:
        monkeypatch.delenv(WAIVER_ENV, raising=False)
    else:
        monkeypatch.setenv(WAIVER_ENV, value)

    with pytest.raises(GateValidationError, match="WAIVED"):
        validate_gates(tmp_path)


def test_no_other_gate_can_be_waived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_report(tmp_path, {"G7.3": "WAIVED"})
    monkeypatch.setenv(WAIVER_ENV, "true")

    with pytest.raises(GateValidationError, match=r"G7\.3 is WAIVED"):
        validate_gates(tmp_path)


def test_failed_g71_still_blocks_with_the_variable_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_report(tmp_path, {"G7.1": "FAIL"})
    monkeypatch.setenv(WAIVER_ENV, "true")

    assert validate_gates(tmp_path)["all_passed"] is False


def _quickstart_log(root: Path, last_result: str) -> generator.Gate:
    (root / "quickstart_test.log").write_text(f"probe failed\n{last_result}\n", encoding="utf-8")
    return generator.Gate(
        "G7.1", "The quickstart runs end to end", artifacts=("quickstart_test.log",)
    )


def test_generator_cli_reports_a_waived_g71(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _quickstart_log(tmp_path, "RESULT: WAIVED (VERDICT_ACCEPTANCE_WAIVE_G71=true)")
    monkeypatch.setenv(WAIVER_ENV, "true")

    assert generator.main(["--evidence-dir", str(tmp_path), "--repo-root", str(REPO_ROOT)]) == 0

    report = json.loads((tmp_path / REPORT_NAME).read_text(encoding="utf-8"))
    statuses = {gate["id"]: gate["status"] for gate in report["gates"]}
    assert statuses["G7.1"] == "WAIVED"
    assert list(statuses.values()).count("WAIVED") == 1
    assert "1 waived" in capsys.readouterr().err


def test_resolver_marks_a_waived_log_waived_only_when_waivable(tmp_path: Path) -> None:
    gate = _quickstart_log(tmp_path, "RESULT: WAIVED (VERDICT_ACCEPTANCE_WAIVE_G71=true)")

    assert generator._resolve_artifacts(gate, tmp_path, waivable=True).status == "WAIVED"
    assert generator._resolve_artifacts(gate, tmp_path).status == "FAIL"


def test_resolver_never_waives_a_plain_failure(tmp_path: Path) -> None:
    gate = _quickstart_log(tmp_path, "RESULT: FAIL (exit 1)")

    assert generator._resolve_artifacts(gate, tmp_path, waivable=True).status == "FAIL"


def test_waiver_applies_to_g71_only_and_needs_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(generator.WAIVER_ENV, raising=False)
    assert generator.waiver_active("G7.1") is False

    monkeypatch.setenv(generator.WAIVER_ENV, "true")
    assert generator.waiver_active("G7.1") is True
    assert generator.waiver_active("G7.2") is False
    assert generator.WAIVER_ENV == WAIVER_ENV


def test_quickstart_step_waives_only_through_the_variable_and_is_not_advisory() -> None:
    body = (REPO_ROOT / ".github/workflows/acceptance-gates.yml").read_text(encoding="utf-8")
    steps = [step for step in generator._workflow_steps(body) if "scripts/quickstart.py" in step]

    assert len(steps) == 1
    step = steps[0]
    assert "vars.VERDICT_ACCEPTANCE_WAIVE_G71" in step
    assert "set -o pipefail" in step
    assert "RESULT: WAIVED" in step
    assert "RESULT: FAIL" in step
    assert not generator._is_advisory(step)
    for name in ("Generate the gate report", "Verify the acceptance gates"):
        matched = [s for s in generator._workflow_steps(body) if name in s]
        assert len(matched) == 1 and "vars.VERDICT_ACCEPTANCE_WAIVE_G71" in matched[0]


# --- A failed quickstart is recorded, not fatal at its own step ---------------------
#
# The step records RESULT: FAIL and exits 0 so the evidence producers after it still
# run. That is only safe because the verify step has no condition and fails on the
# resulting G7.1 FAIL. These tests run the real step script against a stub quickstart.

QUICKSTART_STEP = "Record the quickstart (G7.1 evidence)"


def _job_steps() -> list[dict]:
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/acceptance-gates.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]["acceptance-gates"]["steps"]


def _run_quickstart_step(
    tmp_path: Path, stub: str, *, waive: str | None
) -> subprocess.CompletedProcess[str]:
    """Run the workflow's quickstart step script, as the job's shell does, on a stub."""

    step = next(s for s in _job_steps() if s.get("name") == QUICKSTART_STEP)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "evidence").mkdir()
    (tmp_path / "scripts" / "quickstart.py").write_text(stub, encoding="utf-8")
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    (shim / "python").chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8")
    env = {**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"}
    env.pop(WAIVER_ENV, None)
    if waive is not None:
        env[WAIVER_ENV] = waive
    return subprocess.run(
        ["bash", "-euo", "pipefail", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


FAILING_QUICKSTART = 'print("probe failed")\nprint("RESULT: FAIL (exit 1)")\nraise SystemExit(1)\n'
CRASHING_QUICKSTART = 'raise RuntimeError("boom")\n'
PASSING_QUICKSTART = 'print("ok")\nprint("RESULT: PASS")\n'


def _log(tmp_path: Path) -> str:
    return (tmp_path / "evidence" / "quickstart_test.log").read_text(encoding="utf-8")


def _last_result(log: str) -> str:
    return [line for line in log.splitlines() if line.startswith("RESULT:")][-1]


def _g71_gate() -> generator.Gate:
    return next(gate for gate in generator.GATES if gate.gate_id == "G7.1")


def _g71_status(tmp_path: Path) -> str:
    return generator._resolve_artifacts(
        _g71_gate(), tmp_path / "evidence", waivable=generator.waiver_active("G7.1")
    ).status


@pytest.mark.parametrize("stub", [FAILING_QUICKSTART, CRASHING_QUICKSTART])
def test_unwaived_quickstart_failure_is_recorded_and_does_not_stop_the_job(
    tmp_path: Path, stub: str
) -> None:
    done = _run_quickstart_step(tmp_path, stub, waive=None)

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)).startswith("RESULT: FAIL")
    assert _g71_status(tmp_path) == "FAIL"


@pytest.mark.parametrize("waive", ["false", "TRUE", ""])
def test_a_wrong_waiver_value_is_still_a_recorded_failure(tmp_path: Path, waive: str) -> None:
    done = _run_quickstart_step(tmp_path, FAILING_QUICKSTART, waive=waive)

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)).startswith("RESULT: FAIL")


def test_unwaived_quickstart_failure_makes_verification_fail_with_g71_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(WAIVER_ENV, raising=False)
    assert _run_quickstart_step(tmp_path, FAILING_QUICKSTART, waive=None).returncode == 0
    status = _g71_status(tmp_path)
    # Every other gate passes, so the only reason verification can fail is G7.1.
    _write_report(tmp_path, {"G7.1": status})

    assert status == "FAIL"
    assert verify_gates.main(["--evidence-dir", str(tmp_path), "--json"]) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["failed"] == 1 and summary["all_passed"] is False

    _write_report(tmp_path, {"G7.1": "PASS"})
    assert verify_gates.main(["--evidence-dir", str(tmp_path), "--json"]) == 0


def test_a_quickstart_that_crashes_without_a_result_line_is_fail_never_pass(tmp_path: Path) -> None:
    done = _run_quickstart_step(tmp_path, CRASHING_QUICKSTART, waive=None)

    assert done.returncode == 0, done.stderr
    assert "RESULT: PASS" not in _log(tmp_path)
    assert _g71_status(tmp_path) == "FAIL"


def test_a_quickstart_that_exits_zero_without_a_result_line_is_fail(tmp_path: Path) -> None:
    done = _run_quickstart_step(tmp_path, 'print("quiet")\n', waive=None)

    assert done.returncode == 0, done.stderr
    assert _g71_status(tmp_path) == "FAIL"


def test_a_late_failure_after_an_earlier_pass_line_is_fail(tmp_path: Path) -> None:
    stub = 'print("RESULT: PASS")\nraise SystemExit(3)\n'
    done = _run_quickstart_step(tmp_path, stub, waive=None)

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)).startswith("RESULT: FAIL")
    assert _g71_status(tmp_path) == "FAIL"


def test_a_passing_quickstart_is_unchanged(tmp_path: Path) -> None:
    done = _run_quickstart_step(tmp_path, PASSING_QUICKSTART, waive=None)

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)) == "RESULT: PASS"
    assert _g71_status(tmp_path) == "PASS"


@pytest.mark.parametrize("stub", [FAILING_QUICKSTART, CRASHING_QUICKSTART])
def test_waived_quickstart_failure_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub: str
) -> None:
    monkeypatch.setenv(WAIVER_ENV, "true")
    done = _run_quickstart_step(tmp_path, stub, waive="true")

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)).startswith("RESULT: WAIVED")
    assert _g71_status(tmp_path) == "WAIVED"


def test_steps_after_the_quickstart_are_not_skipped_and_the_verifier_is_unconditional() -> None:
    steps = _job_steps()
    names = [s.get("name", s.get("uses", "")) for s in steps]
    after = steps[names.index(QUICKSTART_STEP) + 1 :]
    quickstart = steps[names.index(QUICKSTART_STEP)]

    # The quickstart step must not fail the job: no `exit 1`, no advisory escape hatch.
    assert "exit 1" not in quickstart["run"]
    assert not generator._is_advisory(quickstart["run"])
    assert "continue-on-error" not in quickstart
    # Nothing downstream may be gated on a condition that could drop it, and nothing is advisory.
    assert [s["name"] for s in after if "if" in s and s["name"] != "Upload the evidence"] == []
    assert not any("continue-on-error" in s for s in steps)
    # The step exits 0 only because the verifier is last, unconditional, and fails on FAIL.
    verify = steps[-1]
    assert verify["name"] == "Verify the acceptance gates"
    assert "if" not in verify and "continue-on-error" not in verify
    assert "scripts/verify_gates.py" in verify["run"] and "|| true" not in verify["run"]
    assert names.index("Generate the gate report") < names.index("Verify the acceptance gates")


# A quickstart that dies mid-line leaves its output without a trailing newline. The
# recorded RESULT line must still start its own line, or an earlier RESULT: PASS wins.
UNTERMINATED_FAILURE = (
    'import sys\nsys.stdout.write("RESULT: PASS\\nprobing")\nsys.stdout.flush()\n'
    "raise SystemExit(1)\n"
)
UNTERMINATED_SIGKILL = (
    "import os, signal, sys\n"
    'sys.stdout.write("RESULT: PASS\\nprobing")\nsys.stdout.flush()\n'
    "os.kill(os.getpid(), signal.SIGKILL)\n"
)


@pytest.mark.parametrize("stub", [UNTERMINATED_FAILURE, UNTERMINATED_SIGKILL])
@pytest.mark.parametrize(
    ("waive", "expected"), [(None, "FAIL"), ("true", "WAIVED")], ids=["unwaived", "waived"]
)
def test_unterminated_quickstart_output_never_hides_the_recorded_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub: str, waive: str | None, expected: str
) -> None:
    if waive is None:
        monkeypatch.delenv(WAIVER_ENV, raising=False)
    else:
        monkeypatch.setenv(WAIVER_ENV, waive)
    done = _run_quickstart_step(tmp_path, stub, waive=waive)

    assert done.returncode == 0, done.stderr
    assert _last_result(_log(tmp_path)).startswith(f"RESULT: {expected}")
    assert _g71_status(tmp_path) == expected


def test_report_step_records_g71_fail_for_unterminated_output_and_the_verifier_rejects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job's report step then verify step, on the evidence the quickstart step wrote."""

    monkeypatch.delenv(WAIVER_ENV, raising=False)
    assert _run_quickstart_step(tmp_path, UNTERMINATED_FAILURE, waive=None).returncode == 0
    evidence = tmp_path / "evidence"

    generator.main(["--evidence-dir", str(evidence), "--repo-root", str(REPO_ROOT)])
    report = json.loads((evidence / REPORT_NAME).read_text(encoding="utf-8"))
    statuses = {gate["id"]: gate["status"] for gate in report["gates"]}
    capsys.readouterr()

    assert statuses["G7.1"] == "FAIL"
    assert verify_gates.main(["--evidence-dir", str(evidence), "--json"]) == 1
