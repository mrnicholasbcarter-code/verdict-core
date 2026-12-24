"""Story-scoped spend authority. Only dispatch after debit() returns successfully."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .binding import IntakeGate
from .lease import StoryLease
from .ledger import StageEntry, StageLedger
from .machine import StoryEvent, StoryState, transition


class BudgetExhaustedError(ValueError):
    def __init__(self, budget: str) -> None:
        self.budget = budget
        super().__init__(f"budget_exhausted: {budget}")


@dataclass(frozen=True)
class BudgetState:
    remaining: dict[str, int]
    spent: dict[str, int]
    deadline: float
    node_attempts: dict[str, int]
    unmatched: tuple[StageEntry, ...]


DEFAULT_BUDGET_CEILINGS: dict[str, int] = {s.value.lower(): 3 for s in StoryState} | {
    "repair_attempts": 2,
    "effect_retries": 3,
    "supervisor_restarts": 5,
    "execute": 10,
}


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _seconds(value: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def budget_fields(
    ceilings: Mapping[str, int], *, story_started_at: float, wall_seconds: float
) -> dict[str, Any]:
    """Include these fields in the first story_bound, never on resume."""
    if (
        not isinstance(ceilings, Mapping)
        or not ceilings
        or any(not _name(k) or type(v) is not int or v < 0 for k, v in ceilings.items())
        or ceilings.get("repair_attempts", 0) > 2
        or not _seconds(story_started_at)
        or not _seconds(wall_seconds)
        or not _seconds(story_started_at + wall_seconds)
    ):
        raise ValueError("invalid_story_budget")
    return {
        "ceilings": dict(ceilings),
        "story_started_at": story_started_at,
        "wall_seconds": wall_seconds,
    }


def failed_story(ledger: StageLedger) -> bool:
    """Read before acquiring a lease: even acquisition would mutate a failed story."""
    return any(e.kind == "transition" and e.fields.get("to") == "FAILED" for e in ledger.fold())


def _validate(fields: dict[str, Any]) -> None:
    try:
        invalid = (
            not _name(fields["budget"])
            or type(fields["amount"]) is not int
            or fields["amount"] <= 0
            or type(fields["ordinal"]) is not int
            or fields["ordinal"] <= 0
            or (fields["dispatch_id"] is None) == (fields["effect_id"] is None)
            or any(
                fields[k] is not None and not _name(fields[k])
                for k in ("dispatch_id", "effect_id", "route", "pool", "control_id", "node_id")
            )
        )
    except KeyError as exc:
        raise ValueError("invalid_debit") from exc
    if invalid:
        raise ValueError("invalid_debit")


def restore_budget(ledger: StageLedger) -> BudgetState:
    return fold_budget(ledger.fold())


def fold_budget(entries: list[StageEntry]) -> BudgetState:
    """Use the same verified prefix as the checkpoint reader."""
    bound = next((e for e in entries if e.kind == "story_bound"), None)
    if bound is None:
        raise ValueError("missing_story_bound")
    f = bound.fields
    if not {"ceilings", "story_started_at", "wall_seconds"} <= f.keys():
        raise ValueError("story_budget_missing")
    policy = budget_fields(
        f["ceilings"], story_started_at=f["story_started_at"], wall_seconds=f["wall_seconds"]
    )
    remaining = policy["ceilings"]
    spent = dict.fromkeys(remaining, 0)
    attempts: dict[str, int] = {}
    outcome_seqs: dict[tuple[str, str], list[int]] = {}
    for entry in entries:
        if entry.kind == "outcome":
            for name in ("dispatch_id", "effect_id"):
                value = entry.fields.get(name)
                if value:
                    outcome_seqs.setdefault((name, value), []).append(entry.seq)
    consumed: dict[tuple[str, str], int] = {}
    unmatched = []
    for entry in entries:
        if entry.kind != "debit":
            continue
        fields = entry.fields
        _validate(fields)
        budget, amount = fields["budget"], fields["amount"]
        if (
            entry.seq < bound.seq
            or budget not in remaining
            or amount > remaining[budget]
            or fields["ordinal"] != spent[budget] + 1
        ):
            raise ValueError("invalid_debit")
        spent[budget] += amount
        remaining[budget] -= amount
        node = fields["node_id"]
        if node is not None and fields["dispatch_id"] is not None:
            attempts[node] = attempts.get(node, 0) + amount
        # Pair outcomes to debits of the same id one-to-one in order: one outcome for a
        # retry never marks two debits matched (an unrecorded crash debit stays unmatched).
        key_name = "dispatch_id" if fields["dispatch_id"] else "effect_id"
        key = (key_name, fields[key_name])
        seqs = outcome_seqs.get(key, [])
        idx = consumed.get(key, 0)
        while idx < len(seqs) and seqs[idx] <= entry.seq:
            idx += 1
        if idx < len(seqs):
            consumed[key] = idx + 1
        else:
            unmatched.append(entry)
    return BudgetState(
        remaining, spent, f["story_started_at"] + f["wall_seconds"], attempts, tuple(unmatched)
    )


def debit(
    lease: StoryLease,
    gate: IntakeGate,
    expected: Mapping[str, Any],
    budget: str,
    *,
    amount: int = 1,
    dispatch_id: str | None = None,
    effect_id: str | None = None,
    node_id: str | None = None,
    route: str | None = None,
    pool: str | None = None,
    control_id: str | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    """Authorize and fsync a spend under intake lock; return its first unit ordinal."""

    def authorize() -> int:
        entries = lease.ledger.fold()
        state = StoryState.INTAKE
        for entry in entries:
            if entry.kind == "transition":
                state = StoryState(entry.fields["to"])
                if state in (StoryState.FAILED, StoryState.DONE, StoryState.CANCELLED):
                    raise ValueError("story_terminal")
        if state == StoryState.BLOCKED:
            raise ValueError("story_blocked")
        snapshot = fold_budget(entries)
        if budget not in snapshot.remaining:
            raise ValueError("unknown_budget")
        ordinal = snapshot.spent[budget] + 1
        fields = dict(
            budget=budget,
            amount=amount,
            ordinal=ordinal,
            dispatch_id=dispatch_id,
            effect_id=effect_id,
            node_id=node_id,
            route=route,
            pool=pool,
            control_id=control_id,
        )
        _validate(fields)
        now = clock()
        if not _seconds(now):
            raise ValueError("invalid_clock")
        if now >= snapshot.deadline or amount > snapshot.remaining[budget]:
            exhausted = "wall_deadline" if now >= snapshot.deadline else budget
            transition(
                state,
                StoryEvent.FAIL,
                {"reason": "budget_exhausted", "budget": exhausted},
                ledger=lease.ledger,
                fence=lease.fence,
                lease=lease,
            )
            raise BudgetExhaustedError(exhausted)
        lease.append("debit", fields)
        return ordinal

    result: int = gate.recheck(expected, authorize)
    return result
