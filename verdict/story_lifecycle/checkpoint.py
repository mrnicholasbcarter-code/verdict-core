"""Hash-linked EXECUTE snapshots and the adapter for live NodeRun state."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from verdict.orchestration.contracts import CapacityClass, FailureClassification
from verdict.orchestration.runtime import NodeRun

from .budget import fold_budget
from .lease import StoryLease
from .ledger import StageLedger


class CheckpointUnrestorableError(ValueError):
    code = "checkpoint_unrestorable"

    def __init__(self) -> None:
        super().__init__(self.code)


@dataclass
class SupervisorState:
    restart_count: int
    deadline: float


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise CheckpointUnrestorableError()
    return value


def _duration(value: Any) -> float:
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise CheckpointUnrestorableError()
    return float(value)


def _strings(items: Any) -> set[str]:
    if not isinstance(items, list) or not all(isinstance(i, str) and i for i in items):
        raise CheckpointUnrestorableError()
    return set(items)


def _failure(data: dict[str, Any]) -> FailureClassification:
    if not all(isinstance(data[k], str) for k in ("category", "action", "scope", "evidence")):
        raise CheckpointUnrestorableError()
    _duration(data["cooldown_seconds"])
    return FailureClassification(**data)


def _snapshot(run: NodeRun) -> dict[str, Any]:
    classes = run.escalation_capacity_classes
    return dict(
        attempt=run.attempt,
        failures=[asdict(f) for f in run.failures],
        excluded_routes=sorted(run.excluded_routes),
        excluded_pools=sorted(run.excluded_pools),
        context_budget=run.context_budget,
        repacked_routes=sorted(run.repacked_routes),
        judged_failure_count=run.judged_failure_count,
        last_selected_tier=run.last_selected_tier,
        rejected_tier=run.rejected_tier,
        escalation_tier_ceiling=run.escalation_tier_ceiling,
        escalation_capacity_classes=None if classes is None else sorted(c.value for c in classes),
        last_rejected=run.last_rejected,
        salvage_poisoned=run.salvage_poisoned,
    )


def _decode(data: dict[str, Any]) -> dict[str, Any]:
    data = {"rejected_tier": None, "context_budget": 0, "repacked_routes": [], **data}
    if not isinstance(data["failures"], list):
        raise CheckpointUnrestorableError()
    fields: dict[str, Any] = {"failures": [_failure(f) for f in data["failures"]]}
    for key in ("excluded_routes", "excluded_pools", "repacked_routes"):
        fields[key] = _strings(data[key])
    for key in ("attempt", "judged_failure_count", "context_budget"):
        fields[key] = _count(data[key])
    for key in ("last_selected_tier", "escalation_tier_ceiling"):
        fields[key] = None if data[key] is None else _count(data[key])
    rejected = data["rejected_tier"]
    fields["rejected_tier"] = None if rejected is None else _count(rejected)
    for key in ("last_rejected", "salvage_poisoned"):
        if type(data[key]) is not bool:
            raise CheckpointUnrestorableError()
        fields[key] = data[key]
    classes = data["escalation_capacity_classes"]
    fields["escalation_capacity_classes"] = (
        None if classes is None else frozenset(CapacityClass(c) for c in _strings(classes))
    )
    if fields.keys() != data.keys():
        raise CheckpointUnrestorableError()
    return fields


def checkpoint(
    lease: StoryLease,
    nodes: Mapping[str, NodeRun],
    processed_control_ids: set[str],
    supervisor: SupervisorState,
    counters: Mapping[str, int],
) -> None:
    """Commit the complete snapshot inline, covered by StageLedger's entry digest."""
    if any(key != run.node.node_id for key, run in nodes.items()):
        raise CheckpointUnrestorableError()
    lease.append(
        "checkpoint",
        {
            "nodes": {key: _snapshot(run) for key, run in nodes.items()},
            "processed_control_ids": sorted(processed_control_ids),
            "supervisor_restarts": _count(supervisor.restart_count),
            "deadline": _duration(supervisor.deadline),
            "counters": {k: _count(v) for k, v in counters.items()},
        },
    )


def restore_checkpoint(
    ledger: StageLedger,
    nodes: Mapping[str, NodeRun],
    processed_control_ids: set[str],
    supervisor: SupervisorState,
) -> dict[str, int]:
    """Restore into the run before dispatch. Never fall back to an older snapshot.

    Raises CheckpointUnrestorableError when no checkpoint exists yet (first run);
    callers must skip restore until at least one checkpoint entry was written.
    """
    from verdict.story_lifecycle.replan import current_generation

    entries = ledger.fold()
    try:
        run_dir = ledger.directory.parents[2] / "runs" / ledger.directory.name
        generation = current_generation(run_dir, entries=entries)
        latest = next(e for e in reversed(entries) if e.kind == "checkpoint")
        data = latest.fields
        budget = fold_budget(entries)
        if generation and {n.node_id: n for n in generation.graph.nodes} != {
            k: r.node for k, r in nodes.items()
        }:
            raise CheckpointUnrestorableError()
        if generation and latest.seq < generation.publication_seq:
            # Only supervisor/control state survives the pre-worker plan. Do not
            # overwrite runtime fields already recovered from current dispatches.
            updates: dict[str, dict[str, Any]] = {
                key: {
                    "attempt": run.attempt,
                    "excluded_routes": run.excluded_routes.copy(),
                    "excluded_pools": run.excluded_pools.copy(),
                }
                for key, run in nodes.items()
            }
        else:
            if data["nodes"].keys() != nodes.keys() or any(
                key != run.node.node_id for key, run in nodes.items()
            ):
                raise CheckpointUnrestorableError()
            updates = {key: _decode(raw) for key, raw in data["nodes"].items()}
        ids = _strings(data["processed_control_ids"])
        deadline = _duration(data["deadline"])
        counts = {key: _count(value) for key, value in data["counters"].items()}
        for key, spent in budget.spent.items():
            counts[key] = max(counts.get(key, 0), spent)
        restarts = max(_count(data["supervisor_restarts"]), counts.get("supervisor_restarts", 0))
        counts["supervisor_restarts"] = restarts
        for key, attempts in budget.node_attempts.items():
            updates[key]["attempt"] = max(updates[key]["attempt"], attempts)
        for entry in budget.unmatched:
            fields = entry.fields
            if fields["control_id"]:
                ids.add(fields["control_id"])
            targets = (
                updates.values() if fields["node_id"] is None else [updates[fields["node_id"]]]
            )
            for target in targets:
                if fields["route"]:
                    target["excluded_routes"].add(fields["route"])
                if fields["pool"]:
                    target["excluded_pools"].add(fields["pool"])
        # Validate the whole snapshot before publishing any of it to the executor.
        for key, values in updates.items():
            for name, value in values.items():
                setattr(nodes[key], name, value)
        processed_control_ids.update(ids)
        supervisor.restart_count = restarts
        supervisor.deadline = deadline
        return counts
    except (StopIteration, KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise CheckpointUnrestorableError() from exc
