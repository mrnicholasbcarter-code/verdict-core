"""Takeover recovery: restore the interrupted stage after worker revocation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState, transition


def resume_state(entries: list[StageEntry]) -> StoryState:
    """Return the business state interrupted by recovery, defaulting to INTAKE."""
    for entry in reversed(entries):
        if entry.kind != "transition":
            continue
        target = str(entry.fields.get("to") or "")
        if target == StoryState.RECOVERING.value:
            evidence = entry.fields.get("evidence")
            if isinstance(evidence, Mapping) and evidence.get("resume_state"):
                try:
                    return StoryState(str(evidence["resume_state"]))
                except ValueError:
                    return StoryState.FAILED
            continue
        try:
            return StoryState(target)
        except ValueError:
            return StoryState.FAILED
    return StoryState.INTAKE


def pending_intents(entries: list[StageEntry]) -> list[StageEntry]:
    """Intents that still have no completed, adopted, or blocked outcome."""
    closed = {
        entry.fields.get("effect_id")
        for entry in entries
        if entry.kind == "outcome"
        and entry.fields.get("status") in {"completed", "adopted", "blocked", "not_dispatched"}
    }
    pending: list[StageEntry] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.kind != "intent":
            continue
        effect_id = str(entry.fields.get("effect_id") or "")
        if not effect_id or effect_id in closed or effect_id in seen:
            continue
        seen.add(effect_id)
        pending.append(entry)
    return pending


def recover_takeover(
    state: StoryState,
    *,
    ledger: StageLedger,
    lease: StoryLease,
    reconcile: Callable[[StageEntry], Mapping[str, Any] | None] | None = None,
) -> StoryState:
    """Enter RECOVERING, optionally adopt pending effects, then restore the prior state.

    Worker revocation already ran inside ``StoryLease.acquire``. This function only
    records the typed recovery transitions and leaves pending intents for the
    owning stage gate when no reader is supplied.
    """
    entries = ledger.fold()
    prior = resume_state(entries) if state is StoryState.RECOVERING else state
    if prior in {StoryState.FAILED, StoryState.DONE, StoryState.CANCELLED, StoryState.MERGE}:
        return prior
    if state is not StoryState.RECOVERING:
        state = transition(
            state,
            StoryEvent.RECOVERY_STARTED,
            {"resume_state": prior.value},
            ledger=ledger,
            fence=lease.fence,
            lease=lease,
        )
    if reconcile is not None:
        for intent in pending_intents(ledger.fold()):
            try:
                observed = reconcile(intent)
            except Exception:
                observed = None
            if observed is None:
                continue
            lease.append(
                "outcome",
                {
                    "effect_id": intent.fields.get("effect_id"),
                    "status": "adopted",
                    "result": dict(observed),
                },
            )
    return transition(
        StoryState.RECOVERING,
        StoryEvent.RECOVERY_COMPLETED,
        {"resume_state": prior.value},
        ledger=ledger,
        fence=lease.fence,
        lease=lease,
    )
