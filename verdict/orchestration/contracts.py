"""Shared contracts for Verdict's goal -> DAG -> workers -> review -> receipt run.

Pure data + validation. No I/O, no provider calls. Every other module in
``verdict.orchestration`` builds on these types, so they are deliberately small
and versioned.

Model identity: Verdict always speaks in bare OmniRoute route ids such as
``cc/claude-sonnet-5``. Harness-specific selectors (Prime's ``omniroute/`` provider
prefix, for example) are added only inside the harness executor adapter.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import PurePosixPath
from typing import Any

SCHEMA_VERSION = "verdict.orchestration/v1"

# Frontier-planner floor. plan_with_failover and the certification preflight
# both read these, so the proof the preflight mints is proof the planner admits.
PLANNER_REQUIRED_CAPABILITIES: frozenset[str] = frozenset({"tools"})
PLANNER_MIN_CONTEXT_TOKENS = 100_000
PLANNER_MAX_CAPABILITY_TIER = 2

# Barrier names the runtime actually emits.  ``barrier`` on a WorkNode must be
# one of these (or empty).  Anything else is planner prose that would be treated
# as an unrecorded barrier by completion_verdict, failing the run.
KNOWN_BARRIERS: frozenset[str] = frozenset({"integration", "ownership", "no_change"})


class OrchestrationError(ValueError):
    """Invalid plan, graph, or state transition."""


class NodeKind(str, Enum):
    IMPLEMENT = "implement"
    RESEARCH = "research"
    INTEGRATE = "integrate"
    REVIEW = "review"


# Node kinds the runtime never dispatches a worker for: they merge and verify only, so
# they cannot own files (WorkNode validation enforces it).
MERGE_ONLY_KINDS: frozenset[NodeKind] = frozenset({NodeKind.INTEGRATE, NodeKind.REVIEW})


class NodeState(str, Enum):
    """Explicit worker lifecycle. Admission is never success."""

    PLANNED = "PLANNED"
    ADMITTED = "ADMITTED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    TERMINAL_SUCCESS = "TERMINAL_SUCCESS"
    TERMINAL_FAILURE = "TERMINAL_FAILURE"
    VALIDATED = "VALIDATED"
    REJECTED = "REJECTED"
    BLOCKED = "BLOCKED"


# Legal transitions. TERMINAL_FAILURE/REJECTED may return to PLANNED for a
# same-node reassignment (the contract is preserved; only the model changes).
TRANSITIONS: Mapping[NodeState, frozenset[NodeState]] = {
    NodeState.PLANNED: frozenset({NodeState.ADMITTED, NodeState.BLOCKED}),
    NodeState.ADMITTED: frozenset({NodeState.DISPATCHED, NodeState.TERMINAL_FAILURE}),
    NodeState.DISPATCHED: frozenset({NodeState.RUNNING, NodeState.TERMINAL_FAILURE}),
    NodeState.RUNNING: frozenset({NodeState.TERMINAL_SUCCESS, NodeState.TERMINAL_FAILURE}),
    NodeState.TERMINAL_SUCCESS: frozenset({NodeState.VALIDATED, NodeState.REJECTED}),
    NodeState.TERMINAL_FAILURE: frozenset({NodeState.PLANNED, NodeState.BLOCKED}),
    NodeState.REJECTED: frozenset({NodeState.PLANNED, NodeState.BLOCKED}),
    NodeState.VALIDATED: frozenset(),
    NodeState.BLOCKED: frozenset(),
}


def check_transition(current: NodeState, target: NodeState) -> None:
    if target not in TRANSITIONS[current]:
        raise OrchestrationError(f"illegal node transition {current.value} -> {target.value}")


class Topology(str, Enum):
    """Frontier-decomposition cognition topology; chosen by deterministic rules, never by a model."""

    SOLO = "SOLO"
    WORKER_CRITIC = "WORKER_CRITIC"
    PARALLEL_WORK_UNITS = "PARALLEL_WORK_UNITS"


class RunOutcome(str, Enum):
    COMPLETE = "COMPLETE"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"


def _norm_path(value: str) -> str:
    text = str(value).strip().replace("\\", "/")
    path = PurePosixPath(text)
    if not text or path.is_absolute() or ".." in path.parts:
        raise OrchestrationError(f"owned path must be repo-relative without '..': {value!r}")
    return str(path)


def path_is_owned(owned_files: Iterable[str], path: str) -> bool:
    """True when ``path`` is one of ``owned_files`` or sits under an owned directory.

    ``owned_files`` entries are repo-relative; they are normalized the same way
    ``WorkNode`` normalizes its own. A ``path`` that is not repo-relative is not owned.
    """
    try:
        candidate = _norm_path(path)
        owned_paths = [_norm_path(owned) for owned in owned_files]
    except OrchestrationError:
        return False
    return any(
        candidate == owned or candidate.startswith(owned.rstrip("/") + "/") for owned in owned_paths
    )


@dataclass(frozen=True)
class WorkNode:
    """One bounded, independently verifiable unit of work in the DAG."""

    node_id: str
    objective: str
    kind: NodeKind = NodeKind.IMPLEMENT
    story: str = ""
    depends_on: tuple[str, ...] = ()
    owned_files: tuple[str, ...] = ()
    required_context: tuple[str, ...] = ()  # repo-relative files to hydrate (read-only)
    acceptance: tuple[str, ...] = ()
    verification_command: tuple[str, ...] = ()
    barrier: str = ""  # integration barrier name this node must pass before dependents run
    risk: str = "low"  # low | medium | high
    required_capabilities: tuple[str, ...] = ("tools",)
    coding: bool = True
    reasoning: bool = False
    min_context_tokens: int = 32_000

    def __post_init__(self) -> None:
        if not self.node_id.strip() or not self.objective.strip():
            raise OrchestrationError("node_id and objective are required")
        # Planner models sometimes emit barrier=true/false; normalize to a name.
        if isinstance(self.barrier, bool):
            object.__setattr__(self, "barrier", "integration" if self.barrier else "")
        elif not isinstance(self.barrier, str):
            object.__setattr__(self, "barrier", str(self.barrier))
        # Reject prose barriers — only known runtime barrier names are valid.
        if self.barrier and self.barrier not in KNOWN_BARRIERS:
            object.__setattr__(self, "barrier", "")
        if not isinstance(self.risk, str) or self.risk.lower() not in {"low", "medium", "high"}:
            object.__setattr__(self, "risk", "medium")
        else:
            object.__setattr__(self, "risk", self.risk.lower())
        if self.risk not in {"low", "medium", "high"}:
            raise OrchestrationError(f"{self.node_id}: risk must be low|medium|high")
        object.__setattr__(self, "kind", NodeKind(self.kind))
        object.__setattr__(self, "depends_on", tuple(self.depends_on))
        object.__setattr__(self, "owned_files", tuple(_norm_path(p) for p in self.owned_files))
        object.__setattr__(
            self, "required_context", tuple(_norm_path(p) for p in self.required_context)
        )
        object.__setattr__(self, "acceptance", tuple(self.acceptance))
        object.__setattr__(self, "verification_command", tuple(self.verification_command))
        object.__setattr__(self, "required_capabilities", tuple(self.required_capabilities))
        if self.kind is NodeKind.IMPLEMENT:
            if not self.owned_files:
                raise OrchestrationError(f"{self.node_id}: implement node needs owned_files")
            if not self.verification_command:
                raise OrchestrationError(
                    f"{self.node_id}: implement node needs a verification_command"
                )
        if self.kind in MERGE_ONLY_KINDS and self.owned_files:
            # The runtime never dispatches a worker for these nodes (it merges and verifies
            # only), so files given to one would never be written. Say where the work goes,
            # because the planner's repair call receives this message.
            raise OrchestrationError(
                f"{self.node_id}: {self.kind.value} node must not have owned_files "
                f"(got {', '.join(self.owned_files)}): it writes nothing and only merges "
                "and verifies. Move the authoring work and these files to an implement "
                "node, and make this node depends_on it"
            )
        if self.node_id in self.depends_on:
            raise OrchestrationError(f"{self.node_id}: node depends on itself")

    def owns(self, path: str) -> bool:
        return path_is_owned(self.owned_files, path)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["kind"] = self.kind.value
        return value

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any], *, allow_merge_only_owned_files: bool = False
    ) -> WorkNode:
        """Build a node from a mapping, running the same validation as the constructor.

        ``allow_merge_only_owned_files`` is for reading a persisted graph back: a run
        recorded before the merge-only rule may hold an integrate node with owned files,
        and its receipt must still verify. The files are kept exactly as recorded, so the
        graph digest is unchanged. Only ``WorkGraph.from_dict`` sets it, for a reader of a
        recorded run; the planner and a fresh ``--graph`` never do.
        """
        known = {f for f in cls.__dataclass_fields__}
        unknown = sorted(set(value) - known)
        if unknown:
            raise OrchestrationError(f"work node has unknown field(s): {unknown}")
        data = dict(value)
        for key in (
            "depends_on",
            "owned_files",
            "required_context",
            "acceptance",
            "verification_command",
            "required_capabilities",
        ):
            if key in data:
                raw = data[key]
                if isinstance(raw, str) or not isinstance(raw, Sequence):
                    raise OrchestrationError(f"{key} must be a list")
                data[key] = tuple(str(item) for item in raw)
        if allow_merge_only_owned_files and data.get("owned_files"):
            try:
                merge_only = NodeKind(data.get("kind", NodeKind.IMPLEMENT)) in MERGE_ONLY_KINDS
            except ValueError:
                merge_only = False  # the constructor reports the bad kind
            if merge_only:
                owned_files = tuple(_norm_path(p) for p in data.pop("owned_files"))
                node = cls(**data)
                object.__setattr__(node, "owned_files", owned_files)
                return node
        return cls(**data)


@dataclass(frozen=True)
class WorkGraph:
    """Validated DAG of work nodes plus the topology chosen for it."""

    goal: str
    nodes: tuple[WorkNode, ...]
    topology: Topology = Topology.PARALLEL_WORK_UNITS
    rationale: tuple[str, ...] = ()
    max_parallel: int = 3

    def __post_init__(self) -> None:
        object.__setattr__(self, "topology", Topology(self.topology))
        ids = [node.node_id for node in self.nodes]
        if not ids:
            raise OrchestrationError("graph has no nodes")
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise OrchestrationError(f"duplicate node ids: {dupes}")
        known = set(ids)
        for node in self.nodes:
            missing = sorted(set(node.depends_on) - known)
            if missing:
                raise OrchestrationError(f"{node.node_id}: unknown dependencies {missing}")
        self.layers()  # raises on cycles
        self._check_ownership()
        if self.max_parallel < 1:
            raise OrchestrationError("max_parallel must be >= 1")

    def node(self, node_id: str) -> WorkNode:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(node_id)

    def layers(self) -> tuple[tuple[str, ...], ...]:
        """Topological layers; nodes inside one layer may run concurrently."""
        remaining = {n.node_id: set(n.depends_on) for n in self.nodes}
        done: set[str] = set()
        result: list[tuple[str, ...]] = []
        while remaining:
            ready = sorted(i for i, deps in remaining.items() if deps <= done)
            if not ready:
                raise OrchestrationError(f"dependency cycle among {sorted(remaining)}")
            result.append(tuple(ready))
            done.update(ready)
            for i in ready:
                del remaining[i]
        return tuple(result)

    def ancestors(self, node_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(self.node(node_id).depends_on)
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.add(current)
                stack.extend(self.node(current).depends_on)
        return seen

    def _check_ownership(self) -> None:
        """Two writers may share a file only if one is an ancestor of the other."""
        writers = [n for n in self.nodes if n.kind is NodeKind.IMPLEMENT]
        for i, left in enumerate(writers):
            for right in writers[i + 1 :]:
                ordered = left.node_id in self.ancestors(
                    right.node_id
                ) or right.node_id in self.ancestors(left.node_id)
                if ordered:
                    continue
                overlap = sorted(set(left.owned_files) & set(right.owned_files))
                if overlap:
                    raise OrchestrationError(
                        f"concurrent nodes {left.node_id} and {right.node_id} both own {overlap}"
                    )

    def digest(self) -> str:
        return canonical_digest(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "goal": self.goal,
            "topology": self.topology.value,
            "rationale": list(self.rationale),
            "max_parallel": self.max_parallel,
            "nodes": [n.to_dict() for n in self.nodes],
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any], *, allow_merge_only_owned_files: bool = False
    ) -> WorkGraph:
        """Build a graph from a mapping, validating every node.

        Strict by default, so a fresh graph (``verdict orchestrate --graph``) cannot give an
        integrate or review node files that no worker would ever write. A reader of a
        recorded run (``graph.json`` for resume, controls and receipts) passes
        ``allow_merge_only_owned_files=True``: a run recorded before the merge-only rule may
        hold such a node, and it must still resume and its receipt still verify.
        """
        nodes = value.get("nodes")
        if not isinstance(nodes, list):
            raise OrchestrationError("graph.nodes must be a list")
        return cls(
            goal=str(value.get("goal", "")),
            nodes=tuple(
                WorkNode.from_dict(n, allow_merge_only_owned_files=allow_merge_only_owned_files)
                for n in nodes
            ),
            topology=Topology(value.get("topology", Topology.PARALLEL_WORK_UNITS.value)),
            rationale=tuple(value.get("rationale", ())),
            max_parallel=int(value.get("max_parallel", 3)),
        )


# ---------------------------------------------------------------- eligibility


class EligibilityStage(str, Enum):
    """Ordered capacity ladder. A route must pass every stage to be SELECTED."""

    DISCOVERED = "DISCOVERED"  # present in live OmniRoute inventory
    ENTITLED = "ENTITLED"  # an active provider account/connection backs it
    HEALTHY = "HEALTHY"  # fresh 1-token inference probe succeeded
    AVAILABLE = "AVAILABLE"  # no active cooldown / quota-reset window
    TASK_ELIGIBLE = "TASK_ELIGIBLE"  # capabilities, context, frontier policy fit
    SELECTED = "SELECTED"


STAGE_ORDER: tuple[EligibilityStage, ...] = tuple(EligibilityStage)


class CapacityClass(str, Enum):
    """Economic class, derived from account evidence (never from a model name)."""

    SUBSCRIPTION = "subscription"
    FREE = "free"
    METERED = "metered"
    UNKNOWN = "unknown"


class ProbeClass(str, Enum):
    """Which probe qualified a route for work.

    ``AGENTIC``     — 3-turn tool task (read, edit, confirm). Required for
                      implementation workers on FREE routes.
    ``SINGLE_CALL`` — one tool-call ping. Qualifies for chat/summary only.
    ``NONE``        — no probe in the cache (subscription/metered routes that
                      bypass the agentic gate).
    """

    AGENTIC = "agentic"
    SINGLE_CALL = "single_call"
    NONE = "none"


@dataclass(frozen=True)
class RouteVerdict:
    """Why one route did or did not reach a given ladder stage.

    The optional fields under BOD-277 (``rank_components`` and the
    capability/price columns) expose values the real ranking already uses.
    They are additive: unknown values are ``None`` (never ``0`` or ``"available"``
    defaults). Existing keys on ``to_dict`` are unchanged.
    """

    route_id: str
    provider: str
    reached: EligibilityStage | None  # highest stage passed; None = not even discovered
    failed_stage: EligibilityStage | None
    reason: str
    capacity_class: CapacityClass = CapacityClass.UNKNOWN
    plan_label: str = ""  # sanitized account plan label, e.g. "claude_max"
    cooldown_until: str | None = None  # ISO-8601 UTC
    rank: int | None = None
    # BOD-277: authoritative rank inputs (populated when the real selector ran).
    # Keys mirror EligibilityLadder._rank_key exactly:
    # ``capacity_order`` (int), ``slack`` (int), ``price`` (float | None),
    # ``provider_pref`` (int), ``load`` (int), ``fit`` (int), ``route_id`` (str).
    # ``price`` is None when the inventory has no explicit pricing (unknown).
    rank_components: Mapping[str, Any] | None = None
    # Capability facts the assessment already has. Missing = None (UNKNOWN).
    capability_tier: int | None = None
    context_window: int | None = None
    supports_tools: bool | None = None
    supports_structured_output: bool | None = None
    price: float | None = None  # marginal metered price per 1M tokens; None = unknown
    # AC6: non-secret capacity/cooldown provenance.
    # pool: backend pool id (e.g. "openrouter-free" for kilocode+openrouter:free)
    pool: str = ""
    # capacity_evidence: the named signal used by the classifier (e.g. "import_free_only",
    # "plan_label", "zero_pricing", "positive_pricing") or "unknown:<reason>".
    capacity_evidence: str = ""
    # cooldown_scope: the key under which the cooldown was recorded
    # ("route:<id>", "provider:<name>", or "pool:<name>"), never an email or token.
    cooldown_scope: str = ""
    agentic_capability: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "route_id": self.route_id,
            "provider": self.provider,
            "reached": self.reached.value if self.reached else None,
            "failed_stage": self.failed_stage.value if self.failed_stage else None,
            "reason": self.reason,
            "capacity_class": self.capacity_class.value,
            "plan_label": self.plan_label,
            "cooldown_until": self.cooldown_until,
            "rank": self.rank,
            # AC6: non-secret provenance always included (empty string = unknown).
            "pool": self.pool,
            "capacity_evidence": self.capacity_evidence,
            "cooldown_scope": self.cooldown_scope,
        }
        # BOD-277 additive keys: emitted only when a value is known, so
        # existing consumers see the pre-BOD-277 shape when the ladder did
        # not compute rank components (e.g. failed before ranking).
        if self.agentic_capability is not None:
            data["agentic_capability"] = dict(self.agentic_capability)
        if self.rank_components is not None:
            data["rank_components"] = dict(self.rank_components)
        if self.capability_tier is not None:
            data["capability_tier"] = self.capability_tier
        if self.context_window is not None:
            data["context_window"] = self.context_window
        if self.supports_tools is not None:
            data["supports_tools"] = self.supports_tools
        if self.supports_structured_output is not None:
            data["supports_structured_output"] = self.supports_structured_output
        if self.price is not None:
            data["price"] = self.price
        return data


@dataclass(frozen=True)
class TaskRequirements:
    """What a node needs from a model (input to TASK_ELIGIBLE)."""

    required_capabilities: frozenset[str] = frozenset({"tools"})
    min_context_tokens: int = 32_000
    coding: bool = True
    reasoning: bool = False
    frontier_worthy: bool = False
    task_category: str = "general"  # coding | debugging | review | documentation | general; feeds OmniRoute advisory rankings
    exclude_routes: frozenset[str] = frozenset()  # e.g. implementer ids for an independent reviewer
    exclude_families: frozenset[str] = frozenset()  # e.g. {"claude"} to force a different family
    exclude_pools: frozenset[str] = frozenset()  # failed credential pools, not model families
    # BOD-271 sufficiency floor. Capability tiers: 0 = frontier ... 3 = small/fast.
    # A route whose tier number is ABOVE this is insufficient for the work and is
    # hard-dropped before ranking.  Ordering among sufficient routes depends on
    # ``role_ordering``: worker nodes prefer the cheapest sufficient route
    # (slack=0 wins), while planner/reviewer roles prefer the strongest admitted
    # route (highest rating or tier wins).
    max_capability_tier: int = 3
    # Escalation ceiling: after repeated judged failures, the runtime narrows
    # the selection to routes strictly stronger than the failing tier by setting
    # this to (failing_tier - 1).  Applied in addition to max_capability_tier;
    # the effective ceiling is min(max_capability_tier, escalation_max_tier).
    # None means no escalation ceiling is in effect.
    escalation_max_tier: int | None = None
    # Capacity class restriction for escalation.  When not None, only routes
    # whose capacity class is in this set are eligible during the escalated
    # attempt.  Used for tier-0 escalation to restrict selection to
    # subscription/free routes and prevent accidental selection of METERED
    # (pay-per-token) or UNKNOWN-capacity tier-0 routes.
    # None   = no restriction (default; non-escalated selection path).
    # frozenset() (empty) = restriction active but nothing allowed → escalation
    #   produces no candidates and _drive emits 'escalation_exhausted'.  This
    #   is the case when the operator passed --capacity metered (or any flag
    #   whose intersection with {SUBSCRIPTION, FREE} is empty).
    escalation_capacity_classes: frozenset[CapacityClass] | None = None
    # Goal-derived family for usage history, independent of role capability gates.
    task_family: str | None = None
    # Selection ordering within a capacity class.  Worker/implement nodes use
    # "cheapest_sufficient_first" so the least-capable route that still meets
    # the floor wins.  Planner and reviewer roles use "strongest_first" so the
    # highest-rated admitted route is preferred (decomposition quality matters
    # more than marginal cost on control-plane calls).
    role_ordering: str = "cheapest_sufficient_first"
    # Arena advisory role for VR lookup.  "implement" uses the agent/webdev/text
    # chain; "planner" uses text/webdev; "reviewer" uses webdev/text.
    # None means the arena snapshot is not consulted for this node.
    arena_role: str | None = None
    # The kind of the work node this selection is for (``NodeKind`` value), set only by
    # ``for_node``. It keys the verified success rank; None means no success ranking.
    node_kind: str | None = None

    @classmethod
    def for_node(cls, node: WorkNode, **overrides: Any) -> TaskRequirements:
        base = cls(
            required_capabilities=frozenset(node.required_capabilities),
            min_context_tokens=node.min_context_tokens,
            coding=node.coding,
            reasoning=node.reasoning,
            frontier_worthy=node.risk == "high" or node.kind in {NodeKind.REVIEW},
            max_capability_tier=required_capability_tier(node),
            node_kind=node.kind.value,
        )
        return cls(**{**asdict(base), **overrides})


# ---------------------------------------------------------------- execution


@dataclass(frozen=True)
class AttemptUsage:
    """Observed token usage (and optional cost) for one worker attempt.

    When a worker uses tools it makes several assistant turns. Each turn
    re-sends the full conversation history, so ``input_tokens`` across turns
    are independently billed (not double-counted context). Summing them gives
    the total tokens *sent* over the attempt, which is the right measure of
    economic cost even though earlier turns' context overlaps.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None  # None unless actually reported; never fabricated
    tokens_source: str | None = None  # e.g. "prime_stdout", "http_header"
    turns: int | None = None  # count of distinct assistant messages summed
    cost_note: str | None = None  # why cost_usd is None when the worker gave none (never a 0)


@dataclass(frozen=True)
class WorkerTerminal:
    """Terminal result of one worker attempt, as observed by the executor adapter."""

    ok: bool
    output: str = ""
    model: str = ""  # route id actually reported by the harness
    stop_reason: str = ""
    error: str = ""  # raw sanitized error text when ok=False
    status_code: int | None = None
    retry_after_seconds: float | None = None
    duration_seconds: float = 0.0
    session_ref: str = ""  # harness session/journal pointer for provenance
    usage: AttemptUsage | None = None  # per-attempt token/cost evidence (BOD-203)
    executor_kind: str = ""  # adapter-attested provenance; empty means unknown
    harness: str = (
        ""  # executor backend that ran this attempt ('prime-headless' | 'direct-gateway')
    )
    served_check: dict[str, Any] | None = None  # ServedCheck.to_dict() for this response
    research_fetches: tuple[dict[str, Any], ...] | None = None
    # An executor that signs a per-attempt worker assignment names it by digest (never the
    # credential) and says what ``verdict serve`` recorded under it: ``{"assignment_digest",
    # "serve_receipts": {"status", "reason", "requests", "requests_waived",
    # "requirement_waivers"}}`` (``verdict.orchestration.serve_evidence``). None for every executor
    # that signs nothing, and for an attempt that never launched a worker.
    worker_assignment: dict[str, Any] | None = None
    fault_type: str = ""  # S06 labeled fault; empty when no S06 fault was injected


# Node-level FAIL_CLOSED categories recorded when no route could be selected. They
# name no attempt and carry no verdict on the task, so retry counting and
# calibration labels skip them. Defined once: the runtime emits them, controls
# and calibration read them.
POOL_EXHAUSTED = "pool_exhausted"
PROBE_BUDGET_EXHAUSTED = "probe_budget_exhausted"
# A reroute selection that ended because the run was cancelled or out of time is
# not an empty pool; these name the real stop so the receipt does not claim one.
NO_ROUTE_DEADLINE = "deadline"
NO_ROUTE_CANCELLED = "cancelled"
NO_ROUTE_CATEGORIES = frozenset(
    {POOL_EXHAUSTED, PROBE_BUDGET_EXHAUSTED, NO_ROUTE_DEADLINE, NO_ROUTE_CANCELLED}
)


@dataclass(frozen=True)
class FailureClassification:
    """Normalized failure and bounded corrective action."""

    category: str  # e.g. rate_limited, quota_exhausted, authentication, payment_required,
    # permission, unsupported, timeout, stalled, upstream_temporary,
    # transport_temporary, malformed_response, empty_output,
    # no_final_answer, model_mismatch, verification_failed,
    # ownership_violation, unknown
    action: str  # REROUTE | RETRY_INFRA | CORRECT_IMPLEMENTATION | REHYDRATE | BLOCK
    cooldown_seconds: float
    scope: str  # "route" | "provider" | "none"
    evidence: str = ""


# ---------------------------------------------------------------- events

EVENT_TYPES = frozenset(
    {
        "run_started",
        "understand",
        "plan_started",
        "plan_ready",
        "plan_context",  # repo-map digest recorded before the planning call
        "plan_repair_started",  # planner asked the same route to fix an invalid plan
        "plan_repair_terminal",
        "hydrate",
        "pack_miss",
        "pack_withdraw",
        "topology",
        "eligibility",
        "preflight",
        "node_state",
        "selection",
        "dispatch",
        "exposure",  # #1591: the variation about to be sent, committed before the worker call
        "heartbeat",
        "terminal",
        "failure",
        "cooldown",
        "reassign",
        "salvage",
        "checkpoint",  # #1566: owned-file commit on the node branch at the run deadline
        "restore",
        "verify",
        "repo_gate",  # BOD-289: individual repo quality-gate result
        "repo_gates",  # BOD-289: deterministic discovery (including none declared)
        "barrier",
        "integrate",
        "review",
        "remediation",
        "controller",
        "decision_signals",  # SHADOW decision signals
        "review_attempt",  # BOD-224: one per reviewer attempt
        "repack",  # BOD-272: context budget shrunk after a context-length overflow
        "rehydrate",  # BOD-272: same-route retry with failing verification evidence
        "decision_signals_context_budget",  # BOD-203 AC3: advisory context budget
        "control",  # BOD-276: external run/node control requests + acknowledgements
        "executor_map_unmatched",  # BOD-284: --executor-map keys not in the final plan
        "openspec_admission",  # BOD-205: change contract admission
        "openspec_conformance",  # BOD-205: strict OpenSpec validation evidence
        "operator_policy_denied",  # BOD-340: approved policy refused the run
        "salvage_clear_error",  # BOD-308: clear_salvage_dir failed after a rejected attempt
        "acp_worker_quarantined",  # ADR-056: a checkout kept because its worker is not proven gone
        "escalation",  # capability escalation: next attempt must use a stronger route
        "escalation_exhausted",  # capability escalation: already at strongest known tier
        "lint_autofix",  # safe lint + format applied to owned changed files before gates
        "run_finished",
    }
)


# Run-view stage tags. The controller narrates each event as ``[STAGE] text``.
STAGES: tuple[str, ...] = (
    "GOAL",
    "UNDERSTAND",
    "CONTROLLER",
    "PLAN",
    "DAG",
    "SELECT",
    "HYDRATE",
    "WORKERS",
    "QUOTA/COOLDOWN",
    "FAILURE/REASSIGN",
    "VERIFY",
    "REVIEW",
)


@dataclass(frozen=True)
class RunEvent:
    """One append-only event. The TUI and receipts are both projections of these."""

    seq: int
    at: str  # ISO-8601 UTC
    type: str
    node_id: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in EVENT_TYPES:
            raise OrchestrationError(f"unknown event type {self.type!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "type": self.type,
            "node_id": self.node_id,
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RunEvent:
        return cls(
            seq=int(value["seq"]),
            at=str(value["at"]),
            type=str(value["type"]),
            node_id=str(value.get("node_id", "")),
            data=dict(value.get("data") or {}),
        )


def canonical_digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def route_provider(route_id: str) -> str:
    return route_id.split("/", 1)[0].strip().lower()


def route_family(route_id: str) -> str:
    """Coarse model family used for reviewer independence (claude, gpt, gemini, ...)."""
    tail = route_id.lower().split("/")[-1]
    for family in (
        "claude",
        "gpt",
        "gemini",
        "grok",
        "qwen",
        "deepseek",
        "glm",
        "kimi",
        "llama",
        "mistral",
        "nemotron",
        "minimax",
    ):
        if family in tail:
            return family
    return tail.split("-")[0]


def dedupe(items: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


# ---------------------------------------------------------------- component protocols
# Parallel implementation units code against these; the runtime composes them.

import inspect  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Protocol  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402


class WorkerExecutor(Protocol):
    """Runs ONE prompt on ONE exact route in ONE working directory, to a terminal result.

    Must never raise for provider/transport failures: those become
    ``WorkerTerminal(ok=False, ...)``. Must enforce ``timeout_seconds`` itself.
    ``route_id`` is a bare OmniRoute id (``cc/claude-sonnet-5``).

    An executor MAY also accept an optional ``tools: bool = True`` keyword.
    ``tools=False`` asks for an answer-only call with no agent tools (planning
    needs only a JSON answer). Executors without the keyword are called
    exactly as before; see :func:`run_executor`.

    An executor MAY also report the gateway it sends to, as a ``gateway_origin``
    attribute (a URL), or a ``gateway_origin_for(node_id, *, route_id, cwd)``
    method (wrappers that route per node, executors that bind the checked origin
    to the launch); see :func:`executor_gateway_origin`.
    The runtime denies a send when that origin differs from the origin the
    dispatch permit binds, and also when the executor reports no origin at all.
    ``PrimeHeadlessExecutor`` reports its provider's ``baseUrl`` from the
    ``models.json`` copy in the launch dir it pins for that route and ``cwd``. Executors that
    send nowhere (fake, offline demo) declare :data:`LOCAL_EXECUTOR_ORIGIN`. An executor whose
    workers send through ``verdict serve`` instead of the gateway (``OpenCodeExecutor``) reports
    the serve origin it really calls as a :class:`WorkerServeOrigin`; the runtime compares that
    one with the dispatch authority's worker serve origin, never with its gateway origin.

    An executor MAY also accept an optional ``effort: str | None`` keyword.
    A string is the chosen thinking level for that call only. ``None`` means
    the policy omitted the provider override. Executors that do not accept
    the keyword are called exactly as before. Omitted (the sentinel, not
    ``None``) keeps the executor's own constructor default.

    An executor MAY also accept optional ``run_id: str | None`` and ``node_id: str | None``
    keywords: the id of the run (the run directory's name, the id the run receipt shows) and of
    the node the attempt is for. An executor that signs a per-attempt credential bound to them
    (``OpenCodeExecutor``) needs both and fails closed without them. They are passed only when
    the caller has them (a worker attempt; planner calls have no node) and only to executors that
    accept the keyword, so every other executor is called exactly as before.
    """

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal: ...


_DEFAULT_PORTS = {"http": 80, "https": 443}

#: The origin an executor that never touches the network declares (scripted,
#: fake and offline demo executors). It matches any dispatch authority; no
#: executor that sends to a gateway may use it.
LOCAL_EXECUTOR_ORIGIN = "local:"


class WorkerServeOrigin(str):
    """The ``verdict serve`` origin an executor's workers really send through.

    A reported origin of this type is bound to the dispatch authority's worker serve origin
    (:func:`dispatch_origin_problem`); any other reported origin is bound to its gateway
    origin. The type is the declaration: a URL read from a configuration file or from another
    executor is a plain ``str`` and so cannot claim the serve binding, and it survives the
    wrappers that delegate :func:`executor_gateway_origin` (``MixedExecutor``,
    ``FaultInjectingExecutor``). Only an executor that sends through serve builds one, from the
    address it really calls.
    """

    __slots__ = ()


def normalize_gateway_origin(url: str) -> str | None:
    """``scheme://host:port`` of ``url`` (lower-case, default port explicit, path dropped).

    None when ``url`` does not parse as an origin (no scheme, no host or an invalid
    port): such an origin equals nothing, not even itself.
    """
    try:
        parsed = urlsplit(url.strip())
        explicit_port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = explicit_port if explicit_port is not None else _DEFAULT_PORTS.get(scheme)
    if not scheme or not host or port is None:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


def executor_gateway_origin(
    executor: object, node_id: str, *, route_id: str, cwd: Path
) -> str | None:
    """The gateway URL ``executor`` reports for the send of ``node_id`` on ``route_id``
    in ``cwd`` as given, or None when unknown.

    ``route_id`` and ``cwd`` are exactly what the executor's ``run`` will receive,
    so an executor can bind the checked origin to that launch.
    """
    resolve = getattr(executor, "gateway_origin_for", None)
    origin = (
        resolve(node_id, route_id=route_id, cwd=cwd)
        if callable(resolve)
        else getattr(executor, "gateway_origin", None)
    )
    return origin if isinstance(origin, str) and origin else None


def release_executor_origin_pin(
    executor: object, node_id: str, *, route_id: str, cwd: Path
) -> None:
    """Tell ``executor`` the checked send on ``route_id`` in ``cwd`` will not run.

    Executors that pin launch state in ``gateway_origin_for`` free it in an
    optional ``release_origin_pin(node_id, *, route_id, cwd)`` method.
    """
    release = getattr(executor, "release_origin_pin", None)
    if callable(release):
        release(node_id, route_id=route_id, cwd=cwd)


def gateway_origin_matches(reported: str, bound: str) -> bool:
    """True only when both origins parse and are the same; an unparseable one fails closed.

    :data:`LOCAL_EXECUTOR_ORIGIN` matches any bound origin: that executor sends nothing.
    """
    if reported == LOCAL_EXECUTOR_ORIGIN:
        return True
    origin = normalize_gateway_origin(reported)
    return origin is not None and origin == normalize_gateway_origin(bound)


def dispatch_origin_problem(
    reported: str | None, *, gateway_origin: str, worker_serve_origin: str | None
) -> str | None:
    """Why a send reported as coming from ``reported`` must not start, or None when it may.

    ``reported`` is :func:`executor_gateway_origin`'s answer. None is unknown. A
    :class:`WorkerServeOrigin` must equal ``worker_serve_origin`` (both normalised and
    parseable; :data:`LOCAL_EXECUTOR_ORIGIN` matches nothing here) and is never compared with
    ``gateway_origin``; with no ``worker_serve_origin`` bound it is refused. Any other origin
    is compared with ``gateway_origin`` exactly as :func:`gateway_origin_matches` does.
    """
    if reported is None:
        return "executor origin unknown"
    if isinstance(reported, WorkerServeOrigin):
        if worker_serve_origin is None:
            return "executor origin mismatch: no worker serve origin is bound"
        origin = normalize_gateway_origin(reported)
        if origin is None or origin != normalize_gateway_origin(worker_serve_origin):
            return "executor origin mismatch"
        return None
    if not gateway_origin_matches(reported, gateway_origin):
        return "executor origin mismatch"
    return None


def _accepts_tools_flag(executor: object) -> bool:
    """True when ``executor.run`` takes a ``tools`` keyword (or ``**kwargs``)."""
    return _accepts_keyword(executor, "tools")


class _EffortOmitted:
    def __repr__(self) -> str:
        return "EFFORT_OMITTED"


#: Distinguishes "caller did not pass effort" from explicit ``None``.
EFFORT_OMITTED = _EffortOmitted()


def _accepts_keyword(executor: object, name: str) -> bool:
    """True when ``executor.run`` takes ``name`` or ``**kwargs``."""
    try:
        params = inspect.signature(executor.run).parameters  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


async def run_executor(
    executor: WorkerExecutor,
    prompt: str,
    *,
    route_id: str,
    cwd: Path,
    timeout_seconds: float,
    tools: bool = True,
    effort: Any = EFFORT_OMITTED,
    run_id: str | None = None,
    node_id: str | None = None,
) -> WorkerTerminal:
    """Call ``executor.run``; pass optional keywords only to executors that accept them.

    With ``tools=True``, effort omitted and no ids, the call is byte-identical to a
    plain ``executor.run(...)``, so existing executors and fakes are unchanged.  ``run_id`` and
    ``node_id`` are offered only when given (``None`` is "the caller has none", never a value).
    """
    kwargs: dict[str, Any] = {}
    if not tools and _accepts_keyword(executor, "tools"):
        kwargs["tools"] = False
    if effort is not EFFORT_OMITTED and _accepts_keyword(executor, "effort"):
        kwargs["effort"] = effort
    if run_id is not None and _accepts_keyword(executor, "run_id"):
        kwargs["run_id"] = run_id
    if node_id is not None and _accepts_keyword(executor, "node_id"):
        kwargs["node_id"] = node_id
    if not kwargs:
        return await executor.run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )
    return await executor.run(
        prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds, **kwargs
    )


def _answer_only(executor: object) -> bool:
    """Whether ``executor`` (or the executor every wrapper layer delegates to) is answer-only."""
    seen: set[int] = set()
    current: object | None = executor
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "answer_only_supported", False):
            return True
        picker = getattr(current, "_pick", None)
        current = (
            picker(PurePosixPath(".")) if callable(picker) else getattr(current, "inner", None)
        )
    return False


class AnswerOnlyExecutor:
    """Adapter for planner calls that need one answer, not an agent loop.

    Only executors that declare ``answer_only_supported = True`` qualify (the
    direct gateway's chat/completions call, scripted test executors); wrappers
    qualify through the executor they wrap. Prime headless has no answer-only
    mode, so wrapping it is refused instead of silently planning with tools.
    """

    def __init__(self, inner: WorkerExecutor) -> None:
        self.inner = inner
        if not _answer_only(inner):
            raise OrchestrationError(
                "planner executor must support answer-only execution; use direct-gateway "
                "for planning instead of Prime headless"
            )

    async def run(
        self,
        prompt: str,
        *,
        route_id: str,
        cwd: Path,
        timeout_seconds: float,
        effort: Any = EFFORT_OMITTED,
    ) -> WorkerTerminal:
        return await run_executor(
            self.inner,
            prompt,
            route_id=route_id,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            tools=False,
            effort=effort,
        )


class ModelSelector(Protocol):
    """DISCOVERED -> ENTITLED -> HEALTHY -> AVAILABLE -> TASK_ELIGIBLE -> SELECTED."""

    def evaluate(
        self, requirements: TaskRequirements, *, now: datetime
    ) -> tuple[RouteVerdict, ...]:
        """Every discovered route with its ladder verdict; SELECTED-capable ones ranked."""
        ...

    @property
    def last_select_stats(self) -> dict[str, int]:
        """Post-probe statistics from the most recent select() call."""
        ...

    def select(
        self, requirements: TaskRequirements, *, now: datetime
    ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
        """Best route (may probe lazily) or None, plus the verdicts considered."""
        ...

    def record_failure(
        self, route_id: str, failure: FailureClassification, *, now: datetime
    ) -> None: ...

    def record_success(self, route_id: str, *, now: datetime) -> None: ...

    def inventory_route_ids(self) -> list[str]:
        """Route IDs in the inventory (those with a provider prefix)."""
        ...

    def set_planner_band(self, band: Any) -> None:
        """Inject a BandComputation so _assess_all re-sorts planner candidates."""
        ...


class FailureClassifier(Protocol):
    def classify(self, terminal: WorkerTerminal, *, now: datetime) -> FailureClassification: ...


class Reviewer(Protocol):
    """Independent semantic review of an integrated diff."""

    async def review(
        self,
        *,
        repo: Path,
        base_ref: str,
        head_ref: str,
        background: str,
        exclude_routes: frozenset[str],
        exclude_families: frozenset[str],
    ) -> ReviewResult: ...


@dataclass(frozen=True)
class ReviewFinding:
    severity: str  # critical | high | medium | low | info
    category: str
    file: str
    line: int | None
    message: str

    def blocking(self) -> bool:
        return self.severity in {"critical", "high"}


@dataclass(frozen=True)
class ReviewResult:
    """Fail-closed review result: ``passed`` only when the review really ran and is clean."""

    status: str  # PASS | FAIL | ERROR
    reviewer: str  # e.g. "open-code-review v1.12.9"
    route_id: str  # model that performed the review
    findings: tuple[ReviewFinding, ...] = ()
    raw_ref: str = ""  # path to raw reviewer output
    detail: str = ""
    observed_model: str = ""  # model actually reported by the reviewer payload (may be empty)
    # Every reviewer attempt (route, status, failure category/scope/cooldown).
    attempts: tuple[dict[str, object], ...] = ()
    # Issue #1137: comment-posting tool calls the reviewer made that OCR dropped
    # (for example malformed JSON). Their findings are unknown, so a review with
    # any lost call is never a clean PASS.
    findings_lost: int = 0
    # Token budget used for this review invocation and how it was determined.
    # source: "scaled" (auto-computed), "flag" (--review-token-budget),
    #         "env" (VERDICT_REVIEW_TOKEN_BUDGET), "default" (floor, no changed files).
    token_budget_used: int = 0
    token_budget_source: str = ""

    @property
    def passed(self) -> bool:
        return (
            self.status == "PASS"
            and self.findings_lost == 0
            and not any(f.blocking() for f in self.findings)
        )


def require_launchable(selector: Any, route_id: str, *, surface: str) -> None:
    """Assert the launch gate on selectors that carry an admitted set.

    Selectors without ``require_launchable`` (no canonical admission attached)
    are left to their own membership rules.
    """
    gate = getattr(selector, "require_launchable", None)
    if callable(gate):
        gate(route_id, surface=surface)


def dispatch_blocker(selector: Any, route_id: str, now: datetime) -> str | None:
    """Pre-dispatch revalidation (BOD-223) on selectors that support it.

    Returns the blocking evidence key when the route or its provider became
    ineligible after selection; ``None`` means the route may launch.
    """
    check = getattr(selector, "dispatch_blocker", None)
    if callable(check):
        result = check(route_id, now=now)
        return str(result) if result else None
    return None


def required_capability_tier(node: WorkNode) -> int:
    """Sufficiency floor derived from the work itself, not from model reputation.

    Review and high-risk work need a strong model (tier <= 1); medium-risk or
    reasoning-heavy work needs at least a mid-tier model (<= 2); low-risk
    bounded work may use any tier. The floor only removes insufficient
    candidates; ranking then prefers the cheapest sufficient one.
    """
    if node.kind is NodeKind.REVIEW or node.risk == "high":
        return 1
    if node.risk == "medium" or node.reasoning:
        return 2
    return 3
