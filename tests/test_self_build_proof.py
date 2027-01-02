"""SelfBuildProof runner, CLI wiring, autonomous claim, and merge refusal."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from verdict.orchestration.self_build_proof import (
    ProofPorts,
    SelfBuildProof,
    SelfBuildProofError,
    classify_claim,
    load_story_evidence,
)


def _issue(number: int = 42) -> dict[str, object]:
    return {
        "number": number,
        "created_at": "2026-12-01T00:00:00Z",
        "labels": ["type/story", "horizon:next", "size:S"],
        "authorized_approvals_recorded": True,
    }


def _receipt() -> dict[str, object]:
    return {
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
                        "fault_injected": False,
                        "usage": {"input_tokens": 3, "output_tokens": 2},
                        "context_pack": {"context_bytes": 12},
                    }
                ],
            }
        ],
    }


def _ports(
    *,
    doctor_ok: bool = True,
    issues: list[dict[str, object]] | None = None,
    story_state: str = "done",
    story_ok: bool = True,
) -> ProofPorts:
    catalog = issues or [_issue(10), _issue(11), _issue(12)]

    def load_issue(number: int) -> dict[str, object]:
        for item in catalog:
            if item["number"] == number:
                return dict(item)
        raise SelfBuildProofError(f"issue {number} missing")

    def story_run(number: int) -> dict[str, object]:
        # Production story-run returns state + story_id; evidence is loaded after.
        return {
            "ok": story_ok,
            "state": story_state,
            "story_id": f"story-{number}-abc",
            "ready_at": "2026-12-01T01:00:00Z",
            "receipt": {**_receipt(), "run_id": f"story-{number}-abc"},
            "receipt_verified": True,
            "closeout_issue": number,
            "research_fetches": [{"identity": "pack", "context_bytes": 12}],
        }

    return ProofPorts(
        doctor=lambda: {"ok": doctor_ok, "status": "ok" if doctor_ok else "issues_found"},
        story_run=story_run,
        closeout_status=lambda number: {"ok": True, "issue": number, "state": "not_started"},
        load_issue=load_issue,
        list_eligible=lambda: list(catalog),
        now=lambda: datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


def _runner(tmp_path: Path, **kwargs: object) -> SelfBuildProof:
    ports = kwargs.pop("ports", _ports())
    return SelfBuildProof(
        ports=ports,  # type: ignore[arg-type]
        output_dir=tmp_path,
        interventions_manual=int(kwargs.pop("interventions_manual", 0)),
        interventions_authorized=int(kwargs.pop("interventions_authorized", 0)),
        **kwargs,  # type: ignore[arg-type]
    )


def test_doctor_not_green_fails_closed(tmp_path: Path) -> None:
    runner = _runner(tmp_path, ports=_ports(doctor_ok=False))
    with pytest.raises(SelfBuildProofError, match="doctor"):
        runner.run_proof(10)


def test_doctor_status_ok_without_ok_true_fails_closed(tmp_path: Path) -> None:
    ports = _ports()
    ports.doctor = lambda: {"status": "ok"}
    runner = _runner(tmp_path, ports=ports)
    with pytest.raises(SelfBuildProofError, match="doctor"):
        runner.run_proof(10)


def test_missing_intervention_counts_fail_closed(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path)
    with pytest.raises(SelfBuildProofError, match="intervention"):
        runner.run_proof(10)


def test_single_issue_writes_report_and_metrics(tmp_path: Path) -> None:
    runner = _runner(tmp_path, consecutive=1)
    report = runner.run_proof(10)
    assert report["runs"][0]["claim"] == "autonomous"
    assert report["runs"][0]["metrics"]["issue_to_ready_seconds"] == 3600
    assert report["runs"][0]["merge"]["refused"] is True
    assert (tmp_path / "SELF_BUILD_PROOF.md").is_file()
    text = (tmp_path / "SELF_BUILD_PROOF.md").read_text(encoding="utf-8")
    assert "verdict self-build-proof --issue 10" in text
    assert "issue_to_ready_seconds" in text
    assert "Independent reviewer sign-off" in text
    measurements = json.loads((tmp_path / "measurements.json").read_text(encoding="utf-8"))
    assert measurements["runs"][0]["metrics"]["free_worker_contribution_pct"] == 100.0


def test_consecutive_selects_smallest_then_next(tmp_path: Path) -> None:
    runner = _runner(tmp_path, consecutive=3)
    report = runner.run_proof(None)
    assert [run["issue"] for run in report["runs"]] == [10, 11, 12]
    assert report["repeatability"] is True
    assert report["aggregate"]["runs"] == 3
    assert "null_run_counts" in report["aggregate"]


def test_manual_intervention_labels_assisted(tmp_path: Path) -> None:
    runner = _runner(tmp_path, interventions_manual=1)
    report = runner.run_proof(10)
    assert report["runs"][0]["claim"] == "assisted"
    assert report["repeatability"] is False


def test_supplied_graph_is_assisted() -> None:
    assert (
        classify_claim(
            interventions_manual=0,
            supplied_graph=True,
            supplied_scope=False,
            fault=None,
            fault_evidence=None,
            authorized_approvals_recorded=True,
            story_ok=True,
            story_state="done",
        )
        == "assisted"
    )


def test_blocked_story_is_not_autonomous(tmp_path: Path) -> None:
    runner = _runner(tmp_path, ports=_ports(story_state="blocked", story_ok=False))
    with pytest.raises(SelfBuildProofError, match="failed or blocked"):
        runner.run_proof(10)


def test_fault_is_wired_into_story_execution(tmp_path: Path) -> None:
    calls: list[str | None] = []

    def story_run(number: int) -> dict[str, object]:
        import os

        fault = os.environ.get("VERDICT_S06_FAULT")
        calls.append(fault)
        receipt = _receipt()
        if fault == "worker_crash":
            receipt = {
                **receipt,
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
                                "outcome": "failure",
                                "fault_injected": True,
                                "fault_type": "worker_crash",
                                "usage": {"input_tokens": 1, "output_tokens": 1},
                            },
                            {
                                "attempt": 2,
                                "route_id": "free/model",
                                "capacity_class": "free",
                                "outcome": "success",
                                "fault_injected": False,
                                "usage": {"input_tokens": 3, "output_tokens": 2},
                            },
                        ],
                    }
                ],
            }
        return {
            "ok": True,
            "state": "done",
            "story_id": f"story-{number}-abc",
            "ready_at": "2026-12-01T01:00:00Z",
            "receipt": {**receipt, "run_id": f"story-{number}-abc"},
            "receipt_verified": True,
            "closeout_issue": number,
            "research_fetches": [{"identity": "pack", "context_bytes": 12}],
            "fault_fired": fault == "worker_crash",
            "fault_type": fault,
        }

    ports = _ports()
    ports.story_run = story_run
    runner = _runner(tmp_path, ports=ports, fault="worker_crash")
    report = runner.run_proof(10)
    assert calls[0] == "worker_crash"
    assert calls[1] is None
    fault = report["fault"]
    assert fault["fault_injected"] is True
    assert fault["fault_type"] == "worker_crash"
    assert fault["recovered"] is True
    assert report["runs"][0]["fault_type"] == "worker_crash"
    assert (tmp_path / "fault.json").is_file()


def test_fault_recovery_false_fails_closed(tmp_path: Path) -> None:
    n = {"count": 0}

    def story_run(number: int) -> dict[str, object]:
        n["count"] += 1
        return {
            "ok": n["count"] == 1,
            "state": "ready" if n["count"] == 1 else "blocked",
            "story_id": f"story-{number}-abc",
            "ready_at": "2026-12-01T01:00:00Z",
            "receipt": {
                **_receipt(),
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
                                "outcome": "failure",
                                "fault_injected": True,
                                "fault_type": "worker_crash",
                                "usage": {"input_tokens": 1, "output_tokens": 1},
                            }
                        ],
                    }
                ],
            },
            "research_fetches": [{"identity": "pack", "context_bytes": 12}],
            "fault_fired": n["count"] == 1,
            "fault_type": "worker_crash",
        }

    ports = _ports()
    ports.story_run = story_run
    runner = _runner(tmp_path, ports=ports, fault="worker_crash")
    with pytest.raises(SelfBuildProofError, match="recovery"):
        runner.run_proof(10)


def test_missing_issue_created_at_fails_closed(tmp_path: Path) -> None:
    bad = _issue(10)
    bad["created_at"] = ""
    runner = _runner(tmp_path, ports=_ports(issues=[bad]))
    with pytest.raises(SelfBuildProofError, match="created_at"):
        runner.run_proof(10)


def test_explicit_issue_requires_eligibility_labels(tmp_path: Path) -> None:
    bad = _issue(10)
    bad["labels"] = ["type/story"]
    runner = _runner(tmp_path, ports=_ports(issues=[bad]))
    with pytest.raises(SelfBuildProofError, match="eligibility"):
        runner.run_proof(10)


def test_unauthorized_merge_refused(tmp_path: Path) -> None:
    runner = _runner(tmp_path, merge_authorized=False)
    refused = runner.refuse_unauthorized_merge(10)
    assert refused["refused"] is True
    assert refused["merged"] is False


def test_consecutive_without_enough_stories_fails_closed(tmp_path: Path) -> None:
    runner = _runner(tmp_path, ports=_ports(issues=[_issue(10)]), consecutive=2)
    with pytest.raises(SelfBuildProofError, match="eligible"):
        runner.run_proof(None)


def test_empty_story_evidence_fails_closed(tmp_path: Path) -> None:
    ports = _ports()
    ports.story_run = lambda number: {}
    runner = _runner(tmp_path, ports=ports)
    with pytest.raises(SelfBuildProofError, match="empty"):
        runner.run_proof(10)


def test_load_story_evidence_verifies_same_run_and_pr_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_deliver_gate import _make_run
    from verdict import repository_identity
    from verdict.orchestration.deliver_service import DeliveryRecord, write_delivery_record
    from verdict.story_lifecycle.ledger import StageLedger

    identity = repository_identity.RepositoryIdentity(tmp_path, "acme", "widgets")
    monkeypatch.setattr(repository_identity, "resolve_repository", lambda root: identity)
    home = tmp_path / "home"
    repo = home / "repos" / identity.key
    run_dir = _make_run(repo)
    pr = "https://github.com/acme/widgets/pull/123"
    write_delivery_record(
        run_dir,
        DeliveryRecord(
            run_id=run_dir.name,
            issue_number=10,
            pr_url=pr,
            branch="fix",
            base_branch="main",
            integration_commit="a" * 40,
            receipt_digest="",
            events_digest="",
            delivered_at="2026-12-01T01:00:00Z",
            created=True,
            ready=True,
        ),
    )
    ledger = StageLedger(repo / "lifecycle", run_dir.name)
    merge = {"head": "a" * 40, "merge_commit": "b" * 40}
    ledger.append(
        "transition",
        {"event": "merge_wait_started", "evidence": {"pr_url": pr, "head": merge["head"]}},
        fence=1,
    )
    ledger.append("merge_observed", {**merge, "pr_url": pr}, fence=1)
    ledger.append("transition", {"event": "merge_observed", "merge": merge}, fence=1)

    def load() -> dict[str, object]:
        return load_story_evidence(run_dir.name, home=home, root=tmp_path)

    assert load()["closeout_issue"] is None
    dod = tmp_path / "dod.json"
    dod.write_text('{"pr": 124}')
    ledger.append(
        "transition",
        {
            "event": "closeout_passed",
            "from": "CLOSEOUT",
            "to": "DONE",
            "evidence": {"status": "passed", "dod_check": True, "evidence": str(dod)},
        },
        fence=1,
    )
    assert load()["closeout_issue"] is None
    dod.write_text('{"pr": 123}')
    evidence = load()
    assert evidence["closeout_issue"] == 10
    assert evidence["receipt_verified"] is True
    assert evidence["ready_at"] == "2026-12-01T01:00:00Z"
    ports = _ports()
    ports.story_run = lambda number: {
        "ok": True,
        "state": "done",
        "story_id": run_dir.name,
        **load(),
    }
    runner = _runner(tmp_path, ports=ports)
    assert runner.run_proof(10)["repeatability"] is True

    events = run_dir / "events.jsonl"
    original = events.read_bytes()
    # Still valid JSON lines: only the digest (and rebuilt receipt) can catch this.
    edited = original.replace(b"add feature x", b"add feature y")
    assert edited != original
    events.write_bytes(edited)
    assert load()["receipt_verified"] is False
    with pytest.raises(SelfBuildProofError):
        runner.run_proof(10)
    assert events.read_bytes() == edited

    receipt = run_dir / "receipt.json"
    stored = receipt.read_bytes()
    events.write_bytes(original)
    receipt.unlink()
    assert load()["receipt_verified"] is False
    receipt.write_bytes(stored)

    torn = original + b'{"torn":'
    events.write_bytes(torn)
    with pytest.raises(SelfBuildProofError):
        runner.run_proof(10)
    assert events.read_bytes() == torn
    report = json.loads((tmp_path / "proof.json").read_text())
    assert report["aggregate"]["autonomous_runs"] == 0
    assert report["repeatability"] is False
    assert report["runs"][0]["metrics"]["first_pass_rate"] is None


def test_armed_fault_that_never_fires_fails_closed(tmp_path: Path) -> None:
    runner = _runner(tmp_path, fault="worker_crash")
    with pytest.raises(SelfBuildProofError, match="did not fire"):
        runner.run_proof(10)


def _ready_story(number: int) -> dict[str, object]:
    return {
        "ok": True,
        "state": "ready",
        "story_id": f"story-{number}-abc",
        "ready_at": "2026-12-01T01:00:00Z",
        "receipt": _receipt(),
        "research_fetches": [{"identity": "pack", "context_bytes": 12}],
    }


def _blocked_story(number: int) -> dict[str, object]:
    return {
        "ok": False,
        "state": "blocked",
        "story_id": f"story-{number}-abc",
        "ready_at": "2026-12-01T01:00:00Z",
        "receipt": _receipt(),
        "research_fetches": [{"identity": "pack", "context_bytes": 12}],
    }


def _assert_fault_did_not_fire(tmp_path: Path, fault: str, story: dict[str, object]) -> None:
    ports = _ports()
    ports.story_run = lambda number: dict(story)
    runner = _runner(tmp_path, ports=ports, fault=fault)
    with pytest.raises(SelfBuildProofError, match="did not fire"):
        runner.run_proof(10)


def test_ci_failure_already_ready_fails_closed(tmp_path: Path) -> None:
    _assert_fault_did_not_fire(tmp_path, "ci_failure", _ready_story(10))


def test_ci_failure_pre_exec_blocked_fails_closed(tmp_path: Path) -> None:
    _assert_fault_did_not_fire(tmp_path, "ci_failure", _blocked_story(10))


def test_network_partition_already_ready_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    try:
        _assert_fault_did_not_fire(tmp_path, "network_partition", _ready_story(10))
    finally:
        server.shutdown()
        server.server_close()


def test_network_partition_pre_exec_blocked_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    try:
        _assert_fault_did_not_fire(tmp_path, "network_partition", _blocked_story(10))
    finally:
        server.shutdown()
        server.server_close()


def test_ci_failure_genuine_gate_failure_recovers(tmp_path: Path) -> None:
    n = {"count": 0}

    def story_run(number: int) -> dict[str, object]:
        n["count"] += 1
        story = dict(_ports().story_run(number))
        if n["count"] == 1:
            story["ok"] = False
            story["state"] = "blocked"
            import os

            story["s06_fault"] = {
                "fault_type": "ci_failure",
                "fault_fired": True,
                "ci_gate_failed": True,
                "source": "wait_checks",
                "fault_nonce": os.environ.get("VERDICT_S06_NONCE"),
            }
        return story

    ports = _ports()
    ports.story_run = story_run
    runner = _runner(tmp_path, ports=ports, fault="ci_failure")
    report = runner.run_proof(10)
    assert report["fault"]["fault_fired"] is True
    assert report["fault"]["recovered"] is True
    assert report["runs"][0]["claim"] == "autonomous"


def test_network_partition_genuine_refusal_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    n = {"count": 0}

    def story_run(number: int) -> dict[str, object]:
        n["count"] += 1
        story = dict(_ports().story_run(number))
        if n["count"] == 1:
            story["ok"] = False
            story["state"] = "blocked"
            import os

            story["s06_fault"] = {
                "fault_type": "network_partition",
                "fault_fired": True,
                "gateway_attempted": True,
                "connection_refused": True,
                "source": "execute",
                "fault_nonce": os.environ.get("VERDICT_S06_NONCE"),
            }
        return story

    ports = _ports()
    ports.story_run = story_run
    try:
        runner = _runner(tmp_path, ports=ports, fault="network_partition")
        report = runner.run_proof(10)
    finally:
        server.shutdown()
        server.server_close()
    assert report["fault"]["fault_fired"] is True
    assert report["fault"]["recovered"] is True
    assert report["runs"][0]["claim"] == "autonomous"


def _write_stale_fault(home: Path, fault_type: str) -> Path:
    run_dir = home / "repos" / "repo" / "runs" / "story-10-abc"
    run_dir.mkdir(parents=True)
    payload = {
        "fault_type": fault_type,
        "fault_fired": True,
        "fault_nonce": "stale-nonce",
        "source": "stale",
    }
    if fault_type == "ci_failure":
        payload["ci_gate_failed"] = True
    else:
        payload["gateway_attempted"] = True
        payload["connection_refused"] = True
    path = run_dir / "s06_fault.json"
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return path


def _story_loading_stale_fault(number: int, *, home: Path, ready: bool) -> dict[str, object]:
    story = _ready_story(number) if ready else _blocked_story(number)
    evidence = load_story_evidence(f"story-{number}-abc", home=home, root=home)
    story.update(evidence)
    return story


def test_stale_ci_failure_file_ready_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    stale = _write_stale_fault(home, "ci_failure")
    monkeypatch.setenv("VERDICT_HOME", str(home))

    class Ident:
        key = "repo"

    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda root: Ident())
    ports = _ports()
    ports.story_run = lambda number: _story_loading_stale_fault(number, home=home, ready=True)
    runner = _runner(tmp_path, ports=ports, fault="ci_failure")
    with pytest.raises(SelfBuildProofError, match="did not fire"):
        runner.run_proof(10)
    assert stale.exists() is False


def test_stale_ci_failure_file_blocked_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write_stale_fault(home, "ci_failure")
    monkeypatch.setenv("VERDICT_HOME", str(home))

    class Ident:
        key = "repo"

    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda root: Ident())
    ports = _ports()
    ports.story_run = lambda number: _story_loading_stale_fault(number, home=home, ready=False)
    runner = _runner(tmp_path, ports=ports, fault="ci_failure")
    with pytest.raises(SelfBuildProofError, match="did not fire"):
        runner.run_proof(10)


def test_stale_network_partition_file_ready_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    home = tmp_path / "home"
    _write_stale_fault(home, "network_partition")
    monkeypatch.setenv("VERDICT_HOME", str(home))

    class Ident:
        key = "repo"

    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda root: Ident())
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    ports = _ports()
    ports.story_run = lambda number: _story_loading_stale_fault(number, home=home, ready=True)
    try:
        runner = _runner(tmp_path, ports=ports, fault="network_partition")
        with pytest.raises(SelfBuildProofError, match="did not fire"):
            runner.run_proof(10)
    finally:
        server.shutdown()
        server.server_close()


def test_stale_network_partition_file_blocked_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    home = tmp_path / "home"
    _write_stale_fault(home, "network_partition")
    monkeypatch.setenv("VERDICT_HOME", str(home))

    class Ident:
        key = "repo"

    monkeypatch.setattr("verdict.repository_identity.resolve_repository", lambda root: Ident())
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    ports = _ports()
    ports.story_run = lambda number: _story_loading_stale_fault(number, home=home, ready=False)
    try:
        runner = _runner(tmp_path, ports=ports, fault="network_partition")
        with pytest.raises(SelfBuildProofError, match="did not fire"):
            runner.run_proof(10)
    finally:
        server.shutdown()
        server.server_close()


def test_fresh_nonce_ci_failure_still_recovers(tmp_path: Path) -> None:
    test_ci_failure_genuine_gate_failure_recovers(tmp_path)


def test_network_partition_requires_refused_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("VERDICT_SERVE_URL", f"http://127.0.0.1:{port}")
    try:
        runner = _runner(tmp_path, fault="network_partition")
        with pytest.raises(SelfBuildProofError, match="did not fire"):
            runner.run_proof(10)
    finally:
        server.shutdown()
        server.server_close()


def test_cli_parser_registers_command() -> None:
    import argparse

    from verdict.commands.parsers_self_build_proof import register

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register(sub)
    args = parser.parse_args(
        [
            "self-build-proof",
            "--issue",
            "1438",
            "--consecutive",
            "2",
            "--interventions-manual",
            "0",
            "--interventions-authorized",
            "1",
        ]
    )
    assert args.command == "self-build-proof"
    assert args.issue == 1438
    assert args.consecutive == 2
    assert args.interventions_manual == 0


@pytest.mark.parametrize(
    "override",
    [
        {"state": "wait_checks", "ok": False},
        {"state": "ready"},
        {"state": "done", "ok": False},
        {"receipt": None},
        {"receipt": {**_receipt(), "run_id": "other"}},
        {"receipt": {**_receipt(), "run_id": "story-10-abc", "outcome": "FAILED"}},
        {"receipt_verified": False},
        {"closeout_issue": 11},
    ],
)
def test_unproven_run_breaks_streak_and_fails_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: dict[str, object]
) -> None:
    import argparse

    from verdict.commands import self_build_proof as cli
    from verdict.orchestration import self_build_proof as proof

    ports = _ports()
    run = ports.story_run
    ports.story_run = lambda number: {**run(number), **(override if number == 10 else {})}
    monkeypatch.setattr(proof, "production_ports", lambda: ports)
    args = argparse.Namespace(
        issue=10, consecutive=2, output=tmp_path, interventions_manual=0, interventions_authorized=0
    )
    assert cli.main(args) == 2
    report = json.loads((tmp_path / "proof.json").read_text())
    assert report["proof_ok"] is report["repeatability"] is False
    assert [r["claim"] for r in report["runs"]] == ["pending", "autonomous"]
    assert report["aggregate"]["autonomous_runs"] == 1
    unproven = report["runs"][0]["metrics"]
    assert unproven["accepted_work_per_paid_quota"] is None
    assert unproven["issue_to_done_seconds"] is None
    assert (
        json.loads((tmp_path / "measurements.json").read_text())["aggregate"] == report["aggregate"]
    )


def test_recovered_but_unfinished_fault_drill_is_recorded_pending(tmp_path: Path) -> None:
    calls = {"count": 0}

    def story_run(number: int) -> dict[str, object]:
        calls["count"] += 1
        story = dict(_ports().story_run(number))
        story.update(
            ok=False,
            state="blocked" if calls["count"] == 1 else "wait_merge",
            fault_fired=calls["count"] == 1,
            fault_type="worker_crash",
        )
        return story

    ports = _ports()
    ports.story_run = story_run
    with pytest.raises(SelfBuildProofError):
        _runner(tmp_path, ports=ports, fault="worker_crash").run_proof(10)
    report = json.loads((tmp_path / "proof.json").read_text())
    assert report["fault"]["recovered"] is True
    assert report["runs"][0]["claim"] == "pending"
    assert report["proof_ok"] is False
