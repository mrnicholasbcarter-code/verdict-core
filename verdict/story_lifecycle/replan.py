"""Read-only proof for a fenced, one-shot pre-worker clearance."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from verdict.orchestration.contracts import (
    NO_ROUTE_CATEGORIES,
    EligibilityStage,
    OrchestrationError,
    WorkGraph,
    canonical_digest,
)
from verdict.orchestration.deliver_publish import run_command
from verdict.orchestration.receipt import _read_bytes_nofollow, verify_run_receipt_from_bytes
from verdict.orchestration.runtime import NodeRun
from verdict.orchestration.spec_draft import _atomic_write_bytes
from verdict.outcome_records import build_outcome_records
from verdict.story_lifecycle.binding import BindingStore
from verdict.story_lifecycle.budget import fold_budget
from verdict.story_lifecycle.checkpoint import SupervisorState, _snapshot, restore_checkpoint
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageEntry, StageLedger, _reject_constant, _unique_object
from verdict.story_lifecycle.machine import TRANSITIONS, StoryEvent, StoryState
from verdict.story_lifecycle.repository import _fsync_dir

if TYPE_CHECKING:
    from verdict.story_lifecycle.controller import StageContext

_ARCHIVE_FILES = (
    "graph.json",
    "receipt.json",
    "events.jsonl",
    "progress.json",
    "run.json",
    "outcome-records.jsonl",
)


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
    for path in run_dir.iterdir():
        _require(path.name in _ARCHIVE_FILES and not path.is_symlink() and path.is_file())
    run_id = plan["run_id"]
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
                    "debit_move",
                    "handoff",
                    "plan_recorded",
                    "checkpoint",
                    "design_approved",
                }
            )
            if entry.kind == "handoff":  # a plan any worker started on was used
                _require(all(not child["attempts"] for child in f["children"].values()))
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
        RecursionError,
    ) as exc:
        raise ValueError("replan_not_proven") from exc


def pending_replan(entries: list[StageEntry]) -> StageEntry | None:
    """A request remains pending through publication until PLAN_CREATED commits."""
    for entry in reversed(entries):
        if entry.kind != "transition":
            continue
        if entry.fields.get("event") == "plan_created":
            return None
        if "replan" in entry.fields:
            return entry
    return None


def replan_dispatch(entries: list[StageEntry], story_id: str) -> tuple[str, bool] | None:
    """Identify the in-flight debit, including a crash after its returned outcome."""
    request = pending_replan(entries)
    if request is None:
        return None
    tail = entries[request.seq :]
    transitions = [e for e in tail if e.kind == "transition"]
    _require(
        [e.fields["event"] for e in transitions]
        == ["intake_accepted", "research_recorded", "design_started", "design_approved"]
    )
    auth = request.fields["replan"]
    _require(
        request.fields["event"] == "clear_block"
        and request.fields["cleared_reason"].strip()
        and auth["run_id"] == story_id
        and transitions[-1].fields["evidence"]["merge_sha"] == auth["merge_sha"]
    )
    work = [e for e in entries[transitions[-1].seq :] if e.kind != "lease"]
    if not work:
        return None
    order = ["debit", "replan_started", "replan_staged", "plan_replaced", "outcome"]
    _require([e.kind for e in work] == order[: len(work)])
    debit = work[0].fields
    dispatch_id = f"{story_id}:plan:{debit['ordinal']}"
    _require(
        debit["budget"] == "plan"
        and debit["amount"] == 1
        and debit["dispatch_id"] == dispatch_id
        and all(debit[k] is None for k in ("effect_id", "node_id", "route", "pool", "control_id"))
    )
    returned = work[-1].kind == "outcome"
    if returned:
        _require(
            work[-1].fields == {"dispatch_id": dispatch_id, "stage": "PLAN", "status": "returned"}
        )
    return dispatch_id, returned


def _pinned_inputs(ctx: StageContext, auth: dict[str, Any], approval: Any) -> BindingStore:
    store = BindingStore(
        ctx.ledger.directory.parent.parent,
        ctx.identity.repository,
        ctx.issue,
        auth["content_digest"],
    )
    _require(store.path.resolve() == store.path)
    binding = store.read()
    _require(
        binding
        and binding["self_digest"] == auth["binding_digest"]
        and all(
            binding[k] == auth[k]
            for k in ("run_id", "content_digest", "intake_seq", "intake_decision_sha256")
        )
    )
    _require(
        approval.issue == ctx.issue
        and all(
            getattr(approval, k) == auth[k]
            for k in ("merge_sha", "design_digest", "content_digest")
        )
    )
    head = run_command(["git", "rev-parse", "HEAD"], ctx.repository)
    _require(
        head.returncode == 0 and head.stdout.strip() == ctx.execution_base == auth["execution_base"]
    )
    return store


def _archive_proof(directory: Path, store: BindingStore, auth: dict[str, Any], reason: str) -> None:
    _, proof = _run_proof(directory, store, auth, reason)
    _require(all(auth[key] == value for key, value in proof.items()))


def replace_plan(
    ctx: StageContext,
    run_dir: Path,
    request: StageEntry,
    approval: Any,
    refresh: Callable[[], Any],
    invoke: Callable[[], WorkGraph],
    serialize: Callable[[WorkGraph], bytes],
) -> WorkGraph:
    """Commit the planner result before replacing graph.json; never retry an uncertain call."""
    entries = ctx.ledger.fold()
    dispatch = replan_dispatch(entries, ctx.story_id)
    if dispatch is None or pending_replan(entries) != request:
        raise ValueError("replan_not_proven")
    auth = request.fields["replan"]
    store = _pinned_inputs(ctx, auth, approval)
    budget = fold_budget(entries)
    _require(0 <= ctx.clock() < budget.deadline and budget.remaining["execute"] > 0)
    (checkpoint,) = [e for e in entries if e.kind == "checkpoint"]
    _require(checkpoint.sha256 == auth["checkpoint_digest"])
    block = next(e for e in reversed(entries[: request.seq - 1]) if e.kind == "transition")
    _require(block.fields["from"] == "EXECUTE" and block.fields["to"] == "BLOCKED")
    reason = block.fields["reason"]
    archive = run_dir / "prior-plan"
    _require(run_dir.resolve() == run_dir and not archive.is_symlink())
    markers = [
        e
        for e in entries[request.seq :]
        if e.kind in {"replan_started", "replan_staged", "plan_replaced"}
    ]
    identity = {
        "request_digest": request.sha256,
        "dispatch_id": dispatch[0],
        "run_id": ctx.story_id,
        "execution_base": ctx.execution_base,
        "prior_graph_digest": auth["graph_digest"],
        "events_bytes": auth["events_bytes"],
        "events_digest": auth["events_digest"],
        "checkpoint_digest": checkpoint.sha256,
    }
    if not markers and not archive.exists():
        _archive_proof(run_dir, store, auth, reason)
        archive.mkdir(mode=0o700)
        _fsync_dir(run_dir)
        for name in _ARCHIVE_FILES:
            _atomic_write_bytes(archive / name, _read_bytes_nofollow(run_dir / name))
    _archive_proof(archive, store, auth, reason)
    graph_path = run_dir / "graph.json"
    events_path = run_dir / "events.jsonl"
    if not markers:
        # A crash may leave a complete archive before the invocation marker.
        # It is reusable only while every active input still matches that proof.
        _require({p.name for p in run_dir.iterdir()} == {*_ARCHIVE_FILES, archive.name})
        for name in _ARCHIVE_FILES:
            _require(_read_bytes_nofollow(run_dir / name) == _read_bytes_nofollow(archive / name))
        ctx.lease.append("replan_started", identity)
        try:
            graph = cast(WorkGraph, ctx.lease.perform_effect(invoke))
        except RuntimeError as exc:
            raise ValueError("replan_failed") from exc
        fresh = refresh()
        _require(fresh is not None)
        _pinned_inputs(ctx, auth, fresh)
        _archive_proof(archive, store, auth, reason)
        raw = serialize(graph)
        payload = _json(raw)
        _require(WorkGraph.from_dict(payload) == graph)
    else:
        _require(len(markers) >= 2 and markers[0].fields == identity)
        payload = markers[1].fields["graph"]
        graph = WorkGraph.from_dict(payload)
        raw = serialize(graph)
        _require(_json(raw) == payload)

    # PLAN may append planner events, never write worker state or alter prior outputs.
    for path in run_dir.iterdir():
        _require(
            not path.is_symlink()
            and (path == archive or (path.name in _ARCHIVE_FILES and path.is_file()))
        )
    for name in ("run.json", "progress.json", "outcome-records.jsonl"):
        _require(_read_bytes_nofollow(run_dir / name) == _read_bytes_nofollow(archive / name))
    events = _read_bytes_nofollow(events_path)
    _require(
        events.startswith(_read_bytes_nofollow(archive / "events.jsonl")) and events.endswith(b"\n")
    )
    _planner_events(events[auth["events_bytes"] :], auth["event_count"])
    link = {
        **identity,
        "graph_digest": graph.digest(),
        "graph_file_digest": _digest(raw),
        "planner_events_digest": _digest(events),
        "planner_events_bytes": len(events),
    }
    staged = {**link, "graph": payload}
    if markers:
        _require(markers[1].fields == staged)
    else:
        ctx.lease.append("replan_staged", staged)
    _require(
        ctx.clock() < budget.deadline
        and _digest(_read_bytes_nofollow(run_dir / "receipt.json")) == auth["receipt_digest"]
    )
    current = _read_bytes_nofollow(graph_path)
    _require(_read_bytes_nofollow(events_path) == events)
    if len(markers) == 3:
        _require(markers[2].fields == link and current == raw)
    else:
        if current != raw:
            _require(_digest(current) == auth["graph_file_digest"])
            ctx.lease.perform_effect(lambda: _atomic_write_bytes(graph_path, raw))
        _require(
            _read_bytes_nofollow(graph_path) == raw and _read_bytes_nofollow(events_path) == events
        )
        ctx.lease.append("plan_replaced", link)
    return graph


def _planner_events(suffix: bytes, prior_count: int) -> None:
    _require(suffix and suffix.endswith(b"\n"))
    attempt = 0
    for seq, line in enumerate(suffix.splitlines(), prior_count + 1):
        row = _json(line)
        if row["type"] == "plan_started":
            attempt += 1
            data = row["data"]
            _require(
                type(data["attempt"]) is int
                and data["attempt"] == attempt
                and isinstance(data["route_id"], str)
                and data["route_id"].strip()
            )
        _require(
            attempt > 0
            and type(row["seq"]) is int
            and row["seq"] == seq
            and not row.get("node_id")
            and row["type"]
            in {
                "plan_started",
                "plan_context",
                "plan_repair_started",
                "plan_repair_terminal",
                "controller",
                "decision_signals",
                "cooldown",
            }
        )


@dataclass(frozen=True)
class PlanGeneration:
    publication_seq: int
    prior_event_count: int
    graph: WorkGraph
    link_digest: str
    execution_base: str
    design_digest: str
    merge_sha: str
    content_digest: str


def current_generation(
    run_dir: Path, *, entries: list[StageEntry] | None = None, events: bytes | None = None
) -> PlanGeneration | None:
    """Resolve a replacement from the story ledger, never from an archive marker alone.

    Pass ``events`` to check a log that was already read; the live file is then not opened.
    """
    archive = run_dir / "prior-plan"
    try:
        if entries is None:
            if run_dir.parent.name != "runs" or not run_dir.name.startswith("story-"):
                _require(not archive.exists() and not archive.is_symlink())
                return None
            ledger = StageLedger(
                run_dir.parent.parent / "lifecycle", run_dir.name, reject_symlinks=True
            )
            entries = ledger.fold()
        markers = [
            e for e in entries if e.kind in {"replan_started", "replan_staged", "plan_replaced"}
        ]
        if not markers and not archive.exists() and not archive.is_symlink():
            # Before replacement PLAN, B2 still verifies the original receipt in place.
            # Once another plan was committed, dropping the link is not a legacy run.
            for entry in entries:
                if entry.kind == "transition" and "replan" in entry.fields:
                    _require(
                        not any(
                            e.kind == "transition" and e.fields["event"] == "plan_created"
                            for e in entries[entry.seq :]
                        )
                    )
            return None
        _require(run_dir.resolve() == run_dir and archive.is_dir() and not archive.is_symlink())
        started, staged, published = markers
        _require([e.kind for e in markers] == ["replan_started", "replan_staged", "plan_replaced"])
        (request,) = [e for e in entries if e.kind == "transition" and "replan" in e.fields]
        auth = request.fields["replan"]
        link = published.fields
        _require(request.seq < started.seq < staged.seq < published.seq)
        created = next(e for e in entries[published.seq :] if e.kind == "transition")
        fence = None
        for entry in entries[: created.seq]:
            if entry.kind == "lease":
                fence = None if entry.fields["action"] == "release" else entry.fence
            elif entry.seq >= request.seq:
                _require(entry.fence == fence)
        _require(
            created.fields["event"] == "plan_created"
            and created.fields["from"] == "PLAN"
            and created.fields["to"] == "EXECUTE"
        )
        dispatch = replan_dispatch(entries[: created.seq - 1], run_dir.name)
        _require(dispatch == (link["dispatch_id"], True))
        (checkpoint,) = [e for e in entries[: published.seq] if e.kind == "checkpoint"]
        _require(checkpoint.seq < request.seq and checkpoint.sha256 == auth["checkpoint_digest"])
        _require(
            started.fields
            == {
                "request_digest": request.sha256,
                "dispatch_id": link["dispatch_id"],
                "run_id": run_dir.name,
                "execution_base": auth["execution_base"],
                "prior_graph_digest": auth["graph_digest"],
                "events_bytes": auth["events_bytes"],
                "events_digest": auth["events_digest"],
                "checkpoint_digest": checkpoint.sha256,
            }
        )
        payload = staged.fields["graph"]
        graph = WorkGraph.from_dict(payload)
        _require(
            staged.fields == {**link, "graph": payload} and started.fields.items() <= link.items()
        )
        _require(
            link["graph_digest"] == graph.digest()
            and link["graph_file_digest"]
            == _digest(json.dumps(payload, sort_keys=True, indent=2).encode())
        )
        active = _json(_read_bytes_nofollow(run_dir / "graph.json"))
        _require(active["run_id"] == run_dir.name and WorkGraph.from_dict(active) == graph)
        for key in ("repository", "issue"):
            _require(key not in active or active[key] == payload[key])
        evidence = created.fields["evidence"]
        _require(
            evidence["design_reverified"] is True
            and evidence["reused"] is False
            and evidence["graph_digest"] == link["graph_digest"]
        )
        for key in ("run_id", "execution_base", "merge_sha", "design_digest", "content_digest"):
            _require(
                payload[key] == evidence[key] == auth[key]
                and active.get(key, payload[key]) == payload[key]
            )
        store = BindingStore(
            run_dir.parent.parent / "lifecycle",
            payload["repository"],
            payload["issue"],
            auth["content_digest"],
        )
        _require(store.path.resolve() == store.path)
        binding = store.read()
        _require(
            binding
            and binding["self_digest"] == auth["binding_digest"]
            and binding["run_id"] == run_dir.name
            and binding["intake_seq"] == auth["intake_seq"]
            and binding["intake_decision_sha256"] == auth["intake_decision_sha256"]
        )
        blocked = next(e for e in reversed(entries[: request.seq - 1]) if e.kind == "transition")
        _require(blocked.fields["from"] == "EXECUTE" and blocked.fields["to"] == "BLOCKED")
        _archive_proof(archive, store, auth, blocked.fields["reason"])
        if events is None:
            events = _read_bytes_nofollow(run_dir / "events.jsonl")
        boundary = link["planner_events_bytes"]
        _require(type(boundary) is int and auth["events_bytes"] < boundary <= len(events))
        _require(
            events.startswith(_read_bytes_nofollow(archive / "events.jsonl"))
            and events.endswith(b"\n")
            and _digest(events[:boundary]) == link["planner_events_digest"]
        )
        _planner_events(events[auth["events_bytes"] : boundary], auth["event_count"])
        keys = {node.node_id for node in graph.nodes}
        next_seq = events.count(b"\n", 0, boundary) + 1
        for seq, line in enumerate(events[boundary:].splitlines(), next_seq):
            row = _json(line)
            _require(type(row["seq"]) is int and row["seq"] == seq)
            if seq == next_seq:
                _require(row["type"] == "run_started")
            if row["type"] == "plan_ready":
                _require(
                    canonical_digest(row["data"]["nodes"])
                    == canonical_digest(graph.to_dict()["nodes"])
                    and row["data"]["topology"] == graph.topology.value
                    and row["data"]["layers"] == [list(layer) for layer in graph.layers()]
                )
            if row["type"] == "run_started":
                _require(
                    row["data"]["run_id"] == run_dir.name and row["data"]["goal"] == graph.goal
                )
            if row["type"] in {
                "node_state",
                "eligibility",
                "dispatch",
                "terminal",
                "failure",
                "verify",
            }:
                _require(row["node_id"] in keys)
        return PlanGeneration(
            published.seq,
            auth["event_count"],
            graph,
            published.sha256,
            auth["execution_base"],
            auth["design_digest"],
            auth["merge_sha"],
            auth["content_digest"],
        )
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        StopIteration,
        OverflowError,
        RecursionError,
    ) as exc:
        raise OrchestrationError("replan_generation_unverifiable") from exc
