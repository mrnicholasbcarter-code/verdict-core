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
)


def _issue(number: int = 42) -> dict[str, object]:
    return {
        "number": number,
        "created_at": "2026-12-01T00:00:00Z",
        "labels": ["type/story", "horizon:next", "size:S"],
        "authorized_approvals_recorded": True,
        "ready_at": "2026-12-01T01:00:00Z",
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
                    }
                ],
            }
        ],
    }


def _ports(
    *,
    doctor_ok: bool = True,
    issues: list[dict[str, object]] | None = None,
    story_state: str = "ready",
) -> ProofPorts:
    catalog = issues or [_issue(10), _issue(11), _issue(12)]

    def load_issue(number: int) -> dict[str, object]:
        for item in catalog:
            if item["number"] == number:
                return dict(item)
        raise SelfBuildProofError(f"issue {number} missing")

    return ProofPorts(
        doctor=lambda: {"ok": doctor_ok, "status": "ok" if doctor_ok else "issues_found"},
        story_run=lambda number: {
            "ok": True,
            "state": story_state,
            "ready_at": "2026-12-01T01:00:00Z",
            "receipt": _receipt(),
            "research_fetches": [{"identity": "pack", "context_bytes": 12}],
            "issue": number,
        },
        closeout_status=lambda number: {"ok": True, "issue": number, "state": "not_started"},
        load_issue=load_issue,
        list_eligible=lambda: list(catalog),
        now=lambda: datetime(2026, 12, 28, tzinfo=timezone.utc),
    )


def test_doctor_not_green_fails_closed(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(doctor_ok=False), output_dir=tmp_path)
    with pytest.raises(SelfBuildProofError, match="doctor"):
        runner.run_proof(10)


def test_single_issue_writes_report_and_metrics(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path, consecutive=1)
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
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path, consecutive=3)
    report = runner.run_proof(None)
    assert [run["issue"] for run in report["runs"]] == [10, 11, 12]
    assert report["repeatability"] is True
    assert report["aggregate"]["runs"] == 3


def test_manual_intervention_labels_assisted(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path, interventions_manual=1)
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
        )
        == "assisted"
    )


def test_fault_drill_labels_receipt_and_excludes_from_claim_requirements(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path, fault="worker_crash")
    report = runner.run_proof(10)
    fault = report["fault"]
    assert fault["fault_injected"] is True
    assert fault["fault_type"] == "worker_crash"
    assert fault["recovered"] is True
    assert report["runs"][0]["fault_type"] == "worker_crash"
    assert (tmp_path / "fault.json").is_file()


def test_missing_issue_created_at_fails_closed(tmp_path: Path) -> None:
    bad = _issue(10)
    bad["created_at"] = ""
    runner = SelfBuildProof(ports=_ports(issues=[bad]), output_dir=tmp_path)
    with pytest.raises(SelfBuildProofError, match="created_at"):
        runner.run_proof(10)


def test_unauthorized_merge_refused(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(), output_dir=tmp_path, merge_authorized=False)
    refused = runner.refuse_unauthorized_merge(10)
    assert refused["refused"] is True
    assert refused["merged"] is False


def test_consecutive_without_enough_stories_fails_closed(tmp_path: Path) -> None:
    runner = SelfBuildProof(ports=_ports(issues=[_issue(10)]), output_dir=tmp_path, consecutive=2)
    with pytest.raises(SelfBuildProofError, match="eligible"):
        runner.run_proof(None)


def test_empty_story_evidence_fails_closed(tmp_path: Path) -> None:
    ports = _ports()
    ports.story_run = lambda number: {}
    runner = SelfBuildProof(ports=ports, output_dir=tmp_path)
    with pytest.raises(SelfBuildProofError, match="empty"):
        runner.run_proof(10)


def test_cli_parser_registers_command() -> None:
    import argparse

    from verdict.commands.parsers_self_build_proof import register

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register(sub)
    args = parser.parse_args(["self-build-proof", "--issue", "1438", "--consecutive", "2"])
    assert args.command == "self-build-proof"
    assert args.issue == 1438
    assert args.consecutive == 2
