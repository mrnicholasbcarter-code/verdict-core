"""Takeover recovery: restore the interrupted stage after worker revocation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any

from verdict.story_lifecycle.effects import (
    _flag_is_blocking,
    _identity_matches,
    _singleton_observation,
)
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
    """Keep the latest open attempt; retries reuse the same effect id."""
    pending: dict[str, StageEntry] = {}
    for entry in entries:
        effect_id = entry.fields.get("effect_id")
        if not isinstance(effect_id, str) or not effect_id:
            continue
        if entry.kind == "intent":
            pending[effect_id] = entry
        elif entry.kind == "outcome" and entry.fields.get("status") in {
            "completed",
            "adopted",
            "blocked",
            "not_dispatched",
        }:
            pending.pop(effect_id, None)
    return list(pending.values())


def _matched_candidate(
    intent: StageEntry, observed: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    expected = intent.fields.get("identity")
    if not isinstance(expected, Mapping) or expected.get("effect_id") != intent.fields["effect_id"]:
        return None
    candidate = _singleton_observation(observed, expected_identity=expected)
    if (
        candidate is None
        or _flag_is_blocking(candidate, "truncated")
        or _flag_is_blocking(candidate, "unreadable")
        or not _identity_matches(candidate.get("identity"), expected)
    ):
        return None
    return candidate


def recover_takeover(
    state: StoryState,
    *,
    ledger: StageLedger,
    lease: StoryLease,
    reconcile: Callable[[StageEntry], Mapping[str, Any] | None] | None = None,
) -> StoryState:
    """Restore the prior state unless a reconciliation read is unconfirmed.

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
                observed = reconcile(deepcopy(intent))
            except Exception:
                observed = None
            else:
                if observed is None and intent.fields.get("retry_safety", "none") != "none":
                    continue  # The owning gate decides whether a retry is permitted.
            candidate = _matched_candidate(intent, observed)
            if candidate is None:
                return transition(
                    state,
                    StoryEvent.BLOCK,
                    {"reason": "effect_unconfirmed"},
                    ledger=ledger,
                    fence=lease.fence,
                    lease=lease,
                )
            lease.append(
                "outcome",
                {
                    "effect_id": intent.fields.get("effect_id"),
                    "status": "adopted",
                    "result": dict(candidate),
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
