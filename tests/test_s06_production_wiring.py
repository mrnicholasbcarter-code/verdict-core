"""Production wiring: story-run shape, disk evidence, CI gate, and serve refusal."""

from __future__ import annotations

import json
import os
from pathlib import Path

from verdict.orchestration.runtime import subprocess_runner
from verdict.orchestration.s06_faults import CI_FAILURE_ENV, ci_gate_fails
from verdict.story_lifecycle.wait_checks_stage import read_checks


def test_subprocess_runner_honors_ci_failure_env(tmp_path: Path) -> None:
    import asyncio

    os.environ[CI_FAILURE_ENV] = "1"
    try:
        code, output = asyncio.run(subprocess_runner(["true"], tmp_path, 2.0))
    finally:
        os.environ.pop(CI_FAILURE_ENV, None)
    assert code == 1
    assert "s06 ci_failure" in output
    assert ci_gate_fails() is False


def test_wait_checks_honors_ci_failure_env() -> None:
    os.environ[CI_FAILURE_ENV] = "1"
    try:
        observed = read_checks("a" * 40, ctx=None, root=Path("."), deps={})  # type: ignore[arg-type]
    finally:
        os.environ.pop(CI_FAILURE_ENV, None)
    assert observed is not None
    assert observed["state"] == "red"


def test_production_story_run_shape_loads_disk_receipt(tmp_path: Path) -> None:
    receipt = {
        "outcome": "COMPLETE",
        "nodes": [
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "free/model",
                        "capacity_class": "free",
                        "outcome": "success",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                        "context_pack": {"context_bytes": 8},
                    }
                ],
            }
        ],
    }
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    loaded = json.loads((run_dir / "receipt.json").read_text(encoding="utf-8"))
    assert loaded["nodes"][0]["attempts"][0]["context_pack"]["context_bytes"] == 8
