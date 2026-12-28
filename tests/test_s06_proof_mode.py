"""Proof-mode flags on orchestrate and closeout fail closed without required inputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from verdict.closeout.cli import EXIT_OTHER, _proof_mode_measurements
from verdict.orchestration.cli import _validate_proof_mode
from verdict.orchestration.s06_metrics import METRIC_NAMES


def test_orchestrate_fault_requires_proof_mode() -> None:
    args = argparse.Namespace(proof_mode=False, fault="worker_crash", measurement_output=None)
    assert _validate_proof_mode(args) is not None


def test_orchestrate_proof_mode_accepts_measurement_file(tmp_path: Path) -> None:
    args = argparse.Namespace(
        proof_mode=True, fault=None, measurement_output=str(tmp_path / "m.json")
    )
    assert _validate_proof_mode(args) is None


def test_closeout_proof_mode_requires_measurement_file() -> None:
    args = argparse.Namespace(proof_mode=True, measurement_output=None)
    assert _proof_mode_measurements(args) == EXIT_OTHER


def test_closeout_proof_mode_reads_all_metrics(tmp_path: Path) -> None:
    path = tmp_path / "measurements.json"
    metrics = {name: 0 for name in METRIC_NAMES}
    path.write_text(json.dumps({"metrics": metrics}), encoding="utf-8")
    args = argparse.Namespace(proof_mode=True, measurement_output=str(path))
    assert _proof_mode_measurements(args) == 0


def test_closeout_proof_mode_rejects_missing_metric(tmp_path: Path) -> None:
    path = tmp_path / "measurements.json"
    path.write_text(json.dumps({"metrics": {"issue_to_ready_seconds": 1}}), encoding="utf-8")
    args = argparse.Namespace(proof_mode=True, measurement_output=str(path))
    assert _proof_mode_measurements(args) == EXIT_OTHER


def test_closeout_proof_mode_rejects_null_intervention_counts(tmp_path: Path) -> None:
    path = tmp_path / "measurements.json"
    metrics = {name: 0 for name in METRIC_NAMES}
    metrics["interventions_manual"] = None
    path.write_text(json.dumps({"metrics": metrics}), encoding="utf-8")
    args = argparse.Namespace(proof_mode=True, measurement_output=str(path))
    assert _proof_mode_measurements(args) == EXIT_OTHER


def test_closeout_proof_mode_rejects_any_null_metric(tmp_path: Path) -> None:
    path = tmp_path / "measurements.json"
    metrics = {name: 0 for name in METRIC_NAMES}
    metrics["issue_to_ready_seconds"] = None
    path.write_text(json.dumps({"metrics": metrics}), encoding="utf-8")
    args = argparse.Namespace(proof_mode=True, measurement_output=str(path))
    assert _proof_mode_measurements(args) == EXIT_OTHER
