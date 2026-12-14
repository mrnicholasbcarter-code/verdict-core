"""#1544: claude/* subscription ids are concrete models, not OmniRoute combos."""

from __future__ import annotations

from verdict.free_tier_admit import (
    _is_combo_identity,
    admit_free_tier_active,
    snapshot_from_payloads,
)


def test_claude_prefix_is_not_a_combo_identity() -> None:
    assert not _is_combo_identity("claude/claude-fable-5-2")
    assert not _is_combo_identity("claude/claude-sonnet-5-5")


def test_combo_prefix_is_still_a_combo_identity() -> None:
    assert _is_combo_identity("combo/anything")


def test_claude_catalog_identity_is_not_dropped_as_opaque_combo() -> None:
    snapshot = snapshot_from_payloads(
        catalog={
            "data": [
                {"id": "claude/claude-fable-5-2", "owned_by": "claude"},
                {"id": "combo/anything", "owned_by": "combo"},
            ]
        },
        free_tier={"perModel": []},
        providers={
            "connections": [{"provider": "claude", "isActive": True, "testStatus": "active"}]
        },
    )
    receipt = admit_free_tier_active(snapshot)
    dropped = {drop.model_id: drop.reason for drop in receipt.exclusions}
    assert dropped.get("claude/claude-fable-5-2") != "opaque_route_disallowed"
