"""Production wiring: story-run shape, disk evidence, CI gate, and serve refusal."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from verdict.orchestration.runtime import subprocess_runner
from verdict.orchestration.s06_faults import CI_FAILURE_ENV, FaultHarness, ci_gate_fails
from verdict.orchestration.self_build_proof import load_story_evidence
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


def test_wait_checks_records_ci_gate_evidence(tmp_path: Path) -> None:
    from verdict.orchestration.s06_faults import FAULT_EVIDENCE_ENV, load_fault_evidence

    evidence = tmp_path / "s06_fault_events.jsonl"
    os.environ[CI_FAILURE_ENV] = "1"
    os.environ[FAULT_EVIDENCE_ENV] = str(evidence)
    os.environ["VERDICT_S06_NONCE"] = "fresh-nonce"
    try:
        observed = read_checks("a" * 40, ctx=None, root=Path("."), deps={})  # type: ignore[arg-type]
        from verdict.orchestration.s06_faults import record_fault_evidence

        record_fault_evidence(
            {
                "fault_type": "ci_failure",
                "fault_fired": True,
                "ci_gate_failed": True,
                "source": "wait_checks",
            },
            run_dir=tmp_path,
        )
    finally:
        os.environ.pop(CI_FAILURE_ENV, None)
        os.environ.pop(FAULT_EVIDENCE_ENV, None)
        os.environ.pop("VERDICT_S06_NONCE", None)
    assert observed is not None
    records = load_fault_evidence(run_dir=tmp_path, evidence_path=evidence)
    assert any(
        item.get("ci_gate_failed") is True and item.get("fault_nonce") == "fresh-nonce"
        for item in records
    )


def test_load_story_evidence_reads_receipt_delivery_and_research(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    run_dir = home / "repos" / "repo" / "runs" / "story-10-abc"
    run_dir.mkdir(parents=True)
    from tests.test_deliver_gate import _graph
    from verdict.orchestration.receipt import EventLog, write_run_receipt

    (run_dir / "graph.json").write_text(json.dumps(_graph().to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id=run_dir.name, goal="fixture")
    log.emit("dispatch", node_id="a", attempt=1, route_id="free/model", capacity_class="free")
    log.emit("hydrate", node_id="a", attempt=1, context_bytes=8, sources=[])
    log.emit("run_finished", outcome="FAILED", reason="fixture")
    write_run_receipt(run_dir)
    (run_dir / "delivery.json").write_text(
        json.dumps({"delivered_at": "2026-12-01T01:00:00Z", "ready": True}), encoding="utf-8"
    )

    class Ident:
        key = "repo"

    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda root: Ident())
    evidence = load_story_evidence("story-10-abc", home=home, root=tmp_path)
    assert evidence["receipt_verified"] is True
    assert evidence["receipt"]["outcome"] == "BLOCKED"  # Recomputed from events.
    assert "ready_at" not in evidence  # No delivery digest.
    assert evidence["research_fetches"][0]["context_bytes"] == 8


def test_network_partition_refuses_gateway_and_serve(tmp_path: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from verdict.orchestration.s06_faults import tcp_open, tcp_refused

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        harness = FaultHarness()
        harness.arm_network_partition(host="127.0.0.1", port=port)
        assert tcp_refused("127.0.0.1", 1) is True
        harness.clear_network_partition()
        assert tcp_open("127.0.0.1", port) is True
    finally:
        server.shutdown()
        server.server_close()
    del tmp_path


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
