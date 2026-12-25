from __future__ import annotations

from typing import Any

import pytest

from verdict.orchestration import merge_guard

HEAD = "a" * 40
BASE = "b" * 40
MOVED_HEAD = "c" * 40
MOVED_BASE = "d" * 40


def _checks(**overrides: Any) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "head_sha": HEAD,
        "expected_head_sha": HEAD,
        "base_sha": BASE,
        "expected_base_sha": BASE,
        "ruleset_readable": True,
        "required_checks": [{"name": "build", "source": "ci/app"}],
        "checks": [
            {
                "name": "build",
                "source": "ci/app",
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "success",
            }
        ],
    }
    evidence.update(overrides)
    return evidence


def test_refuses_changed_head() -> None:
    refusal = merge_guard._merge_checks_guard(_checks(head_sha=MOVED_HEAD))

    assert refusal is not None
    assert "head" in refusal


def test_refuses_base_advance_or_retarget() -> None:
    refusal = merge_guard._merge_checks_guard(_checks(base_sha=MOVED_BASE))

    assert refusal is not None
    assert "base" in refusal


def test_refuses_stale_reviewed_base() -> None:
    # The reviewed/recorded base is BASE, while expected_base_sha is the live base.
    refusal = merge_guard._merge_checks_guard(_checks(base_sha=BASE, expected_base_sha=MOVED_BASE))

    assert refusal is not None
    assert "base" in refusal


def test_refuses_ruleset_only_check_missing() -> None:
    refusal = merge_guard._merge_checks_guard(_checks(ruleset_readable=False, checks=[]))

    assert refusal is not None
    assert "ruleset" in refusal


def test_refuses_wrong_check_source() -> None:
    refusal = merge_guard._merge_checks_guard(
        _checks(checks=[{"name": "build", "source": "ci/other", "head_sha": HEAD}])
    )

    assert refusal is not None
    assert "missing required check build" in refusal


@pytest.mark.parametrize(
    ("recorded_field", "expected_field", "recorded_value", "expected_value"),
    [
        ("head_sha", "expected_head_sha", HEAD, MOVED_HEAD),
        ("base_sha", "expected_base_sha", BASE, MOVED_BASE),
    ],
    ids=["head-moved-back", "base-moved-back"],
)
def test_refuses_replayed_evidence_after_head_or_base_moved_back(
    recorded_field: str, expected_field: str, recorded_value: str, expected_value: str
) -> None:
    # This pure guard cannot infer history. Replayed evidence is refused when its
    # recorded SHA differs from the current expected SHA. Temporal replay detection
    # belongs to merge_trust's nonce and merge_binding's ledger checks.
    refusal = merge_guard._merge_checks_guard(
        _checks(**{recorded_field: recorded_value, expected_field: expected_value})
    )

    assert refusal is not None
    assert "head" in refusal or "base" in refusal


def test_accepts_exact_green_check_evidence() -> None:
    assert merge_guard._merge_checks_guard(_checks()) is None
