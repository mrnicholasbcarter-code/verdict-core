from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from test_merge_guard_guards import _binding

from verdict.orchestration.merge_guard import _merge_binding_guard


def test_allows_current_complete_binding() -> None:
    assert _merge_binding_guard(_binding()) is None


def test_refuses_when_ledger_unavailable() -> None:
    evidence = _binding()
    evidence["ledger_available"] = False

    assert _merge_binding_guard(evidence) == "merge_binding: trusted ledger unavailable"


def test_refuses_incomplete_event_history() -> None:
    evidence = _binding()
    evidence["event_history_complete"] = False

    assert _merge_binding_guard(evidence) == "merge_binding: event history incomplete"


def test_refuses_label_before_design_merge() -> None:
    evidence = _binding()
    # The label was recorded against the prior ledger revision, before the design
    # merge advanced the current run binding.
    evidence["revision"] += 1

    refusal = _merge_binding_guard(evidence)

    assert refusal is not None
    assert "revision binding mismatch" in refusal


@pytest.mark.parametrize(
    ("field", "value", "expected_reason"),
    [("pr", 18, "pr binding mismatch"), ("bound_head_sha", "c" * 40, "head_sha changed")],
)
def test_refuses_old_signature_after_pr_replaced_or_rebound(
    field: str, value: Any, expected_reason: str
) -> None:
    evidence = deepcopy(_binding())
    evidence[field] = value

    refusal = _merge_binding_guard(evidence)

    assert refusal is not None
    assert expected_reason in refusal


def test_refuses_without_three_consecutive_unscoped_ready_runs() -> None:
    evidence = _binding()
    evidence["consecutive_unscoped_ready_runs"] = 2

    refusal = _merge_binding_guard(evidence)

    assert refusal is not None
    assert "fewer than three consecutive unscoped READY runs" in refusal
