"""Receipt projection keeps S06 fault_type when the event records it."""

from __future__ import annotations

import json
from pathlib import Path

from verdict.orchestration.contracts import NodeState, WorkGraph, WorkNode
from verdict.orchestration.receipt import EventLog, build_run_receipt


def test_receipt_projects_fault_type(tmp_path: Path) -> None:
    graph = WorkGraph(
        goal="s06",
        nodes=(
            WorkNode(
                "a",
                "impl",
                owned_files=("pkg/a.py",),
                verification_command=("pytest", "-q", "tests/test_a.py"),
            ),
        ),
    )
    (tmp_path / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
    log = EventLog(tmp_path / "events.jsonl")
    log.emit("run_started", run_id="s06-run", goal="s06")
    log.emit(
        "dispatch",
        "a",
        attempt=1,
        route_id="cc/model",
        provider="cc",
        capacity_class="free",
        fault_injected=True,
        fault_type="worker_crash",
    )
    log.emit(
        "terminal",
        "a",
        attempt=1,
        ok=False,
        route_id="cc/model",
        fault_injected=True,
        fault_type="worker_crash",
        duration_seconds=0.1,
    )
    log.emit("node_state", "a", state=NodeState.TERMINAL_FAILURE.value)
    log.emit("run_finished", outcome="FAILED", reason="worker_crash")
    receipt = build_run_receipt(tmp_path)
    attempt = receipt["nodes"][0]["attempts"][0]
    assert attempt["fault_injected"] is True
    assert attempt["fault_type"] == "worker_crash"
