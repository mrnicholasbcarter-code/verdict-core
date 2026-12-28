"""S06 metric formulas, fail-closed inputs, and injected-fault exclusion."""

from __future__ import annotations

import pytest

from verdict.orchestration.s06_metrics import (
    METRIC_NAMES,
    S06MetricsError,
    aggregate_s06_metrics,
    compute_s06_metrics,
    repeated_research_bytes,
    require_complete_metrics,
)


def _receipt(**overrides: object) -> dict[str, object]:
    receipt: dict[str, object] = {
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
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                ],
            }
        ],
    }
    receipt.update(overrides)
    return receipt


def _run(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "issue_created_at": "2026-12-01T00:00:00Z",
        "ready_at": "2026-12-01T01:00:00Z",
        "merged_at": "2026-12-01T02:00:00Z",
        "done_at": "2026-12-01T03:00:00Z",
        "receipt": _receipt(),
        "research_fetches": [
            {"identity": "file:a.py", "context_bytes": 100},
            {"identity": "file:a.py", "context_bytes": 40},
            {"identity": "file:b.py", "context_bytes": 10},
        ],
        "interventions_manual": 0,
        "interventions_authorized": 2,
    }
    payload.update(overrides)
    return payload


def test_formulas_match_known_inputs() -> None:
    result = compute_s06_metrics(_run())
    metrics = result["metrics"]
    assert set(METRIC_NAMES) <= set(metrics)
    assert metrics["issue_to_ready_seconds"] == 3600
    assert metrics["issue_to_merge_seconds"] == 7200
    assert metrics["issue_to_done_seconds"] == 10800
    assert metrics["accepted_work_per_paid_quota"] == 0.0
    assert metrics["free_worker_contribution_pct"] == 100.0
    assert metrics["failed_attempt_tokens"] == 0
    assert metrics["first_pass_rate"] == 1.0
    assert metrics["repeated_research_bytes"] == 40
    assert metrics["interventions_manual"] == 0
    assert metrics["interventions_authorized"] == 2
    require_complete_metrics(result)


def test_paid_tokens_and_failed_attempts() -> None:
    receipt = _receipt(
        nodes=[
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "paid/model",
                        "capacity_class": "subscription",
                        "outcome": "failure",
                        "fault_injected": False,
                        "usage": {"input_tokens": 7, "output_tokens": 3},
                    },
                    {
                        "attempt": 2,
                        "route_id": "paid/model",
                        "capacity_class": "metered",
                        "outcome": "success",
                        "fault_injected": False,
                        "usage": {"input_tokens": 11, "output_tokens": 9},
                    },
                ],
            }
        ]
    )
    metrics = compute_s06_metrics(_run(receipt=receipt))["metrics"]
    assert metrics["accepted_work_per_paid_quota"] == 30.0
    assert metrics["free_worker_contribution_pct"] == 0.0
    assert metrics["failed_attempt_tokens"] == 10
    assert metrics["first_pass_rate"] == 0.0


def test_injected_faults_excluded_from_failed_tokens_and_retries() -> None:
    receipt = _receipt(
        nodes=[
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "paid/model",
                        "capacity_class": "subscription",
                        "outcome": "failure",
                        "fault_injected": True,
                        "fault_type": "worker_crash",
                        "usage": {"input_tokens": 50, "output_tokens": 50},
                    },
                    {
                        "attempt": 2,
                        "route_id": "free/model",
                        "capacity_class": "free",
                        "outcome": "success",
                        "fault_injected": False,
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    },
                ],
            }
        ]
    )
    metrics = compute_s06_metrics(_run(receipt=receipt))["metrics"]
    assert metrics["failed_attempt_tokens"] == 0
    assert metrics["first_pass_rate"] == 1.0
    assert metrics["free_worker_contribution_pct"] == 100.0


def test_missing_timestamps_are_null_not_zero() -> None:
    metrics = compute_s06_metrics(_run(ready_at=None, merged_at="", done_at=None))["metrics"]
    assert metrics["issue_to_ready_seconds"] is None
    assert metrics["issue_to_merge_seconds"] is None
    assert metrics["issue_to_done_seconds"] is None


def test_missing_issue_created_at_fails_closed() -> None:
    with pytest.raises(S06MetricsError, match="issue_created_at"):
        compute_s06_metrics(_run(issue_created_at=""))


def test_missing_intervention_fields_fail_closed() -> None:
    payload = _run()
    del payload["interventions_manual"]
    with pytest.raises(S06MetricsError, match="interventions_manual"):
        compute_s06_metrics(payload)


def test_unknown_capacity_fails_closed_for_free_share() -> None:
    receipt = _receipt(
        nodes=[
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "mystery/model",
                        "capacity_class": "unknown",
                        "outcome": "success",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    }
                ],
            }
        ]
    )
    result = compute_s06_metrics(_run(receipt=receipt))
    assert result["metrics"]["free_worker_contribution_pct"] is None
    assert "unknown" in result["reasons"]["free_worker_contribution_pct"]


def test_missing_paid_tokens_fail_closed() -> None:
    receipt = _receipt(
        nodes=[
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "paid/model",
                        "capacity_class": "subscription",
                        "outcome": "success",
                    }
                ],
            }
        ]
    )
    result = compute_s06_metrics(_run(receipt=receipt))
    assert result["metrics"]["accepted_work_per_paid_quota"] is None


def test_require_complete_metrics_rejects_missing_keys() -> None:
    with pytest.raises(S06MetricsError, match="missing metric"):
        require_complete_metrics({"metrics": {"issue_to_ready_seconds": 1}})


def test_repeated_research_bytes_counts_refetches() -> None:
    assert (
        repeated_research_bytes(
            [
                {"identity": "a", "context_bytes": 8},
                {"identity": "a", "context_bytes": 8},
                {"identity": "b", "context_bytes": 3},
            ]
        )
        == 8
    )


def test_aggregate_three_runs() -> None:
    runs = [_run(), _run(interventions_manual=0), _run()]
    for run in runs:
        run["claim"] = "autonomous"
    aggregate = aggregate_s06_metrics(runs)
    assert aggregate["runs"] == 3
    assert aggregate["autonomous_runs"] == 3
    assert aggregate["metrics"]["issue_to_ready_seconds"] == 3600
    assert aggregate["metrics"]["interventions_authorized"] == 6
    assert aggregate["metrics"]["first_pass_rate"] == 1.0


def test_aggregate_empty_fails_closed() -> None:
    with pytest.raises(S06MetricsError, match="empty"):
        aggregate_s06_metrics([])


def test_missing_receipt_failed_tokens_are_null() -> None:
    result = compute_s06_metrics(_run(receipt=None))
    assert result["metrics"]["failed_attempt_tokens"] is None
    assert result["metrics"]["first_pass_rate"] is None
    assert result["reasons"]["failed_attempt_tokens"] == "receipt missing"


def test_empty_receipt_failed_tokens_are_null() -> None:
    result = compute_s06_metrics(_run(receipt={}))
    assert result["metrics"]["failed_attempt_tokens"] is None
    assert result["reasons"]["failed_attempt_tokens"] == "receipt missing"


def test_injected_success_then_real_success_not_counted_as_failure() -> None:
    receipt = _receipt(
        nodes=[
            {
                "node_id": "impl",
                "kind": "implement",
                "final_state": "VALIDATED",
                "attempts": [
                    {
                        "attempt": 1,
                        "route_id": "paid/model",
                        "capacity_class": "subscription",
                        "outcome": "success",
                        "fault_injected": False,
                        "usage": {"input_tokens": 4, "output_tokens": 1},
                    },
                    {
                        "attempt": 2,
                        "route_id": "paid/model",
                        "capacity_class": "subscription",
                        "outcome": "failure",
                        "fault_injected": True,
                        "fault_type": "worker_crash",
                        "usage": {"input_tokens": 9, "output_tokens": 9},
                    },
                ],
            }
        ]
    )
    metrics = compute_s06_metrics(_run(receipt=receipt))["metrics"]
    assert metrics["failed_attempt_tokens"] == 0
    assert metrics["accepted_work_per_paid_quota"] == 5.0


def test_aggregate_reports_null_run_counts() -> None:
    runs = [_run(), _run(ready_at=None)]
    for run in runs:
        run["claim"] = "autonomous"
    aggregate = aggregate_s06_metrics(runs)
    assert aggregate["null_run_counts"]["issue_to_ready_seconds"] == 1
    assert aggregate["metrics"]["issue_to_ready_seconds"] == 3600
