"""EffectGate integration on the production run_start path (D5 / task 6.2)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from verdict.story_lifecycle.binding import _ensure_run_started
from verdict.story_lifecycle.effects import EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger


def test_fresh_run_start_uses_effect_gate_identity_and_preserves_reserved_status(
    tmp_path: Path,
) -> None:
    ledger = StageLedger(tmp_path, "story-7-abcd12345678")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    try:
        _ensure_run_started(
            ledger,
            "story-7-abcd12345678",
            fence=lease.fence,
            start_run=lambda run_id: SimpleNamespace(
                outcome="RESERVED", reason="run_directory_reserved"
            ),
            lease=lease,
        )
        entries = ledger.fold()
    finally:
        lease.release()

    intents = [
        e for e in entries if e.kind == "intent" and e.fields.get("effect_kind") == "run_start"
    ]
    outcomes = [e for e in entries if e.kind == "outcome"]
    assert len(intents) == 1 and len(outcomes) == 1
    effect_id = intents[0].fields["effect_id"]
    assert len(effect_id) == 64 and all(c in "0123456789abcdef" for c in effect_id)
    assert intents[0].fields.get("stage"), "D5 intent records stage"
    assert "identity" in intents[0].fields
    assert outcomes[0].fields["effect_id"] == effect_id
    assert outcomes[0].fields["status"] == "reserved"


def test_interrupted_reserved_run_start_is_adopted_without_second_dispatch(tmp_path: Path) -> None:
    story_id = "story-9-cafe12345678"
    ledger = StageLedger(tmp_path, story_id)
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    starts: list[str] = []
    try:
        gate = EffectGate(lease, "acme/widgets", 9)
        # Simulate a prior crashed attempt that wrote intent and reserved run.json,
        # but died before appending its outcome.
        from verdict.story_lifecycle.effects import Effect

        effect = Effect(
            stage="INTAKE",
            kind="run_start",
            target=story_id,
            ordinal=0,
            identity={"story_id": story_id},
            retry_safety="local-proven-by-death",
        )
        gate.intent(effect)
        run_dir = tmp_path / "runs" / story_id
        run_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": story_id,
                    "repository": "acme/widgets",
                    "state": "reserved",
                    "populated": 0,
                }
            )
        )

        def read_reserved() -> dict[str, Any] | None:
            data = json.loads((run_dir / "run.json").read_text())
            if (
                data.get("run_id") == story_id
                and data.get("state") == "reserved"
                and data.get("populated") == 0
            ):
                return {"status": "reserved", "reason": "adopted_reserved_run_dir"}
            return None

        _ensure_run_started(
            ledger,
            story_id,
            fence=lease.fence,
            start_run=lambda sid: starts.append(sid),
            lease=lease,
            reconcile_run=read_reserved,
        )
        entries = ledger.fold()
    finally:
        lease.release()

    assert starts == [], "crashed reservation must be adopted, not re-dispatched"
    intents = [
        e for e in entries if e.kind == "intent" and e.fields.get("effect_kind") == "run_start"
    ]
    outcomes = [e for e in entries if e.kind == "outcome"]
    assert len(intents) == 1
    assert len(outcomes) == 1
    assert outcomes[0].fields["effect_id"] == intents[0].fields["effect_id"]
    assert outcomes[0].fields["status"] == "reserved"
