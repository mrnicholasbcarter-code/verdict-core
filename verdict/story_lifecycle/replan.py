"""Read-only proof for a fenced, one-shot pre-worker clearance."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import (
    NO_ROUTE_CATEGORIES,
    EligibilityStage,
    WorkGraph,
    canonical_digest,
)
from verdict.orchestration.receipt import _read_bytes_nofollow, verify_run_receipt_from_bytes
from verdict.orchestration.runtime import NodeRun
from verdict.outcome_records import build_outcome_records
from verdict.story_lifecycle.binding import BindingStore
from verdict.story_lifecycle.budget import fold_budget
from verdict.story_lifecycle.checkpoint import SupervisorState, _snapshot, restore_checkpoint
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, _reject_constant, _unique_object
from verdict.story_lifecycle.machine import TRANSITIONS, StoryEvent, StoryState


def _require(condition: object) -> None:
    if not condition:
        raise ValueError("replan_not_proven")


def _json(raw: bytes) -> dict[str, Any]:
    data = json.loads(
        raw.decode(), object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )
    if not isinstance(data, dict):
        raise ValueError("replan_not_proven")
    return data


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _require_no_selection(data: dict[str, Any]) -> None:
    candidates = data["candidates"]
    _require(data["selected"] is None and isinstance(candidates, list))
    for candidate in candidates:
        _require(EligibilityStage(candidate["reached"]) is not EligibilityStage.SELECTED)

    omitted, summary = data["candidates_omitted"], data["omitted_summary"]
    _require(type(omitted) is int and omitted >= 0)
    if not omitted:
        _require(summary is None)
        return
    _require(isinstance(summary, dict) and summary.keys() <= {"admitted", "cooldown", "rejected"})
    total = 0
    for bucket in summary.values():
        count = bucket["count"]
        _require(type(count) is int and count > 0 and isinstance(bucket["first_reason"], str))
        total += count
    _require(total == omitted)


def _preflight(raw: bytes, graph: WorkGraph, run_id: str) -> int:
    """Only the no-selection path in DagRuntime._drive can produce this sequence."""
    _require(raw.endswith(b"\n"))
    events = [_json(line) for line in raw.splitlines()]
    for seq, row in enumerate(events, 1):
        _require(type(row["seq"]) is int and row["seq"] == seq)
    stream = iter(events)
    start = next(stream)
    while start["type"] in {"plan_started", "plan_context", "controller", "decision_signals"}:
        _require(not start.get("node_id"))
        if start["type"] == "controller":
            _require(
                start["data"]["state"] == "HEALTHY" and start["data"]["detail"] == "plan produced"
            )
        start = next(stream)
    _require(start["type"] == "run_started" and not start.get("node_id"))
    data = start["data"]
    _require(
        data["run_id"] == run_id and data["goal"] == graph.goal and data["resumed_nodes"] == []
    )
    topology = {
        "topology": graph.topology.value,
        "layers": [list(layer) for layer in graph.layers()],
        "rationale": list(graph.rationale),
    }
    row = next(stream)
    for kind in ("understand", "plan_ready", "decision_signals_context_budget", "topology"):
        if row["type"] == kind:
            _require(not row.get("node_id"))
            if kind in ("plan_ready", "topology"):
                _require(all(row["data"][k] == value for k, value in topology.items()))
            if kind == "topology":
                _require(
                    row["data"]["max_parallel"]
                    == min(graph.max_parallel, data["retry_budget"]["max_parallel"])
                )
            if kind == "plan_ready":
                _require(
                    canonical_digest(row["data"]["nodes"])
                    == canonical_digest(graph.to_dict()["nodes"])
                )
            row = next(stream)
        elif kind in ("plan_ready", "topology"):
            raise ValueError("replan_not_proven")

    nodes = {node.node_id: node for node in graph.nodes}
    blocked: dict[str, str] = {}
    while row["type"] != "run_finished":
        key = row["node_id"]
        _require(key not in blocked)
        deps = [dep for dep in nodes[key].depends_on if dep in blocked]
        if deps:
            _require(
                row["type"] == "node_state"
                and row["data"]
                == {"state": "BLOCKED", "reason": "dependency blocked: " + ", ".join(deps)}
            )
        else:
            _require(not nodes[key].depends_on and row["type"] == "eligibility")
            _require_no_selection(row["data"])
            state, failure = next(stream), next(stream)
            _require(state["type"] == "node_state" and state["node_id"] == key)
            data = state["data"]
            _require(
                type(data["attempt"]) is int
                and data["reason"]
                and data
                == {"state": "BLOCKED", "route_id": "", "attempt": 0, "reason": data["reason"]}
            )
            _require(failure["type"] == "failure" and failure["node_id"] == key)
            fail = failure["data"]
            _require(
                fail["category"] in NO_ROUTE_CATEGORIES
                and fail
                == {
                    "category": fail["category"],
                    "action": "FAIL_CLOSED",
                    "route_id": "",
                    "evidence": data["reason"],
                }
            )
        blocked[key] = row["data"]["reason"] if deps else data["reason"]
        row = next(stream)
    _require(
        blocked
        and blocked.keys() == nodes.keys()
        and row["data"]["reason"] == f"{graph.nodes[0].node_id}: {blocked[graph.nodes[0].node_id]}"
        and not row.get("node_id")
        and row["data"]["outcome"] == "BLOCKED"
        and not row["data"].get("integration_ref")
        and next(stream, None) is None
    )
    return len(events)


def _run_proof(
    run_dir: Path, store: BindingStore, plan: dict[str, Any], reason: str
) -> tuple[WorkGraph, dict[str, Any]]:
    # Reject even in-home symlinks and unknown artifacts (including worker directories).
    _require(run_dir.resolve() == run_dir)
    names = {
        "run.json",
        "graph.json",
        "receipt.json",
        "events.jsonl",
        "progress.json",
        "outcome-records.jsonl",
    }
    for path in run_dir.iterdir():
        _require(path.name in names and not path.is_symlink() and path.is_file())
    run_id = run_dir.name
    reservation = _json(_read_bytes_nofollow(run_dir / "run.json"))
    _require(
        reservation["run_id"] == run_id
        and reservation["repository"] == store.repository
        and reservation["issue_number"] == store.issue_number
        and reservation["state"] == "reserved"
        and type(reservation["populated"]) is int
        and reservation["populated"] == 0
    )
    graph_raw = _read_bytes_nofollow(run_dir / "graph.json")
    payload = _json(graph_raw)
    graph = WorkGraph.from_dict(payload, allow_merge_only_owned_files=True)
    # run_golden_path rewrites the planner file. Approval and base live in the ledger.
    _require(payload["run_id"] == run_id and graph.digest() == plan["graph_digest"])
    for key, expected in (("repository", store.repository), ("issue", store.issue_number)):
        _require(key not in payload or payload[key] == expected)
    for key in ("execution_base", "design_digest", "merge_sha", "content_digest"):
        _require(key not in payload or payload[key] == plan[key])
    receipt_raw = _read_bytes_nofollow(run_dir / "receipt.json")
    events = _read_bytes_nofollow(run_dir / "events.jsonl")
    receipt = _json(receipt_raw)
    _require(not verify_run_receipt_from_bytes(receipt_raw, events, run_dir))
    _require(
        receipt["run_id"] == run_id
        and receipt["graph_digest"] == graph.digest()
        and receipt["outcome"] == receipt["claimed_outcome"] == "BLOCKED"
        and receipt["reason"] == reason
    )
    count = _preflight(events, graph, run_id)
    progress = _json(_read_bytes_nofollow(run_dir / "progress.json"))
    _require(
        progress["run_id"] == run_id
        and progress["last_event"] == "run_finished"
        and progress["seq"] == count
    )
    outcomes = _read_bytes_nofollow(run_dir / "outcome-records.jsonl")
    _require(
        outcomes.endswith(b"\n")
        and [_json(line) for line in outcomes.splitlines()]
        == [r.to_dict() for r in build_outcome_records(receipt)]
    )
    return graph, {
        "graph_file_digest": _digest(graph_raw),
        "receipt_digest": _digest(receipt_raw),
        "events_digest": receipt["events_digest"],
        "events_bytes": len(events),
        "event_count": count,
    }


def _history(
    entries: list[StageEntry], binding: dict[str, Any], lease: StoryLease
) -> tuple[dict[str, Any], StageEntry, str]:
    """Match all dispatches, including the single PLAN and EXECUTE represented by the files."""
    run_id = binding["run_id"]
    state = StoryState.INTAKE
    pending: dict[str, StageEntry] = {}
    approvals: list[dict[str, Any]] = []
    fence = 0
    owner = None
    approval_fence = None
    for entry in entries:
        f = entry.fields
        _require("replan" not in f)
        if entry.kind == "lease":
            if f["action"] == "release":
                _require(owner and f["owner"] == owner and entry.fence == fence)
                owner = None
            else:
                _require(
                    f["action"] == ("takeover" if owner else "acquire") and entry.fence == fence + 1
                )
                fence, owner = entry.fence, f["owner"]
            continue
        _require(owner and entry.fence == fence)
        if entry.kind == "transition":
            event = StoryEvent(f["event"])
            _require(f["from"] == state.value)
            state = TRANSITIONS[state, event].target
            _require(
                f["to"] == state.value
                and state not in {StoryState.FAILED, StoryState.CANCELLED, StoryState.VERIFY}
            )
            if event == StoryEvent.INTAKE_ACCEPTED:
                _require(
                    f["evidence"]["intake_seq"] == binding["intake_seq"]
                    and f["evidence"]["content_digest"] == binding["content_digest"]
                )
            if event == StoryEvent.DESIGN_APPROVED:
                _require(approval_fence == entry.fence)
                approvals.append(f["evidence"])
        elif entry.kind == "debit":
            _require(f["budget"] == state.value.lower() and f["amount"] == 1)
            _require(
                all(f[k] is None for k in ("node_id", "pool", "route", "effect_id", "control_id"))
            )
            _require(f["dispatch_id"] == f"{run_id}:{f['budget']}:{f['ordinal']}")
            pending[f["dispatch_id"]] = entry
        elif entry.kind == "outcome" and "dispatch_id" in f:
            debit = pending.pop(f["dispatch_id"])
            _require(
                "effect_id" not in f
                and f["status"] == "returned"
                and f["stage"] == debit.fields["budget"].upper() == state.value
                and debit.fence == entry.fence
            )
            if state == StoryState.WAIT_APPROVAL:
                approval_fence = entry.fence
        else:
            _require(
                entry.kind
                in {
                    "story_bound",
                    "intent",
                    "outcome",
                    "research_basis",
                    "execution_base",
                    "debit_void",
                    "plan_recorded",
                    "checkpoint",
                }
            )
    _require(
        owner
        and owner == lease.owner
        and fence == lease.fence
        and not pending
        and state == StoryState.BLOCKED
    )
    (bound,) = [e for e in entries if e.kind == "story_bound"]
    (intent,) = [e for e in entries if e.kind == "intent"]
    (outcome,) = [e for e in entries if e.kind == "outcome" and "dispatch_id" not in e.fields]
    _require(
        bound.fields["self_digest"] == binding["self_digest"]
        and bound.seq < intent.seq < outcome.seq
    )
    identity = intent.fields["identity"]
    gate = EffectGate(lease, binding["repository"], binding["issue_number"])
    effect_id = gate.effect_id(Effect("INTAKE", "run_start", run_id, 0, identity))
    _require(
        intent.fields["effect_kind"] == "run_start"
        and intent.fields["stage"] == "INTAKE"
        and identity["story_id"] == identity["target"] == run_id
        and identity["repository"] == binding["repository"]
        and identity["issue"] == binding["issue_number"]
        and outcome.fields["status"] == "reserved"
        and identity["effect_id"] == effect_id
        and identity["effect_id"] == intent.fields["effect_id"] == outcome.fields["effect_id"]
    )
    (base,) = [e for e in entries if e.kind == "execution_base"]
    (recorded,) = [e for e in entries if e.kind == "plan_recorded"]
    (checkpoint,) = [e for e in entries if e.kind == "checkpoint"]
    (created,) = [
        e for e in entries if e.kind == "transition" and e.fields["event"] == "plan_created"
    ]
    block = next(e for e in reversed(entries) if e.kind == "transition")
    _require(block.fields["from"] == "EXECUTE" and block.fields["event"] == "block")
    for stage, proof, transition in [("plan", recorded, created), ("execute", checkpoint, block)]:
        (debit,) = [e for e in entries if e.kind == "debit" and e.fields["budget"] == stage]
        (returned,) = [
            e
            for e in entries
            if e.kind == "outcome" and e.fields.get("dispatch_id") == debit.fields["dispatch_id"]
        ]
        _require(
            base.seq < debit.seq < proof.seq < returned.seq < transition.seq
            and debit.fence == proof.fence == transition.fence
        )
    plan = created.fields["evidence"]
    _require(
        plan["run_id"] == run_id
        and plan["content_digest"] == binding["content_digest"]
        and plan["design_reverified"] is True
        and plan["reused"] is False
    )
    _require(
        plan["execution_base"] == base.fields["base_revision"]
        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", plan["execution_base"])
    )
    _require(
        re.fullmatch(r"[0-9a-f]{64}", plan["design_digest"])
        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", plan["merge_sha"])
    )
    _require(
        approvals[-1]["merge_sha"] == plan["merge_sha"]
        and approvals[-1].get("design_digest", plan["design_digest"]) == plan["design_digest"]
    )
    _require(
        all(
            recorded.fields[k] == plan[k]
            for k in ("run_id", "execution_base", "graph_digest", "design_digest")
        )
    )
    return plan, checkpoint, block.fields["reason"]


def prove_replan(
    lease: StoryLease,
    store: BindingStore,
    accepted: Mapping[str, Any],
    run_dir: Path,
    clock: Callable[[], float],
) -> dict[str, Any]:
    """Called under both locks. Return only the identity and evidence for CLEAR_BLOCK."""
    ledger = lease.ledger
    try:
        _require(store.path.resolve() == store.path and store.path.is_file())
        binding = store.read()
        if binding is None:
            raise ValueError("binding_missing")
        _require(
            binding["run_id"] == ledger.directory.name == run_dir.name
            and binding["intake_seq"] == accepted["seq"]
            and binding["intake_decision_sha256"] == accepted["decision_sha256"]
        )
        entries = ledger.fold()
        budget = fold_budget(entries)
        _require(
            not budget.unmatched
            and not budget.node_attempts
            and budget.spent["execute"] == budget.spent["plan"] == 1
        )
        _require(all(budget.remaining[key] > 0 for key in ("wait_approval", "plan", "execute")))
        plan, checkpoint, reason = _history(entries, binding, lease)
        graph, proof = _run_proof(run_dir, store, plan, reason)
        nodes = {node.node_id: NodeRun(node) for node in graph.nodes}
        supervisor = SupervisorState(0, 0)
        restore_checkpoint(ledger, nodes, set(), supervisor)
        _require(all(_snapshot(run) == _snapshot(NodeRun(run.node)) for run in nodes.values()))
        _require(0 <= clock() < supervisor.deadline == budget.deadline)
        return {
            "binding_digest": binding["self_digest"],
            "intake_seq": binding["intake_seq"],
            "intake_decision_sha256": binding["intake_decision_sha256"],
            "content_digest": binding["content_digest"],
            "run_id": run_dir.name,
            "execution_base": plan["execution_base"],
            "merge_sha": plan["merge_sha"],
            "design_digest": plan["design_digest"],
            "graph_digest": graph.digest(),
            "checkpoint_digest": checkpoint.sha256,
            **proof,
        }
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        AttributeError,
        IndexError,
        StopIteration,
        OverflowError,
    ) as exc:
        raise ValueError("replan_not_proven") from exc
