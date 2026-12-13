import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

from verdict.admit_prove_confirm import gate_admit_prove_confirm
from verdict.availability import is_opaque_route_id
from verdict.candidate_pool import (
    HEALTH_OK,
    CandidatePoolError,
    CandidatePoolReceipt,
    OutcomeObservation,
    RouteEvidence,
    RouteHealth,
    build_candidate_pool,
)
from verdict.capability_gate import TaskRequirements, derive_requirements, gate_capability
from verdict.capacity import (
    CapacityClass,
    billing_capacity_override,
    capacity_of,
    subscription_window_spent_metered,
)
from verdict.chooser import apply_best_of_admitted
from verdict.classifier import classify
from verdict.context_pack import ContextPlan
from verdict.cost_ledger import CostTerm
from verdict.discovery import fetch_models
from verdict.effective_capability import AssistanceCost, AssistancePlan
from verdict.eligibility import EligibilityGate
from verdict.escalation import scan
from verdict.expected_cost import ExpectedStrategyCost
from verdict.free_tier_admit import (
    DEFAULT_CHEAP_PATH_TOKEN_BUDGET,
    FAIL_CLOSED_REASON,
    NO_ELIGIBLE_TARGET,
    REASON_OPAQUE_ROUTE_DISALLOWED,
    REASON_REQUIRED_UNKNOWN,
    FreeTierAdmitReceipt,
    LiveAdmitError,
    NamedDrop,
    OmniRouteAdmitSnapshot,
    admit_free_tier_active,
    build_cheap_path_context_pack,
    execute_offload_chat,
    expand_admit_for_worthiness,
    load_omniroute_admit_snapshot,
    normalize_omniroute_origin,
    omniroute_endpoint_from_env,
)
from verdict.logger import log_decision
from verdict.metadata.mapping import IdentityMap, load_identity_map
from verdict.metadata.records import ModelMetadataError
from verdict.metadata.store import (
    MetadataSnapshot,
    default_store_path,
    load_store,
    lookup_omniroute_id,
)
from verdict.model_passports import ModelPassport
from verdict.models import (
    CONTEXT_WORKER_ASSIGNMENT,
    AdmissionProof,
    ModelInfo,
    ProviderConfig,
    RoutingDecision,
)
from verdict.outcome_shadow import (
    attach_outcome_shadow,
    load_verified_outcome_observations,
    resolve_outcome_shadow_roots,
    resolve_outcome_shadow_sink,
)
from verdict.planner import StructuredPlanner
from verdict.probes import ProbeTransport, openai_probe_transport
from verdict.router import select_best_eligible_model, select_best_model
from verdict.task_profile import TaskProfile, TaskProfileError, profile_task
from verdict.worker_assignment import VerifiedWorkerAssignment
from verdict.worthiness import classify_worthiness

_LOG = logging.getLogger(__name__)
# Wall-clock instant bound for one route() call; see IntelligenceService._request_clock.
_REQUEST_NOW: ContextVar[datetime | None] = ContextVar("verdict_request_now", default=None)

_T = TypeVar("_T")


class StateLane:
    """One worker thread that runs the request path's blocking state work, one job at a time.

    ``verdict serve`` decides a request, records its evidence, commits its dispatch permit and
    records its observation with synchronous file and database work.  Run on the event loop that
    work stalls ``/health`` and every other request for as long as it takes (seconds on a large
    receipt store).  The app owns one lane and awaits it from the handlers, so the loop stays
    free while decisions keep today's serial order: a single worker runs jobs in the order they
    were submitted, and a job is submitted the moment ``run`` is called.

    This is not the *assigned lane* (``IntelligenceService._route_assigned``, the route a worker
    request is pinned to); that is one of the things this runs.

    ``run`` copies the caller's context into the job (the request's fixed instant is a context
    variable) and shields the job from the waiter: a waiter that is cancelled, for example by a
    client that disconnected mid-stream, never cancels a job that is still queued, so the terminal
    evidence write it submitted still lands, in order.  A closed lane refuses ``submit`` but
    still takes ``submit_cleanup``, for the terminal write of a request that was cancelled.
    Nothing the lane takes ever runs on the caller's thread, closed or not.
    Never hold the lane across an upstream call: it would serialise all upstream traffic.
    """

    def __init__(self, *, name: str = "verdict-state-lane") -> None:
        self._name = name
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._lock = threading.Lock()
        self._closed = False
        # The worker was shut down because the lane was closed with nothing pending; a cleanup
        # that arrives later gets a fresh one (``_enqueue``).
        self._retired = False
        # Strong references to every job not yet finished, so ``aclose`` can drain them.
        self._pending: set[Future[Any]] = set()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def drained(self) -> bool:
        """True once the lane is closed and every job it took has finished."""
        with self._lock:
            return self._closed and not self._pending

    def submit(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> Future[_T]:
        """Queue ``fn`` behind every earlier job, with a copy of the caller's context."""
        context = contextvars.copy_context()
        with self._lock:
            if self._closed:
                raise RuntimeError("the state lane is closed")
            future = self._enqueue(context, fn, args, kwargs)
        future.add_done_callback(self._forget)
        return future

    def submit_cleanup(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> Future[_T]:
        """Queue ``fn`` as cleanup: taken even after the lane is closed to new work.

        A closed lane refuses ``submit``, but the terminal write of a request that was cancelled
        is not new work: its decision row already exists and nothing else would end it.  A
        cleanup is queued behind every earlier job and runs on the lane's worker, never on the
        caller's thread, however long ``aclose`` waited and whether or not it gave up: the bound
        ends the wait, not the queue.  A close waits for the cleanups accepted while it waits.
        If the worker has retired (the lane was closed and drained) a fresh one takes the
        cleanup and retires again when it is idle.  The future holds the result or the error;
        nothing is raised, so a cancellation is never replaced by it.
        """
        context = contextvars.copy_context()
        try:
            with self._lock:
                queued = self._enqueue(context, fn, args, kwargs)
        except RuntimeError as error:  # no worker can be started (the interpreter is exiting)
            failed: Future[_T] = Future()
            failed.set_exception(error)
            return failed
        queued.add_done_callback(self._forget)
        return queued

    def _enqueue(
        self,
        context: contextvars.Context,
        fn: Callable[..., _T],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Future[_T]:
        """Queue one job; the caller holds ``_lock``."""
        if self._retired:
            # Only a cleanup gets here (``submit`` refuses once closed) and nothing is pending,
            # so the fresh worker has no earlier job to overtake.
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self._name)
            self._retired = False
        future = self._executor.submit(context.run, lambda: fn(*args, **kwargs))
        self._pending.add(future)
        return future

    def _forget(self, future: Future[Any]) -> None:
        with self._lock:
            self._pending.discard(future)
            self._retire_if_idle()

    def _retire_if_idle(self) -> None:
        """Stop the worker once the lane is closed and nothing is pending; the caller holds the lock.

        The worker is never stopped while a job is pending, so a close that gave up waiting
        cannot strand or overtake queued work.  ``shutdown(wait=False)`` lets an idle worker exit
        and a running one finish its queue first.
        """
        if self._closed and not self._pending and not self._retired:
            self._retired = True
            self._executor.shutdown(wait=False)

    async def run(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """Run ``fn`` on the lane and return its result or raise its exception.

        Submission happens at this call, in call order.  If the waiter is cancelled the job still
        runs; only the wait ends.
        """
        waiter = asyncio.wrap_future(self.submit(fn, *args, **kwargs))
        return await asyncio.shield(waiter)

    async def run_cleanup(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
        """``run`` for cleanup: ``submit_cleanup``'s job, shielded from a cancelled waiter."""
        return await asyncio.shield(asyncio.wrap_future(self.submit_cleanup(fn, *args, **kwargs)))

    async def aclose(self, *, timeout: float = 10.0) -> None:
        """Refuse new jobs and wait up to ``timeout`` seconds for the queued ones.

        The wait is bounded so the loop is never held at shutdown; it is the only thing that
        ends at the bound.  Jobs still queued then are not cancelled and the worker is not
        stopped: it runs them, and any cleanup that arrives, to completion on its own thread in
        order (a terminal evidence write is never dropped), and exits once it has nothing left.
        Cleanups accepted while the wait lasts (``submit_cleanup``) are waited for too.
        The worker retires when the lane is drained, even when this wait is itself cancelled.
        """
        with self._lock:
            self._closed = True
        deadline = time.monotonic() + timeout
        try:
            while True:
                with self._lock:
                    pending = list(self._pending)
                remaining = deadline - time.monotonic()
                if not pending or remaining <= 0:
                    break
                await asyncio.wait(
                    [asyncio.wrap_future(future) for future in pending], timeout=remaining
                )
        finally:
            with self._lock:
                self._retire_if_idle()


def _bind_context_plan(assistance_plan: AssistancePlan, plan: ContextPlan) -> AssistancePlan:
    """Attach a plan and bind the mutated assistance payload to a fresh digest."""
    updated = replace(
        assistance_plan,
        context_plan_requirements=plan.to_dict(),
        assistance_cost=replace(
            assistance_plan.assistance_cost,
            context_tokens=plan.estimated_input_tokens or plan.input_token_budget,
            tool_tokens=max(assistance_plan.assistance_cost.tool_tokens, plan.tool_token_reserve),
        ),
    )
    payload = updated.to_dict()
    payload.pop("plan_id", None)
    payload.pop("evidence_digest", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"
    return replace(updated, plan_id=f"ecp:{digest[7:23]}", evidence_digest=digest)


def _cost_with_context_plan(
    cost: ExpectedStrategyCost, *, new_assistance: AssistanceCost, plan: ContextPlan
) -> ExpectedStrategyCost:
    """Rebind hydration/tool/output resource estimates without inventing a price."""
    targets = {"hydration": new_assistance.context_tokens, "tools": new_assistance.tool_tokens}
    execution_tokens = next(
        (
            int(term.amount)
            for term in cost.terms
            if term.kind == "execution" and term.unit == "tokens" and term.amount is not None
        ),
        0,
    )
    if execution_tokens < plan.output_token_reserve:
        targets["execution"] = plan.output_token_reserve

    rates: dict[str, tuple[Decimal, CostTerm]] = {}
    for token_term in cost.terms:
        if token_term.unit != "tokens" or token_term.amount in (None, Decimal("0")):
            continue
        usd_term = next(
            (
                item
                for item in cost.terms
                if item.kind == token_term.kind
                and item.unit == "usd"
                and item.amount is not None
                and item.status != "unknown"
            ),
            None,
        )
        if usd_term is not None:
            usd_amount = usd_term.amount
            token_amount = token_term.amount
            assert usd_amount is not None and token_amount is not None
            rates[token_term.kind] = (usd_amount / token_amount, usd_term)

    revised = [
        term
        for term in cost.terms
        if term.kind not in targets
        or (
            term.unit != "tokens"
            and not (
                term.unit == "usd"
                and term.kind in rates
                and term.status != "unknown"
                and term.amount is not None
            )
        )
    ]
    for kind, tokens in targets.items():
        if tokens <= 0:
            continue
        revised.append(
            CostTerm(kind=kind, amount=Decimal(tokens), unit="tokens", status="estimated")
        )
        rate_and_template = rates.get(kind)
        if rate_and_template is not None:
            rate, price_template = rate_and_template
            revised.append(
                replace(price_template, amount=rate * Decimal(tokens), status="estimated")
            )
    return ExpectedStrategyCost.build(
        strategy_id=cost.strategy_id,
        trajectory_id=cost.trajectory_id,
        terms=tuple(revised),
        policy_mode=cost.policy_mode,
        free_first_preferred=cost.free_first_preferred,
        qualified=cost.qualified,
        is_free=cost.is_free,
        notes=cost.notes,
    )


# Kept "development" deliberately (S2-F F3, evidence in sprint2/s2-f-report.md).
# No fail-closed guarantee depends on this default:
# - admission: unknown/error/timeout candidates are excluded unless the operator
#   opts in with VERDICT_ALLOW_UNVERIFIED_DEV (EligibilityGate default False);
# - API serve: api._route_with_intelligence forces require_execution_path_authority
#   regardless of profile.
# "production" additionally makes serve_path_authority_required() true for every
# IntelligenceService.route caller (CLI route, scripts/prime_supervisor.py), makes
# VERDICT_ALLOW_UNVERIFIED_DEV inert, and changes /v1/route/explain exclusions.
# Set LLMGATE_INTELLIGENCE_PROFILE=production to opt in.
DEFAULT_PROFILE = "development"
DEGRADED_PROFILE = "degraded"
DEFAULT_TIMEOUT_MS = 1000
DEFAULT_CANDIDATE_TOP_K = 4
REASON_CANDIDATE_POOL_NOT_SHORTLISTED = "candidate_pool_not_shortlisted"
TASK_INSTRUCTIONS_OMITTED_REASON = (
    "denied — task instructions exceed the cheap-path context budget and were not packed"
)


@dataclass
class ReadinessReport:
    status: str
    production_ready: bool
    profile: str
    managed_backend_status: str
    degraded_mode: bool
    policy_version: str
    reason: str
    adapter_versions: dict[str, str]


@dataclass
class RankedCandidate:
    """Advisory ranking row retained for embedders using ``rank()``."""

    model_id: str
    score: float
    reasoning: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class IntelligenceRanking:
    """Advisory ranking result; it cannot bypass EligibilityGate."""

    ranked: list[RankedCandidate]
    task_spec_id: str
    profile: str


#: The task family of every request on the assigned lane.  A worker is an agent with tools, and
#: ``agentic`` carries the largest context-plan allowance, so the size gate errs toward failing
#: closed.  It is a constant: neither the text nor a ``task_family`` field in the body selects it.
ASSIGNED_TASK_FAMILY = "agentic"
#: The tier the lane records: the one ``evidence._TIER_TO_POLICY_FLOOR`` maps to ``best_effort``,
#: so evidence never claims a floor the lane did not compute.
ASSIGNED_TIER = 3
LANE_FLAG = "worker_assigned_lane"
LANE_STREAMING_WAIVED_FLAG = "worker_assignment_streaming_waived"
LANE_PROTECTED_FLAG = "worker_assignment_protected_denied"
#: The lane never classifies a request from its text, and its receipts say so.
LANE_TASK_CLASS = "unclassified"
LANE_CLASS_REASON = "worker_assignment:text_classification_skipped"
LANE_WAIVER_REASON = "verified_worker_assignment"
REASON_ROUTE_NOT_IN_INVENTORY = "route_not_in_inventory"
LANE_PROTECTED_REASON = "protected work is never offloaded to an assigned route"
#: Codes in a denial's receipt id for a route no named check dropped, and for a receipt that held
#: a route other than the signed one (the defence-in-depth refusal in ``_assigned_decision``).
LANE_NO_NAMED_DROP_CODE = "no_named_drop"
LANE_NOT_ONLY_ROUTE_CODE = "not_the_only_admitted_route"
#: Requirements a verified assignment waives for the capability gate.  ``streaming`` only: no
#: route in the real metadata store carries a streaming fact, and a route that cannot stream
#: fails upstream and recovery reroutes it.  ``tools`` is never waived.
_LANE_WAIVABLE_REQUIREMENTS = ("streaming",)


def _lane_receipt_id(seed: Sequence[str]) -> str:
    """``vrct_`` plus 24 hex of a SHA-256 over one compact JSON array of strings.

    The ids are free text (they may hold ``|`` or quotes), so the seed is a JSON array of
    strings, never a delimiter join: two seeds that differ in any element can not encode alike.
    """
    encoded = json.dumps(list(seed), separators=(",", ":"), ensure_ascii=True)
    return "vrct_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def assigned_receipt_id(
    route_id: str, profile_digest: str, assignment: VerifiedWorkerAssignment
) -> str:
    """The lane's receipt id for an admitted decision, from an injective encoding of its ids.

    The id is also the persisted routing attempt id, so a collision would merge two nodes'
    routing attribution.
    """
    return _lane_receipt_id(
        ["worker-assignment/v1", route_id, profile_digest, assignment.run_id, assignment.node_id]
    )


def assigned_denial_receipt_id(
    profile_digest: str, assignment: VerifiedWorkerAssignment, reason_code: str
) -> str:
    """The lane's receipt id for a denied decision: the assignment's own identity, never a constant.

    A denied receipt has no chosen route, so without an id the persisted routing attempt id falls
    back to a hash of the task class, which is the same on the lane for every denial, and the
    store keeps only the first denial's root.  The seed holds the pinned route, the request's
    profile digest, the run and node ids, the payload digest (so a new attempt's assignment gets
    its own root) and the code of the check that dropped the route (so a second, different denial
    of one assignment is not hidden behind the first).  Its tag differs from an admitted
    decision's, so a denial and an admission of one assignment never share a root.
    """
    return _lane_receipt_id(
        [
            "worker-assignment-denied/v1",
            assignment.route_id,
            profile_digest,
            assignment.run_id,
            assignment.node_id,
            assignment.assignment_digest,
            reason_code,
        ]
    )


def _assignment_record(assignment: VerifiedWorkerAssignment) -> dict[str, Any]:
    """What serve's receipts say about the assignment: ids, expiry and a payload digest."""
    return {
        "route_id": assignment.route_id,
        "run_id": assignment.run_id,
        "node_id": assignment.node_id,
        "expires_at": assignment.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assignment_digest": assignment.assignment_digest,
    }


def prepared_task_profile(
    task: str,
    context: dict[str, Any],
    *,
    planner: StructuredPlanner | None = None,
    assigned: bool = False,
) -> tuple[TaskRequirements, TaskProfile]:
    """Normalize request floors once for both admission and relay proof scope.

    ``assigned`` is the mode for a verified worker assignment.  The planner is not consulted (no
    capability is inferred from the text), the requirements come from request fields only, and
    the family is :data:`ASSIGNED_TASK_FAMILY`.  ``streaming`` stays in the requirements and so
    in the digest: a waiver, where one applies, is made on the gate's copy of the profile, never
    here.  The assigned lane and the relay both call this with the same text and context, so the
    proof the lane mints scopes the digest the relay recomputes.
    """
    from verdict.execution_path import ExecutionPathRequest

    context = dict(context)
    # Server-only relay bookkeeping. Keep it off the profile digest, but pass
    # it to proof minting: only anthropic.messages is bound into the scope.
    relay_protocol = context.pop("_relay_protocol", None)
    if relay_protocol == "anthropic.messages":
        context["_messages_protocol"] = relay_protocol
    nested = context.get("execution_path_request")
    flags = (
        "tools_required",
        "reasoning_required",
        "structured_output_required",
        "streaming_required",
        "vision_required",
    )
    if isinstance(nested, ExecutionPathRequest):
        nested = {
            name: getattr(nested, name) for name in (*flags, "min_context_tokens", "task_family")
        }
    if isinstance(nested, dict):
        floors = [
            value
            for value in (
                context.get("min_context"),
                context.get("min_context_tokens"),
                nested.get("min_context_tokens"),
            )
            if isinstance(value, int) and not isinstance(value, bool) and value > 0
        ]
        if floors:
            context["min_context"] = context["min_context_tokens"] = max(floors)
        for flag in flags:
            if context.get(flag) is True or nested.get(flag) is True:
                context[flag] = True
        if "task_family" not in context and nested.get("task_family") is not None:
            context["task_family"] = nested["task_family"]

    planner_caps: tuple[str, ...] = ()
    if not assigned:
        try:
            planned = (planner or StructuredPlanner()).plan(task, context=context).task_spec
            planner_caps = tuple(planned.required_capabilities)
        except Exception:
            planner_caps = ()
    requirements = derive_requirements(task, context, planner_capabilities=planner_caps)
    if assigned:
        context = {**context, "task_family": ASSIGNED_TASK_FAMILY}
    return requirements, profile_task(task, context=context, requirements=requirements)


def _omission_reason_counts(omissions: Sequence[str]) -> dict[str, int]:
    """Counts only, by fixed reason code — never the raw root path or run id.

    Every omission string from :func:`load_verified_outcome_observations` is
    ``<path-or-id-segments>:<reason_code>``; the reason code is always the
    last colon-separated segment. This is the only part a public receipt may
    carry; the full omission string (which can contain a local filesystem
    path) stays in the local log only.
    """
    counts: dict[str, int] = {}
    for item in omissions:
        reason = item.rsplit(":", 1)[-1] if item else "unknown"
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def _confirmed_unavailable_routes(confirmation: dict[str, Any] | None) -> frozenset[str]:
    """Accept only current, explicit negative passport observations as unavailable."""
    from verdict.orchestration.health_cache import PERMIT_PROOF_MAX_VALIDITY_SECONDS

    rows = confirmation.get("passport") if confirmation is not None else None
    if not isinstance(rows, list):
        return frozenset()
    now = datetime.now(timezone.utc)
    unavailable: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or (
            row.get("auth_state") != "unauthorized" and row.get("availability_state") != "denied"
        ):
            continue
        route_id = row.get("identity_id")
        qualified_at = row.get("qualified_at")
        observed_at = row.get("observed_at")
        expires_at = row.get("expires_at")
        if (
            not isinstance(route_id, str)
            or not isinstance(qualified_at, str)
            or not isinstance(observed_at, str)
            or not isinstance(expires_at, str)
        ):
            continue
        try:
            qualified, observed, expires = (
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                for value in (qualified_at, observed_at, expires_at)
            )
            if any(
                value.tzinfo is None or value.utcoffset() is None
                for value in (qualified, observed, expires)
            ):
                continue
            if not (qualified <= observed <= now < expires):
                continue
            if (now - qualified).total_seconds() >= PERMIT_PROOF_MAX_VALIDITY_SECONDS:
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        unavailable.add(route_id)
    return frozenset(unavailable)


def _chosen_route_proof(
    receipt: FreeTierAdmitReceipt, chosen: str, provider: str, context: dict[str, Any]
) -> dict[str, AdmissionProof]:
    """Relay admission proof for the chosen route only, from the admit receipt's evidence.

    Missing evidence (gateway origin, profile digest, receipt id or a fresh
    passport row) mints nothing, so the relay keeps denying dispatch.
    """
    from verdict.relay import admission_proof, dispatch_scope

    gateway_origin = context.get("_dispatch_gateway_origin")
    if (
        not isinstance(gateway_origin, str)
        or not receipt.task_profile_digest
        or not receipt.receipt_id
    ):
        return {}
    confirmation = {
        "admitted": list(receipt.admitted),
        "receipt_id": receipt.receipt_id,
        "passport": [row.to_dict() if hasattr(row, "to_dict") else row for row in receipt.passport],
    }
    scope = dispatch_scope(
        gateway_origin=gateway_origin,
        provider=provider,
        model=chosen,
        route_id=chosen,
        profile_digest=receipt.task_profile_digest,
    )
    proof = admission_proof(
        confirmation,
        route_id=chosen,
        scope=scope,
        authorization_digest=receipt.receipt_id,
        provider=provider,
        model=chosen,
        now=datetime.now(timezone.utc),
    )
    return {chosen: proof} if proof is not None else {}


class IntelligenceService:
    def __init__(
        self,
        primary_model: str,
        providers: dict[str, ProviderConfig],
        profile: str,
        log_path: str,
        log_full_task: bool,
        discovery_ttl: int,
        timeout_ms: int = 1000,
        frontier_allowlist: tuple[str, ...] | None = None,
        allow_client_model_override: bool = False,
        planner: StructuredPlanner | None = None,
        eligibility_gate: EligibilityGate | None = None,
        allow_offline: bool = False,
        admit_snapshot: OmniRouteAdmitSnapshot | None = None,
        offload_executor: Any | None = None,
        execute_offload: bool | None = None,
        passports: dict[str, ModelPassport] | None = None,
        confirm_transport: ProbeTransport | None = None,
        passport_store_path: Path | None = None,
        admit_now: datetime | None = None,
        workspace_root: Path | str | None = None,
        context_roots: Sequence[str] | None = None,
        mcp_root: Path | str | None = None,
        metadata_snapshot: MetadataSnapshot | None = None,
        metadata_store_path: Path | str | None = None,
        identity_map: IdentityMap | None = None,
        require_execution_path_authority: bool | None = None,
        candidate_top_k: int = DEFAULT_CANDIDATE_TOP_K,
        receipt_store: Any | None = None,
        persist_routing_receipts: bool = True,
        decision_signal_provider: Any | None = None,
        outcome_shadow_roots: Sequence[Path | str] | None = None,
    ):
        self.primary_model = primary_model
        self.providers = providers
        self.profile = profile
        self.log_path = log_path
        self.log_full_task = log_full_task
        self.discovery_ttl = discovery_ttl
        self.timeout_ms = timeout_ms
        self.frontier_allowlist = frontier_allowlist
        self.allow_client_model_override = allow_client_model_override
        self.planner = planner or StructuredPlanner()
        # Issue #57: single-source-of-truth eligibility gate consulted before
        # any ranking.  When None, routing falls back to catalog truth only.
        self.eligibility_gate = eligibility_gate
        # Issue #265 (V1-002): allow_offline=True keeps every decision readable
        # without network or subprocess probes — static catalog truth only.
        self.allow_offline = allow_offline
        self.admit_snapshot = admit_snapshot
        self.offload_executor = offload_executor
        # None = execute only for a live (non-fixture) snapshot.
        self.execute_offload = execute_offload
        # Serve admit gate: fresh prove-at-rest passports ∩ budgeted confirm.
        # None passports → load from prove-at-rest store at request time.
        self.passports = passports
        self.confirm_transport = confirm_transport
        self.passport_store_path = passport_store_path
        self.admit_now = admit_now
        self.workspace_root = workspace_root
        self.context_roots = tuple(context_roots) if context_roots is not None else None
        self.mcp_root = mcp_root
        self.metadata_snapshot = metadata_snapshot
        self.metadata_store_path = metadata_store_path
        self.identity_map = identity_map
        # Production/default serve fails closed without an execution-path decision.
        # None = derive from profile / VERDICT_REQUIRE_EXECUTION_PATH / context.
        self.require_execution_path_authority = require_execution_path_authority
        if candidate_top_k < 1:
            raise ValueError("candidate_top_k must be >= 1")
        self.candidate_top_k = candidate_top_k
        self.receipt_store = receipt_store
        self.persist_routing_receipts = persist_routing_receipts
        # Optional decision signal provider for ADVISORY mode.
        # None = no advisory; set to a DecisionSignalProvider-compatible object
        # to collect signals and apply advisory reordering in ADVISORY mode.
        # Default: consult factory.provider_from_env() so production callers get
        # a live provider without needing to pass it explicitly (item B.1).
        if decision_signal_provider is None:
            from verdict.decision_signals.factory import provider_from_env as _pfn

            decision_signal_provider = _pfn()
        self.decision_signal_provider = decision_signal_provider
        # BOD-304 shadow roots: None → env resolve; explicit empty → disabled.
        if outcome_shadow_roots is None:
            self.outcome_shadow_roots = resolve_outcome_shadow_roots(None)
        else:
            self.outcome_shadow_roots = resolve_outcome_shadow_roots(outcome_shadow_roots)
        # BOD-426: persist every shadow block; sink path derives from the same env var.
        self.outcome_shadow_sink = resolve_outcome_shadow_sink()
        # Request-time OmniRoute evidence cache. A failed refresh never erases
        # the last complete snapshot; cold-start authority mode still fails closed.
        self._admit_snapshot_lkg: OmniRouteAdmitSnapshot | None = None
        self._admit_snapshot_endpoint: tuple[str, str | None] | None = None
        self._admit_snapshot_loaded_at: float = 0.0
        self._admit_snapshot_refresh_error: str | None = None
        # The serial worker lane ``verdict serve`` attaches at startup so a decision runs off the
        # event loop.  None (every other caller) decides inline, exactly as before.
        self.state_lane: StateLane | None = None
        # Catalog routing does not depend on managed intelligence backends.
        self.managed_backend_status = "offline" if allow_offline else "not_used"
        self._policy_version = "policy-2026-07-13.1"

    @property
    def admit_now(self) -> datetime | None:
        """Injected admission clock (tests and replay); ``None`` means wall-clock UTC."""
        return self._admit_now

    @admit_now.setter
    def admit_now(self, value: datetime | None) -> None:
        # A naive instant cannot be compared with the aware timestamps in the
        # health cache and passports; reject it here instead of failing per request.
        if value is not None and (
            not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
        ):
            raise ValueError("admit_now must be a timezone-aware datetime or None")
        self._admit_now = value

    @property
    def _now(self) -> datetime:
        """The one timezone-aware instant for admission and health-cache checks.

        Order: the injected ``admit_now``, else the instant bound for the current
        request by ``_request_clock``, else the current UTC time.
        """
        if self._admit_now is not None:
            return self._admit_now
        bound = _REQUEST_NOW.get()
        return bound if bound is not None else datetime.now(timezone.utc)

    @contextlib.contextmanager
    def _request_clock(self) -> Iterator[None]:
        """Bind one wall-clock instant for every ``_now`` read in this request.

        A ContextVar keeps concurrent requests on the shared service apart. A
        nested call reuses the instant its caller already bound.
        """
        if _REQUEST_NOW.get() is not None:
            yield
            return
        token = _REQUEST_NOW.set(datetime.now(timezone.utc))
        try:
            yield
        finally:
            _REQUEST_NOW.reset(token)

    async def rank(self, eligible: list[ModelInfo], task_spec: Any) -> IntelligenceRanking:
        """Return a deterministic advisory ordering for already-eligible rows."""
        ranked = [
            RankedCandidate(
                model_id=model.id,
                score=1.0 - index * 0.1,
                reasoning=f"Intelligence ranked #{index + 1} for task",
            )
            for index, model in enumerate(eligible)
        ]
        return IntelligenceRanking(
            ranked=ranked,
            task_spec_id=str(getattr(task_spec, "prompt", ""))[:50],
            profile=self.profile,
        )

    def static_catalog(self) -> list[ModelInfo]:
        """Build routing candidates from configured provider models only.

        This is the allow_offline decision surface (issue #265): every row is
        derived from static configuration, never from network discovery, so
        the result is deterministic and readable without connectivity.
        """
        candidates: list[ModelInfo] = []
        for provider_name, cfg in self.providers.items():
            for model_id, model_cfg in cfg.models.items():
                candidates.append(
                    ModelInfo(
                        id=model_id,
                        provider=provider_name,
                        capability_tier=classify(model_id),
                        capabilities=frozenset(model_cfg.capabilities),
                        max_tokens=model_cfg.max_tokens,
                        cost_per_1k=model_cfg.cost_per_1k,
                        pricing=dict(model_cfg.pricing),
                        is_available=True,
                        availability_state="eligible",
                        source="static_catalog",
                    )
                )
        return candidates

    def readiness(self) -> ReadinessReport:
        return ReadinessReport(
            status="ready",
            production_ready=True,
            profile=self.profile,
            managed_backend_status=self.managed_backend_status,
            degraded_mode=False,
            policy_version=self._policy_version,
            reason="ready",
            adapter_versions={},
        )

    async def route(
        self,
        task: str | dict[str, Any],
        criticality: str = "medium",
        context: dict[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> RoutingDecision:
        """Route ``task``. ``request_id`` (when the caller already owns one) is stamped
        on the decision *before* it is logged so post-execution outcome receipts
        can join back to this row."""
        with self._request_clock():
            lane = self.state_lane
            if lane is None:
                return self._route(task, criticality, context, request_id=request_id)
            # The fixed request instant is bound above, in this task's context, and ``run``
            # copies the context into the lane thread.  The decision is all synchronous state
            # work: it runs there so the event loop stays free for /health and cheap refusals.
            return await lane.run(self._route, task, criticality, context, request_id=request_id)

    def _route(
        self,
        task: str | dict[str, Any],
        criticality: str,
        context: dict[str, Any] | None,
        *,
        request_id: str | None,
    ) -> RoutingDecision:
        start_t = time.time()

        # Handle envelope input
        if isinstance(task, dict):
            # Extract fields from envelope
            task_str = task.get("task", "")
            # Allow overriding criticality and context from envelope
            if "criticality" in task:
                criticality = task["criticality"]
            if "context" in task:
                context = task["context"]
        else:
            task_str = task

        # ExecutionPathDecision is sole strategy authority on
        # the serve path. Legacy free-tier/chooser/ranker paths are feeds or
        # explicit migration escapes only — never silent inventors.
        from verdict.execution_path import ExecutionPathError
        from verdict.serve_path import (
            LEGACY_NON_AUTHORITY_FLAG,
            SERVE_PATH_AUTHORITY_FLAG,
            TracedExecutionPathError,
            require_serve_path_decision,
            resolve_execution_path_decision,
            routing_trace,
            selected_route_dispatch_identity,
            serve_path_authority_required,
        )

        trace_stages: dict[str, Any] | None = None
        if (
            isinstance(context, dict)
            and "execution_path_request" in context
            and isinstance(context.get(CONTEXT_WORKER_ASSIGNMENT), VerifiedWorkerAssignment)
        ):
            # The execution-path flow below selects its own offer and never reaches
            # ``_decision_from_admit``, where a worker's assigned route is pinned.  Pinned
            # execution-path support for workers is not built (operator decision, 2026-11-24):
            # the relay rejects the combination with 400 first, and this refuses it for any
            # other caller rather than let a worker request select another route.
            raise ExecutionPathError(
                "a worker request with an assigned route must not carry execution_path_request"
            )
        if isinstance(context, dict) and "execution_path_request" in context:
            context = dict(context)
            context["execution_path_request"], trace_stages = (
                self._prepare_traced_execution_path_request(
                    task_str, criticality, context, context["execution_path_request"]
                )
            )
        ep = resolve_execution_path_decision(context if isinstance(context, dict) else None)
        require_authority = serve_path_authority_required(
            profile=self.profile,
            context=context if isinstance(context, dict) else None,
            require_execution_path_authority=self.require_execution_path_authority,
        )
        if ep is not None:
            # Built once from this request's stages and its one optimizer decision.
            trace = routing_trace(trace_stages, ep)
            try:
                require_serve_path_decision(ep, surface="intelligence.route")
            except ExecutionPathError as exc:
                raise TracedExecutionPathError(str(exc), trace) from exc
            identity = selected_route_dispatch_identity(ep)
            payload = ep.to_dict()
            elapsed = (time.time() - start_t) * 1000
            safety = [
                SERVE_PATH_AUTHORITY_FLAG,
                f"bod104_strategy:{payload.get('selected_strategy')}",
            ]
            if identity.get("gateway"):
                safety.append(f"bod104_gateway:{identity['gateway']}")
            if identity.get("route_id"):
                safety.append(f"bod104_route_id:{identity['route_id']}")
            from verdict.execution_path import ExecutionPathRequest
            from verdict.relay import admission_proof, dispatch_scope

            ep_request = (
                context.get("execution_path_request") if isinstance(context, dict) else None
            )
            gateway_origin = (
                context.get("_dispatch_gateway_origin") if isinstance(context, dict) else None
            )
            proofs = {}
            if isinstance(ep_request, ExecutionPathRequest) and isinstance(gateway_origin, str):
                profile_digest = next(
                    (
                        item.split("=", 1)[1]
                        for item in ep_request.assumptions
                        if item.startswith("task_profile=")
                    ),
                    "",
                )
                confirmation = (
                    ep_request.pool_receipt.confirmation
                    if ep_request.pool_receipt is not None
                    else None
                )
                if profile_digest:
                    positions = (
                        {
                            row.route_id: index
                            for index, row in enumerate(ep_request.pool_receipt.shortlist)
                        }
                        if ep_request.pool_receipt is not None
                        else {}
                    )
                    for offer in sorted(
                        ep_request.offers, key=lambda o: positions.get(o.route.route_id, 0)
                    ):
                        route = offer.route
                        scope = dispatch_scope(
                            gateway_origin=gateway_origin,
                            provider=route.provider,
                            model=route.model,
                            route_id=route.route_id,
                            profile_digest=profile_digest,
                            protocol=context.get("_messages_protocol")
                            if isinstance(context, dict)
                            else None,
                        )
                        proof = admission_proof(
                            confirmation,
                            route_id=route.route_id,
                            scope=scope,
                            authorization_digest=ep.decision_digest,
                            provider=route.provider,
                            model=route.model,
                            now=self._now,
                        )
                        if proof is not None:
                            proofs[route.route_id] = proof
            alternatives = [
                proof.model for proof in proofs.values() if proof.model != identity["model"]
            ]
            capacities = {}
            if isinstance(ep_request, ExecutionPathRequest) and ep_request.pool_receipt is not None:
                capacities = {
                    row.route_id: row.capacity_order for row in ep_request.pool_receipt.shortlist
                }
            candidate_states = [
                {
                    "model_id": proof.model,
                    "route_id": route_id,
                    "admitted": True,
                    "capacity_order": capacities.get(route_id),
                }
                for route_id, proof in proofs.items()
            ]
            if isinstance(ep_request, ExecutionPathRequest) and ep_request.pool_receipt is not None:
                snapshot, _, _, _ = self._load_admit_snapshot()
                if snapshot is not None:
                    dropped = [row.route_id for row in ep_request.pool_receipt.hard_drops]
                    dropped_capacity = self._route_capacity(snapshot, dropped)
                    candidate_states.extend(
                        {
                            "model_id": route_id,
                            "route_id": route_id,
                            "admitted": False,
                            "capacity_order": 0,
                        }
                        for route_id in dropped
                        if dropped_capacity.get(route_id) == CapacityClass.FREE
                    )
            if isinstance(ep_request, ExecutionPathRequest) and ep_request.pool_receipt is not None:
                possible_free = ep_request.pool_receipt.possible_free_routes
                unavailable = _confirmed_unavailable_routes(ep_request.pool_receipt.confirmation)
                if possible_free is None or any(
                    route not in proofs and route not in unavailable for route in possible_free
                ):
                    safety.append("free_supply_unknown")
            selected_capacity = capacities.get(identity.get("route_id", ""))
            if selected_capacity == 1 and "free_supply_unknown" not in safety:
                safety.extend(
                    ["fallback: subscription", "fallback_reason: no free route qualifies"]
                )
            if capacities and any(value in (0, 1, 2) for value in capacities.values()):
                safety.append("subscription_fallback_policy")
            dec = RoutingDecision(
                model=str(identity["model"]),
                provider=str(identity.get("provider") or "unknown"),
                tier=int(identity.get("capability_tier") or 2),
                reason=(f"bod104:{payload.get('selected_strategy')}:{payload.get('why_selected')}"),
                latency_ms=elapsed,
                logged=bool(self.log_path),
                request_id=request_id or "",
                decision="selected",
                safety_flags=safety,
                admission_proofs=proofs,
                alternatives=alternatives,
                candidate_states=candidate_states,
                routing_trace=trace,
            )
            if self.log_path:
                log_decision(self.log_path, task_str, 2, dec, self.log_full_task)
            return dec
        if require_authority:
            raise ExecutionPathError(
                "missing ExecutionPathDecision; strategy must come from "
                "execution_path.optimize_execution_path"
            )

        # Legacy feed path (explicit migration / non-production only).
        legacy_safety = [LEGACY_NON_AUTHORITY_FLAG]

        # A verified worker assignment takes its own lane: the pinned route, every per-route
        # gate, and none of the text-based second guesses below.  It sits after the authority
        # raise (production never reaches it) and never falls through to the legacy path.
        assignment = context.get(CONTEXT_WORKER_ASSIGNMENT) if isinstance(context, dict) else None
        if isinstance(assignment, VerifiedWorkerAssignment) and isinstance(context, dict):
            return self._route_assigned(
                task_str,
                criticality,
                context,
                assignment,
                request_id=request_id,
                started=start_t,
                safety=legacy_safety,
            )

        # Fallback to strict heuristic scan
        eff_tier, heuristic_reason = scan(task_str)

        # Planning estimates task capability needs. Criticality is retained as a
        # safety floor, not as a model selector: identical task semantics have
        # identical selection requirements unless a protected floor applies.
        # Initialise explicitly before the try-block so the advisory
        # block can read it directly without locals() or type: ignore tricks.
        _route_task_spec: Any = None
        try:
            _route_task_spec = self.planner.plan(
                task_str, context=context, criticality=criticality
            ).task_spec
            task_spec = _route_task_spec
            task_tier = {"low": 3, "medium": 2, "high": 1}.get(task_spec.effort, 2)
        except Exception:
            task_tier = 2

        # Convert criticality string to required tier max
        tide_map = {"critical": 0, "high": 1, "medium": 2, "low": 3}
        req_tier = tide_map.get(criticality.lower(), 2)

        esc_reason: str = ""
        escalated = False

        if eff_tier is not None and eff_tier < req_tier:
            req_tier = eff_tier
            esc_reason = heuristic_reason or ""
            escalated = True

        safety_floor = req_tier if req_tier <= 1 else 3
        final_tier = min(task_tier, safety_floor, eff_tier if eff_tier is not None else 3)

        if final_tier > 0 and not self.allow_offline:
            offload = self._offload_free_tier(
                task_str, final_tier, escalated, esc_reason, context=context
            )
            if offload is not None:
                elapsed = (time.time() - start_t) * 1000
                flags = list(offload.safety_flags or [])
                for flag in legacy_safety:
                    if flag not in flags:
                        flags.append(flag)
                dec = RoutingDecision(
                    **{
                        **offload.__dict__,
                        "latency_ms": elapsed,
                        "logged": bool(self.log_path),
                        "request_id": request_id or offload.request_id,
                        "safety_flags": flags,
                    }
                )
                if self.log_path:
                    log_decision(self.log_path, task_str, req_tier, dec, self.log_full_task)
                return dec

        if self.allow_offline:
            # Static catalog only: no /v1/models discovery, no probes.
            candidates = self.static_catalog()
        else:
            candidates = []
            for name, cfg in self.providers.items():
                candidates.extend(fetch_models(name, cfg, self.discovery_ttl))

        # Issue #57: filter candidates by live eligibility BEFORE any ranking.
        # The gate is the single source of truth shared with the explain
        # endpoint, so no downstream ranker can reintroduce an excluded model.
        eligibility = None
        if self.eligibility_gate is not None:
            eligibility = self.eligibility_gate.evaluate(
                candidates, protected=(final_tier == 0), dev_mode=(self.profile == "development")
            )
            candidates = eligibility.eligible

        # ADVISORY mode: collect signals, reorder the valid/admitted set,
        # then pick best_model from the advisory-ordered front.
        # Must not execute when task is protected (final_tier == 0), no provider,
        # ExecutionPathDecision present (already returned above), or mode != ADVISORY.
        _advisory_influence_flags: list[str] = []
        _advisory_signals: Any = None
        _advisory_privacy: str | None = None
        if final_tier != 0:
            try:
                import threading as _threading

                from verdict.decision_signals.advisory import advise_order
                from verdict.decision_signals.contracts import DecisionQuestionV1
                from verdict.decision_signals.shadow import get_signals_mode as _get_mode

                _adv_mode = _get_mode()  # single authoritative parser
                _provider = self.decision_signal_provider
                if _adv_mode == "ADVISORY" and _provider is not None:
                    # Item 4 / A: read privacy directly from _route_task_spec which is
                    # initialised to None before the planner try-block and assigned there.
                    # No second planner call; None when planner raised.
                    _advisory_privacy = getattr(_route_task_spec, "privacy", None)
                    if _advisory_privacy in ("restricted", "trusted_upstream"):
                        _advisory_influence_flags.append("advisory:skipped:privacy_restricted")
                    else:
                        try:
                            from contextlib import suppress as _suppress
                            from datetime import datetime as _dt
                            from datetime import timezone as _tz

                            _timeout_ms = int(
                                os.environ.get("VERDICT_DECISION_SIGNALS_TIMEOUT_MS", "1500")
                            )
                            _question = DecisionQuestionV1(
                                purpose="route", task_summary=task_str[:500], complexity_hints={}
                            )
                            _result_holder: list[Any] = []
                            _bound_provider = _provider

                            def _fetch() -> None:
                                with _suppress(Exception):
                                    _result_holder.append(
                                        _bound_provider.signals(_question, now=_dt.now(_tz.utc))
                                    )

                            _t = _threading.Thread(target=_fetch, daemon=True)
                            _t.start()
                            _t.join(timeout=_timeout_ms / 1000.0)
                            if _result_holder:
                                _advisory_signals = _result_holder[0]
                            else:
                                _advisory_influence_flags.append("advisory:skipped:timeout")
                        except Exception:
                            _advisory_influence_flags.append("advisory:skipped:error")
            except Exception:
                _advisory_influence_flags.append("advisory:skipped:internal_error")

        best_model, _ = (
            select_best_eligible_model(eligibility, final_tier, self.providers)
            if eligibility is not None
            else select_best_model(candidates, final_tier, self.providers)
        )

        # Apply advisory reorder AFTER the baseline best_model is chosen.
        # Override best_model with the first advisory-ordered candidate from the
        # valid set (the set that actually passed select_best_model's tier/state
        # filter).  Membership is never changed; advisory only reorders.
        _ranking_receipt: dict[str, Any] | None = None
        if _advisory_signals is not None and best_model is not None and final_tier != 0:
            try:
                from verdict.decision_signals.advisory import advise_order

                # Build the valid set in the same way select_best_model does.
                _raw_candidates = eligibility.eligible if eligibility is not None else candidates
                _valid = [
                    m
                    for m in _raw_candidates
                    if getattr(m, "capability_tier", 0) <= final_tier
                    and getattr(m, "is_available", True)
                    and getattr(m, "availability_state", "eligible") in {"eligible", "ready"}
                ]
                if not _valid:
                    _valid = _raw_candidates  # fallback: no filter match
                _ordered_valid, _influence = advise_order(
                    _valid, _advisory_signals, protected=False, privacy=_advisory_privacy
                )
                _prof = _influence.profile
                _b1 = _influence.baseline_first or ""
                if _prof not in ("inconclusive",) and not _prof.startswith("skipped"):
                    # Real reorder happened: pick first in advisory order
                    best_model = _ordered_valid[0] if _ordered_valid else best_model
                _advisory_influence_flags.append(f"advisory:{_prof}")
                if _b1:
                    _advisory_influence_flags.append(f"advisory_baseline:{_b1}")
                # BOD-203 AC2: build ranking receipt from InfluenceRecord
                _ranking_receipt = _influence.to_receipt_dict()
            except Exception:
                _advisory_influence_flags.append("advisory:skipped:apply_error")

        eligibility_record: dict[str, Any] = {}
        if eligibility is not None:
            eligibility_record = eligibility.to_dict()
            excluded = [r for r in eligibility.records if not r.admitted]
            if excluded and final_tier == 0:
                # Protected work: some candidates were excluded by live truth.
                eligibility_record["protected_fail_closed"] = True

        if final_tier == 0 or not best_model:
            flags = list(legacy_safety)
            if eligibility_record.get("protected_fail_closed"):
                flags.append("eligibility_exclusions_applied")
            flags.extend(_advisory_influence_flags)
            dec = RoutingDecision(
                model=self.primary_model,
                provider="primary",
                tier=0,
                reason="critical — never offload"
                if final_tier == 0
                else "fallback — no offload match",
                escalated=escalated,
                escalation_reason=esc_reason or None,
                policy_version=self._policy_version,
                degraded_mode=False,
                managed_backend_status=self.managed_backend_status,
                protected=(final_tier == 0),
                decision="fallback" if best_model is None else "selected",
                transport_outcome="not_sent",
                quality_outcome="unknown",
                candidate_states=eligibility_record.get("records", []),
                safety_flags=flags,
            )
        else:
            flags = list(legacy_safety)
            if eligibility_record.get("protected_fail_closed"):
                flags.append("eligibility_exclusions_applied")
            flags.extend(_advisory_influence_flags)
            dec = RoutingDecision(
                model=best_model.id,
                provider=best_model.provider,
                tier=best_model.capability_tier,
                reason=f"tier {final_tier} routed",
                escalated=escalated,
                escalation_reason=esc_reason or None,
                policy_version=self._policy_version,
                degraded_mode=False,
                managed_backend_status=self.managed_backend_status,
                protected=(final_tier == 0),
                decision="selected",
                transport_outcome="not_sent",
                quality_outcome="unknown",
                candidate_states=eligibility_record.get("records", []),
                safety_flags=flags,
            )

        elapsed = (time.time() - start_t) * 1000
        # BOD-203 AC2: attach ranking receipt to the decision.
        # When advisory was skipped entirely (no advise_order call), build a
        # skip receipt so callers always find a receipt when advisory was attempted.
        if _ranking_receipt is None and _advisory_influence_flags:
            # Derive skip reason from the first advisory flag
            _skip_reason = "unknown"
            for _af in _advisory_influence_flags:
                if _af.startswith("advisory:skipped:"):
                    _skip_reason = _af.removeprefix("advisory:skipped:")
                    break
            _ranking_receipt = {
                "applied": False,
                "profile": f"skipped:{_skip_reason}",
                "reason": _skip_reason,
                "baseline_first": None,
                "advised_first": None,
                "signals_digest": None,
                "baseline_order": [],
                "advised_order": [],
                "signal_confidence": 0.0,
                "signal_version": "",
                "advice_changed": False,
            }

        dec = RoutingDecision(
            **{
                **dec.__dict__,
                "latency_ms": elapsed,
                "logged": bool(self.log_path),
                "request_id": request_id or dec.request_id,
                "adaptive_influence": _ranking_receipt,
            }
        )

        if self.log_path:
            log_decision(self.log_path, task_str, req_tier, dec, self.log_full_task)

        return dec

    def _load_metadata(self) -> tuple[MetadataSnapshot | None, IdentityMap | None]:
        snapshot = self.metadata_snapshot
        if snapshot is None:
            path = self.metadata_store_path or default_store_path()
            try:
                snapshot = load_store(path)
            except (OSError, ValueError, ModelMetadataError):
                snapshot = None
        mapping = self.identity_map
        if mapping is None:
            try:
                mapping = load_identity_map()
            except (OSError, ModelMetadataError):
                mapping = None
        return snapshot, mapping

    def _estimate_candidate_context_plans(
        self,
        task: str,
        *,
        profile: TaskProfile,
        candidates: Sequence[str],
        metadata: MetadataSnapshot | None,
        identity_map: IdentityMap | None,
        context: dict[str, Any] | None,
    ) -> tuple[tuple[ContextPlan, ...], frozenset[str]]:
        """Estimate candidate-capped plans before selection, without hydration."""
        contract = context if isinstance(context, dict) else {}
        criteria_count = sum(
            len(tuple(contract.get(name, ())))
            for name in ("acceptance_criteria", "proof_criteria")
            if isinstance(contract.get(name, ()), (list, tuple))
        )
        plans: list[ContextPlan] = []
        cannot_fit: set[str] = set()
        for candidate_id in candidates:
            context_window = DEFAULT_CHEAP_PATH_TOKEN_BUDGET
            if metadata is not None:
                lookup = lookup_omniroute_id(
                    metadata, candidate_id, identity_map=identity_map, now=self._now
                )
                field = None if lookup.record is None else lookup.record.caps.context
                if field is not None and isinstance(field.value, (int, float)):
                    context_window = int(field.value)
            plan = ContextPlan.estimate_for_candidate(
                task=task,
                candidate_id=candidate_id,
                context_window=context_window,
                task_family=profile.task_family,
                required_capabilities=profile.required_capabilities,
                criteria_count=criteria_count,
                created_at=None if metadata is None else metadata.refreshed_at,
            )
            plans.append(plan)
            if not plan.estimated_fit:
                cannot_fit.add(candidate_id)
        return tuple(plans), frozenset(cannot_fit)

    def _route_passports(self) -> dict[str, ModelPassport]:
        """Injected passports, else one read of the prove-at-rest store.

        Chooser-side only: the gate must keep ``None`` so its health-cache
        reuse branch and store write-back stay live.  The fresh-passport fast
        path returns no confirm probes, so the stored passport's measured
        latency is the only ranking evidence left for the chooser.
        """
        if self.passports is not None:
            return dict(self.passports)
        from verdict.prove_at_rest_legacy import load_healthy_passports

        return load_healthy_passports(self.passport_store_path)

    def _route_capacity(
        self, snapshot: OmniRouteAdmitSnapshot, route_ids: Sequence[str]
    ) -> dict[str, CapacityClass]:
        from verdict.free_tier_admit import _provider_connections_by_name
        from verdict.openrouter_free_set import load_openrouter_free_set
        from verdict.orchestration.health_cache import HealthCache, default_cache_path
        from verdict.orchestration.provider_catalog import resolve_provider
        from verdict.paths import verdict_home

        now = self._now
        free_set = load_openrouter_free_set(
            now=now, cache_path=verdict_home() / "openrouter-free-set.json", refresh=False
        )
        cache = HealthCache(default_cache_path())
        connections = _provider_connections_by_name(snapshot.connections)
        catalog = {item.identity_id: item for item in snapshot.catalog}
        gateway_free = {row.route_id: row for row in snapshot.free_tier}
        capacity: dict[str, CapacityClass] = {}
        for route_id in route_ids:
            if billing_capacity_override(cache, route_id, now):
                capacity[route_id] = CapacityClass.METERED
                continue
            identity = catalog.get(route_id)
            provider = route_id.split("/", 1)[0].lower()
            connection = connections.get(provider) or connections.get(resolve_provider(provider))
            if connection is None and identity is not None:
                connection = connections.get(identity.provider)
            conn = (
                None
                if connection is None
                else {
                    "provider": connection.provider,
                    "authType": connection.auth_type,
                    "plan_label": connection.plan_label,
                    "import_free_only": connection.import_free_only,
                }
            )
            row: dict[str, Any] = (
                {}
                if identity is None or not identity.price_known
                else {
                    "pricing": {"input": identity.input_cost, "output": identity.output_cost},
                    "price_source": identity.price_source,
                }
            )
            if free_row := gateway_free.get(route_id):
                row.update(
                    gateway_free_tier=True,
                    free_type=free_row.free_type,
                    hard_stop_guaranteed=free_row.hard_stop_guaranteed,
                )
            cls, fact = capacity_of(conn, row, route_id=route_id, openrouter_free_set=free_set)
            if cls is CapacityClass.SUBSCRIPTION and subscription_window_spent_metered(
                cache, route_id, now, fact
            ):
                cls = CapacityClass.METERED
            capacity[route_id] = cls
        return capacity

    def _apply_candidate_pool(
        self,
        receipt: FreeTierAdmitReceipt,
        *,
        profile: TaskProfile,
        metadata: MetadataSnapshot,
        identity_map: IdentityMap | None,
        candidate_universe: Sequence[str] | None = None,
        policy_allowed: Sequence[str] | None = None,
        capacity: Mapping[str, CapacityClass] | None = None,
    ) -> tuple[FreeTierAdmitReceipt, CandidatePoolReceipt]:
        """Bound hard-admitted identities before any active confirmation.

        Ordinary tasks carry capacity tiers. Frontier-worthy callers retain
        their existing proof-bar ranking until outcome evidence supports more.
        """

        passports = self.passports or {}
        advertised = tuple(candidate_universe or receipt.admitted)
        evidence: dict[str, RouteEvidence] = {}
        for model_id in advertised:
            passport = passports.get(model_id)
            if passport is None:
                continue
            evidence[model_id] = RouteEvidence(latency_ms=passport.latency_p95)
        as_of = self._now
        # BOD-438: verified checker history feeds task-specific demotion inside
        # build_candidate_pool (order-only, never membership). Loading never
        # blocks admission: a failure here means no verified history, not a
        # degraded admit — but the failure/omissions are disclosed in the
        # receipt (history_disclosure), never silently swallowed. The receipt
        # reaches API callers, so it carries counts and fixed reason codes
        # only — never a raw root path or an exception message (those stay in
        # the local log).
        outcomes: tuple[OutcomeObservation, ...] = ()
        history_disclosure: dict[str, Any] = {
            "status": "ok",
            "reason": None,
            "error_class": None,
            "observations_count": 0,
            "omitted": 0,
            "reasons": {},
        }
        try:
            history = load_verified_outcome_observations(
                self.outcome_shadow_roots, task_family=profile.task_family, as_of=as_of
            )
            outcomes = history.observations
            history_disclosure["observations_count"] = len(history.observations)
            history_disclosure["omitted"] = len(history.omissions)
            history_disclosure["reasons"] = _omission_reason_counts(history.omissions)
        except Exception as exc:
            _LOG.warning("BOD-438 verified-history load failed: %s", exc)
            history_disclosure["status"] = "unavailable"
            history_disclosure["reason"] = "history_unavailable"
            history_disclosure["error_class"] = type(exc).__name__
        pool = build_candidate_pool(
            advertised,
            task_profile=profile,
            metadata=metadata,
            identity_map=identity_map,
            health={model_id: RouteHealth(state=HEALTH_OK) for model_id in advertised},
            evidence=evidence,
            policy_allowed=policy_allowed,
            capacity=capacity,
            outcomes=outcomes,
            as_of=as_of,
            top_k=self.candidate_top_k,
        )
        hard_admitted = set(receipt.admitted)
        shortlisted = tuple(
            item.route_id for item in pool.shortlist if item.route_id in hard_admitted
        )
        shortlisted_set = set(shortlisted)
        hard_drop_ids = {item.route_id for item in pool.hard_drops}
        existing_drops = {(item.model_id, item.reason) for item in receipt.exclusions}
        additions = [
            NamedDrop(item.route_id, item.reason, item.detail)
            for item in pool.hard_drops
            if (item.route_id, item.reason) not in existing_drops
        ]
        additions.extend(
            NamedDrop(
                model_id,
                REASON_CANDIDATE_POOL_NOT_SHORTLISTED,
                f"outside bounded Top-{self.candidate_top_k} candidate pool",
            )
            for model_id in receipt.admitted
            if model_id not in shortlisted_set and model_id not in hard_drop_ids
        )
        chosen = shortlisted[0] if shortlisted else None
        pool_dict = pool.to_dict()
        pool_dict["history_disclosure"] = dict(history_disclosure)
        # Shadow-only: never pass outcomes into build_candidate_pool; attach diagnostic.
        with contextlib.suppress(Exception):
            # Fail-safe: shadow must not change live admit/choice.
            pool_dict = attach_outcome_shadow(
                pool_dict,
                roots=self.outcome_shadow_roots,
                task_family=profile.task_family,
                fingerprint_digest=profile.digest,
                as_of=self._now,
                sink=self.outcome_shadow_sink,
            )
        return (
            replace(
                receipt,
                admitted=shortlisted,
                exclusions=receipt.exclusions + tuple(additions),
                chosen=chosen,
                empty_intersection=chosen is None,
                free_admitted=tuple(
                    item for item in receipt.free_admitted if item in shortlisted_set
                ),
                paid_admitted=tuple(
                    item for item in receipt.paid_admitted if item in shortlisted_set
                ),
                candidate_pool=pool_dict,
            ),
            pool,
        )

    def _prepare_execution_path_request(
        self, task: str, criticality: str, context: dict[str, Any], request: Any
    ) -> Any:
        """Qualify live offers, then hand the bounded set to the execution-path optimizer.

        Existing requests that already carry a pool receipt are immutable
        evidence and are not rebuilt. When no live snapshot is configured,
        compatibility callers retain their original request; production still
        fails closed later if the execution-path optimizer cannot produce a valid
        decision.
        """
        return self._prepare_traced_execution_path_request(task, criticality, context, request)[0]

    def _prepare_traced_execution_path_request(
        self, task: str, criticality: str, context: dict[str, Any], request: Any
    ) -> tuple[Any, dict[str, Any] | None]:
        """``_prepare_execution_path_request`` plus the stage outputs it used.

        The second item is ``None`` when no stage ran (the request is returned
        unchanged); otherwise it holds ``admitted_candidate_ids`` and
        ``shortlist_candidate_ids`` for the routing trace.
        """
        with self._request_clock():
            return self._prepare_execution_path_request_at(task, criticality, context, request)

    def _prepare_execution_path_request_at(
        self, task: str, criticality: str, context: dict[str, Any], request: Any
    ) -> tuple[Any, dict[str, Any] | None]:
        """Body of ``_prepare_execution_path_request``; reads time only through ``_now``."""
        from verdict.execution_path import ExecutionPathError, ExecutionPathRequest

        if not isinstance(request, ExecutionPathRequest) or request.pool_receipt is not None:
            return request, None
        snapshot, endpoint, live, _fetch_error = self._load_admit_snapshot()
        if snapshot is None:
            return request, None
        metadata, identity_map = self._load_metadata()
        if metadata is None:
            raise ExecutionPathError(
                "candidate pool requires Core metadata for a live execution-path request"
            )
        classification = classify_worthiness(task, criticality=criticality, context=context)
        requirements, profile = prepared_task_profile(
            task, {**context, "execution_path_request": request}, planner=self.planner
        )
        receipt = expand_admit_for_worthiness(
            admit_free_tier_active(snapshot),
            snapshot,
            task_class=classification.task_class,
            class_reasons=classification.class_reasons,
            frontier_allowlist=self.frontier_allowlist,
            spend_policy=profile.spend_policy,
            task_profile_digest=profile.digest,
        )
        policy_admitted = receipt.admitted
        receipt = gate_capability(
            receipt, requirements, snapshot=metadata, identity_map=identity_map, now=self._now
        )
        raw_offered = tuple(dict.fromkeys(offer.route.route_id for offer in request.offers))
        from verdict.free_tier_admit import normalize_omniroute_origin
        from verdict.orchestration.eligibility_report import build_selector

        gateway_url = (
            normalize_omniroute_origin(endpoint[0])
            if endpoint and endpoint[0]
            else "http://127.0.0.1:20128"
        )
        from verdict.orchestration.contracts import TaskRequirements as OrchTaskRequirements

        orch_reqs = OrchTaskRequirements(
            required_capabilities=frozenset(requirements.names)
            if requirements.names
            else frozenset({"tools"}),
            min_context_tokens=requirements.min_context or 32_000,
            task_category="coding"
            if getattr(profile, "spend_policy", "") == "coding"
            else "general",
        )
        offered_universe = raw_offered
        if self.admit_snapshot is None and endpoint and endpoint[0]:
            selector = build_selector(
                gateway_url,
                scope="",
                prefer="",
                required_capabilities=orch_reqs.required_capabilities,
                min_context_tokens=orch_reqs.min_context_tokens,
                now=self._now,
                task_category=orch_reqs.task_category,
                visibility_executor="direct-gateway",
            )
            _, candidates = selector._assess_all(orch_reqs, self._now)
            offered_universe = tuple(
                c.route_id for c in candidates if c.route_id in set(raw_offered)
            )
        offered_ids = set(offered_universe)
        offered_admitted = tuple(item for item in offered_universe if item in receipt.admitted)
        offered_set = set(offered_admitted)
        receipt = replace(
            receipt,
            admitted=offered_admitted,
            chosen=offered_admitted[0] if offered_admitted else None,
            empty_intersection=not offered_admitted,
            free_admitted=tuple(item for item in receipt.free_admitted if item in offered_set),
            paid_admitted=tuple(item for item in receipt.paid_admitted if item in offered_set),
        )
        try:
            receipt, pool = self._apply_candidate_pool(
                receipt,
                profile=profile,
                metadata=metadata,
                identity_map=identity_map,
                candidate_universe=offered_universe,
                capacity=(
                    self._route_capacity(snapshot, offered_universe)
                    if classification.task_class != "worthy"
                    else None
                ),
                policy_allowed=policy_admitted,
            )
        except CandidatePoolError as exc:
            raise ExecutionPathError(f"candidate pool rejected live offers: {exc}") from exc
        if self.admit_snapshot is None and endpoint and endpoint[0]:
            order = {route_id: index for index, route_id in enumerate(offered_universe)}
            shortlist = tuple(sorted(pool.shortlist, key=lambda item: order[item.route_id]))
            pool = replace(
                pool,
                shortlist=shortlist,
                shortlist_digest=hashlib.sha256(
                    json.dumps(
                        [item.to_dict() for item in shortlist],
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest(),
            )
            receipt = replace(
                receipt,
                admitted=tuple(
                    item.route_id for item in shortlist if item.route_id in receipt.admitted
                ),
                candidate_pool=pool.to_dict(),
            )
        confirm_transport = self._resolve_confirm_transport(endpoint)
        confirm_live = bool(
            live and confirm_transport is not None and self.confirm_transport is None
        )
        from verdict.orchestration.health_cache import default_cache_path

        confirmed = gate_admit_prove_confirm(
            receipt,
            health_cache_path=default_cache_path() if confirm_live else None,
            passports=self.passports,
            passive_health=snapshot.passive_health,
            passport_store_path=self.passport_store_path,
            confirm_transport=confirm_transport,
            now=self._now,
            live=confirm_live,
            consented=confirm_live or self.confirm_transport is not None,
            max_confirm_candidates=self.candidate_top_k,
        )
        confirmed_ids = set(confirmed.admitted)
        confirmed = replace(confirmed, candidate_pool=pool.to_dict())
        pool = replace(
            pool,
            confirmation={
                "receipt_id": confirmed.receipt_id
                or "confirm:"
                + hashlib.sha256(
                    json.dumps(confirmed.to_dict(), sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
                "admitted": list(confirmed.admitted),
                "exclusions": [item.to_dict() for item in confirmed.exclusions],
                "passport": [
                    item.to_dict() if hasattr(item, "to_dict") else item
                    for item in confirmed.passport
                ],
                "confirm": [
                    item.to_dict() if hasattr(item, "to_dict") else item
                    for item in confirmed.confirm
                ],
            },
        )
        plans, cannot_fit = self._estimate_candidate_context_plans(
            task,
            profile=profile,
            candidates=tuple(confirmed.admitted),
            metadata=metadata,
            identity_map=identity_map,
            context=context,
        )
        plans_by_id = {plan.candidate_id: plan for plan in plans}
        confirmed_ids.difference_update(cannot_fit)
        filtered_offers_list = []
        offer_order = {route_id: index for index, route_id in enumerate(offered_universe)}
        for offer in sorted(
            request.offers, key=lambda item: offer_order.get(item.route.route_id, len(offer_order))
        ):
            if offer.route.route_id not in confirmed_ids:
                continue
            plan = plans_by_id[offer.route.route_id]
            assistance = _bind_context_plan(offer.assistance_plan, plan)
            filtered_offers_list.append(
                replace(
                    offer,
                    assistance_plan=assistance,
                    expected_cost=_cost_with_context_plan(
                        offer.expected_cost, new_assistance=assistance.assistance_cost, plan=plan
                    ),
                )
            )
        filtered_offers = tuple(filtered_offers_list)
        excluded = set(request.hard_excluded_ids)
        excluded.update(offered_ids - confirmed_ids)
        assumptions = (
            *request.assumptions,
            f"task_profile={profile.digest}",
            f"candidate_pool={pool.shortlist_digest}",
            *(f"context_plan={plan.candidate_id}:{plan.digest}" for plan in plans),
            "live_confirm_scope=candidate_pool_shortlist",
        )
        # Routing trace stages, read from the objects this request used: the
        # confirmed set when live confirmation ran, else the offered admission.
        _admitted_in_trace = set(confirmed.admitted if confirm_live else offered_admitted)
        _exclusion_code: dict[str, str] = {
            drop.model_id: drop.reason for drop in confirmed.exclusions
        }
        stages = {
            "admitted_candidate_ids": list(
                confirmed.admitted if confirm_live else offered_admitted
            ),
            "shortlist_candidate_ids": [item.route_id for item in pool.shortlist],
            # Every route that was offered but not admitted, with the reason code from
            # the admission/confirmation ladder.  Routes that were filtered before
            # gate_admit_prove_confirm ran get the fallback code "not_admitted".
            "admit_drops": [
                {"candidate_id": route_id, "code": _exclusion_code.get(route_id, "not_admitted")}
                for route_id in raw_offered
                if route_id not in _admitted_in_trace
            ],
        }
        return (
            replace(
                request,
                offers=filtered_offers,
                pool_receipt=pool,
                hard_excluded_ids=frozenset(excluded),
                assumptions=assumptions,
            ),
            stages,
        )

    def prepare_controller_execution_request(
        self, task: str, criticality: str, context: dict[str, Any], request: Any
    ) -> Any:
        """Strict controller-mode preparation around live eligibility + ContextPlan.

        Unlike the compatibility ``_prepare_execution_path_request`` path, this
        method fails closed when the admit snapshot or Core metadata is missing.
        It never accepts a trusted prebuilt pool escape and never invents offers.
        """
        from verdict.execution_path import ExecutionPathError, ExecutionPathRequest

        if not isinstance(request, ExecutionPathRequest):
            raise ExecutionPathError(
                "controller preparation requires an ExecutionPathRequest with seed offers"
            )
        if request.pool_receipt is not None:
            raise ExecutionPathError(
                "controller preparation rejects trusted prebuilt pool_receipt escape"
            )
        if not request.offers:
            raise ExecutionPathError(
                "controller preparation requires non-empty seed offers from live identities"
            )
        snapshot, _endpoint, _live, fetch_error = self._load_admit_snapshot()
        if snapshot is None:
            detail = "missing live admit snapshot"
            if fetch_error:
                detail = f"{detail}: {fetch_error}"
            raise ExecutionPathError(detail)
        metadata, _identity_map = self._load_metadata()
        if metadata is None:
            raise ExecutionPathError(
                "controller preparation requires Core metadata for live eligibility"
            )
        prepared = self._prepare_execution_path_request(task, criticality, context, request)
        if prepared is request and request.pool_receipt is None:
            # Compatibility escape must never succeed in controller mode.
            raise ExecutionPathError(
                "controller preparation failed to apply live eligibility/context plans"
            )
        return prepared

    @staticmethod
    def _explicitly_protected(criticality: Any, context: dict[str, Any]) -> bool:
        """``protected: true`` or criticality critical, as a request field or the argument."""

        def critical(value: Any) -> bool:
            return isinstance(value, str) and value.strip().lower() == "critical"

        return (
            context.get("protected") is True
            or critical(criticality)
            or critical(context.get("criticality"))
        )

    def _assigned_denial(
        self, reason: str, *, flags: Sequence[str], protected: bool = False
    ) -> RoutingDecision:
        """A denied lane decision that carries no route, no proof and no alternatives."""
        return RoutingDecision(
            model=NO_ELIGIBLE_TARGET,
            provider="none",
            tier=ASSIGNED_TIER,
            reason=reason,
            escalated=False,
            escalation_reason=None,
            policy_version=self._policy_version,
            degraded_mode=False,
            managed_backend_status=self.managed_backend_status,
            protected=protected,
            task_class=LANE_TASK_CLASS,
            decision="denied",
            transport_outcome="not_sent",
            quality_outcome="unknown",
            candidate_states=[],
            safety_flags=list(flags),
        )

    def _route_assigned(
        self,
        task: str,
        criticality: Any,
        context: dict[str, Any],
        assignment: VerifiedWorkerAssignment,
        *,
        request_id: str | None,
        started: float,
        safety: Sequence[str],
    ) -> RoutingDecision:
        """Route a verified worker assignment: the pinned route or a denial, never another route.

        Explicit protection is honoured first and never lowered (a pin cannot carry it).  The
        one ladder runs with the assignment as a parameter; a result that cannot be produced
        (no live admission, an unusable profile) is a denial, and the legacy path, with its
        keyword scanner, is not reached.
        """
        if self._explicitly_protected(criticality, context):
            decision = self._assigned_denial(
                LANE_PROTECTED_REASON, flags=[LANE_FLAG, LANE_PROTECTED_FLAG], protected=True
            )
        elif self.allow_offline:
            # The legacy path never admits for an offline service (no discovery, no probes), and
            # the lane sits above that check, so it denies here instead of loading a snapshot.
            decision = self._assigned_denial(
                "fail_closed — an offline service has no live admission for the assigned route",
                flags=[LANE_FLAG, "worker_assignment_admission_unavailable"],
            )
        else:
            try:
                offload = self._offload_free_tier(
                    task, ASSIGNED_TIER, False, "", context=context, assignment=assignment
                )
            except TaskProfileError as exc:
                offload = self._assigned_denial(
                    f"fail_closed — the assigned request cannot be profiled: {exc}",
                    flags=[LANE_FLAG, "worker_assignment_profile_error"],
                )
            decision = offload or self._assigned_denial(
                "fail_closed — live admission is unavailable for the assigned route",
                flags=[LANE_FLAG, "worker_assignment_admission_unavailable"],
            )
        flags = list(decision.safety_flags or [])
        flags.extend(flag for flag in safety if flag not in flags)
        decision = replace(
            decision,
            safety_flags=flags,
            latency_ms=(time.time() - started) * 1000,
            logged=bool(self.log_path),
            request_id=request_id or decision.request_id,
        )
        if self.log_path:
            log_decision(self.log_path, task, ASSIGNED_TIER, decision, self.log_full_task)
        return decision

    @staticmethod
    def _narrow_to_assignment(
        receipt: FreeTierAdmitReceipt,
        assignment: VerifiedWorkerAssignment,
        requirement_names: Sequence[str],
    ) -> FreeTierAdmitReceipt:
        """Keep only the pinned route, or empty the set naming the check that dropped it.

        Runs right after the active and cooling steps, so it can only remove: a route those
        steps dropped is never brought back, and every other route is dropped silently (the
        receipt names the assignment instead).  An opaque route is refused before the inventory
        is consulted, and a route the catalog does not list gets its own named reason.
        """
        pinned = assignment.route_id
        waivers = tuple(
            {
                "requirement": name,
                "reason": LANE_WAIVER_REASON,
                "run_id": assignment.run_id,
                "node_id": assignment.node_id,
            }
            for name in _LANE_WAIVABLE_REQUIREMENTS
            if name in requirement_names
        )
        receipt = replace(
            receipt,
            requirement_waivers=waivers,
            worker_assignment=_assignment_record(assignment),
            selected_because=None,
        )
        if pinned in receipt.admitted:
            return replace(
                receipt,
                admitted=(pinned,),
                chosen=pinned,
                empty_intersection=False,
                free_admitted=tuple(item for item in receipt.free_admitted if item == pinned),
                paid_admitted=tuple(item for item in receipt.paid_admitted if item == pinned),
            )
        existing = next((drop for drop in receipt.exclusions if drop.model_id == pinned), None)
        added: tuple[NamedDrop, ...] = ()
        if existing is None:
            if is_opaque_route_id(pinned):
                drop = NamedDrop(
                    pinned, REASON_OPAQUE_ROUTE_DISALLOWED, "opaque route is not auditable"
                )
            else:
                drop = NamedDrop(
                    pinned,
                    REASON_ROUTE_NOT_IN_INVENTORY,
                    "the assigned route is not in the OmniRoute catalog",
                )
            added = (drop,)
        return replace(
            receipt,
            admitted=(),
            chosen=None,
            empty_intersection=True,
            free_admitted=(),
            paid_admitted=(),
            exclusions=receipt.exclusions + added,
        )

    def _offload_free_tier(
        self,
        task: str,
        final_tier: int,
        escalated: bool,
        esc_reason: str,
        context: dict[str, Any] | None = None,
        *,
        attempts: tuple[dict[str, Any], ...] = (),
        assignment: VerifiedWorkerAssignment | None = None,
    ) -> RoutingDecision | None:
        """Admit active-provider identities for offloadable work.

        Returns ``None`` when OmniRoute admit surfaces are not configured *or*
        cannot be loaded, so the historical catalog/fallback path still runs for
        offline unit tests and dead endpoints. Fail-closed empty-intersection
        applies only after a real (live or fixture) snapshot was consulted.
        """
        explicit_spend = isinstance(context, dict) and "spend_policy" in context
        authority_required = self.require_execution_path_authority is True or (
            isinstance(context, dict) and context.get("require_execution_path_authority") is True
        )
        explicit_omniroute = (
            self.admit_snapshot is not None
            or bool(os.getenv("OMNIROUTE_BASE_URL"))
            or "omniroute" in self.providers
        )
        if not explicit_omniroute and not explicit_spend and not authority_required:
            # The implicit localhost endpoint is not authority for legacy calls.
            return None
        snapshot, endpoint, live, _fetch_error = self._load_admit_snapshot()
        if snapshot is None:
            if explicit_spend:
                profile_task(task, context=context)
            if explicit_spend or authority_required:
                message = (
                    "cannot enforce explicit spend_policy without an admit snapshot"
                    if explicit_spend
                    else "cannot enforce authoritative eligibility without a valid OmniRoute snapshot"
                )
                raise TaskProfileError(message + (f" ({_fetch_error})" if _fetch_error else ""))
            if (
                _fetch_error is not None
                and isinstance(_fetch_error, str)
                and _fetch_error.startswith("unauthorized:")
            ):
                from verdict.credentials_store import resolve_gateway_key

                key_source = None
                resolved = resolve_gateway_key()
                if resolved is not None:
                    _, resolved_kind = resolved
                    key_source = (
                        "env OMNIROUTE_API_KEY"
                        if resolved_kind == "env:OMNIROUTE_API_KEY"
                        else f"resolved via {resolved_kind}"
                    )
                else:
                    omni_config = self.providers.get("omniroute")
                    env_name = str(getattr(omni_config, "api_key_env", None) or "")
                    if env_name:
                        if os.getenv(env_name):
                            key_source = f"env {env_name}"
                        else:
                            key_source = f"no key configured (set {env_name})"
                    else:
                        key_source = "no key configured (set OMNIROUTE_API_KEY)"
                return RoutingDecision(
                    model=NO_ELIGIBLE_TARGET,
                    provider="none",
                    tier=final_tier,
                    reason=f"fail_closed — OmniRoute rejected the API key from {key_source} ({_fetch_error}); no fallback",
                    escalated=escalated,
                    escalation_reason=esc_reason or None,
                    policy_version=self._policy_version,
                    degraded_mode=False,
                    managed_backend_status=self.managed_backend_status,
                    protected=False,
                    task_class="ordinary",
                    decision="denied",
                    transport_outcome="not_sent",
                    quality_outcome="unknown",
                    candidate_states=[],
                    safety_flags=["fail_closed_omniroute_unauthorized"],
                )
            if isinstance(context, dict) and context.get("_dispatch_gateway_origin"):
                # Dispatching callers on the relay path always need a proof-bound
                # admission result.  An unavailable snapshot cannot produce one,
                # so fail closed rather than leaking into the historical catalog
                # where admission_proofs would be empty and dispatch would be
                # denied with a misleading "missing route-bound admission proof".
                return RoutingDecision(
                    model=NO_ELIGIBLE_TARGET,
                    provider="none",
                    tier=final_tier,
                    reason=(
                        "fail_closed — OmniRoute admission snapshot unavailable"
                        + (f": {_fetch_error}" if _fetch_error else "")
                        + "; relay dispatch requires proof"
                    ),
                    escalated=escalated,
                    escalation_reason=esc_reason or None,
                    policy_version=self._policy_version,
                    degraded_mode=False,
                    managed_backend_status=self.managed_backend_status,
                    protected=False,
                    task_class="ordinary",
                    decision="denied",
                    transport_outcome="not_sent",
                    quality_outcome="unknown",
                    candidate_states=[],
                    safety_flags=["fail_closed_snapshot_unavailable"],
                )
            # Compatibility-only offline callers may use the historical path.
            return None
        task_class: str
        class_reasons: tuple[str, ...]
        ranker_class: str
        if assignment is None:
            classification = classify_worthiness(
                task,
                criticality=(
                    str(context.get("criticality"))
                    if isinstance(context, dict) and isinstance(context.get("criticality"), str)
                    else "medium"
                ),
                context=context,
            )
            task_class = classification.task_class
            class_reasons = classification.class_reasons
            ranker_class = classification.protected_ranker_class
            planner_caps: tuple[str, ...] = ()
            try:
                planned = self.planner.plan(task, context=context).task_spec
                planner_caps = tuple(planned.required_capabilities)
            except Exception:
                planner_caps = ()
            requirements = derive_requirements(task, context, planner_capabilities=planner_caps)
            # BOD-S1: one deterministic profile before admission; the digest and
            # explicit spend policy ride the receipt so economic decisions are
            # replayable and never inferred from model names.
            profile = profile_task(task, context=context, requirements=requirements)
        else:
            # The assigned lane classifies nothing from the text: no worthiness class, no planner
            # capabilities.  The profile comes from the one shared helper, in assigned mode, so
            # the relay recomputes exactly this digest.
            task_class = LANE_TASK_CLASS
            class_reasons = (LANE_CLASS_REASON,)
            ranker_class = ""  # the lane ranks nothing: one route
            requirements, profile = prepared_task_profile(
                task, context if isinstance(context, dict) else {}, assigned=True
            )
        receipt = admit_free_tier_active(snapshot)
        from verdict.orchestration.health_cache import HealthCache, default_cache_path

        cache = HealthCache(default_cache_path())
        current = self._now
        cooled = {
            route for route in receipt.admitted if cache.lookup(route, current).state == "negative"
        }
        cooled.update(str(attempt["selected_model"]) for attempt in attempts)
        remaining = tuple(route for route in receipt.admitted if route not in cooled)
        receipt = replace(
            receipt,
            admitted=remaining,
            chosen=remaining[0] if remaining else None,
            empty_intersection=not remaining,
            execution_attempts=attempts,
            exclusions=receipt.exclusions
            + tuple(
                NamedDrop(route, "route_cooling", "prior execution failure")
                for route in sorted(cooled)
            ),
        )
        if assignment is not None:
            receipt = self._narrow_to_assignment(receipt, assignment, requirements.names)
            if receipt.empty_intersection:
                receipt = replace(
                    receipt,
                    task_class=task_class,
                    class_reasons=class_reasons,
                    task_profile_digest=profile.digest,
                )
                return self._decision_from_admit(
                    task,
                    final_tier,
                    escalated,
                    esc_reason,
                    receipt,
                    receipt.as_eligibility_result(snapshot),
                    endpoint=endpoint,
                    live=live,
                    task_class=task_class,
                    context=context,
                    assignment=assignment,
                )
        receipt = expand_admit_for_worthiness(
            receipt,
            snapshot,
            task_class=task_class,
            class_reasons=class_reasons,
            frontier_allowlist=self.frontier_allowlist,
            spend_policy=profile.spend_policy,
            task_profile_digest=profile.digest,
        )
        remaining = tuple(route for route in receipt.admitted if route not in cooled)
        receipt = replace(
            receipt,
            admitted=remaining,
            chosen=remaining[0] if remaining else None,
            empty_intersection=not remaining,
        )
        metadata_snapshot, identity_map = self._load_metadata()
        explicit_metadata = (
            self.metadata_snapshot is not None or self.metadata_store_path is not None
        )
        # Compatibility callers without execution-path authority retain the legacy
        # admit path. Production/authority mode must use the default Core store
        # as the live shortlist source when it is available.
        # The lane always reads the real metadata: tools is required for a worker, the pool's
        # unmapped check needs it, and the context-plan estimate falls back to a 16K window
        # without it.  (The default ladder withholds it on the relay path.)
        use_candidate_pool = (
            explicit_metadata
            or self.require_execution_path_authority is True
            or assignment is not None
        )
        metadata_for_gate = metadata_snapshot if use_candidate_pool else None
        policy_admitted = receipt.admitted
        # The gate's copy of the requirements and profile: the assignment's waivers removed.  The
        # digest is never touched (a frozen copy keeps it), so the proof scope still binds it.
        gate_requirements, gate_profile = requirements, profile
        waived = {item["requirement"] for item in receipt.requirement_waivers}
        if waived:
            gate_requirements = TaskRequirements(
                names=tuple(name for name in requirements.names if name not in waived),
                min_context=requirements.min_context,
                reasons=tuple(
                    r for r in requirements.reasons if r.removeprefix("request.") not in waived
                ),
            )
            gate_profile = replace(
                profile,
                required_capabilities=tuple(
                    name for name in profile.required_capabilities if name not in waived
                ),
                requirements_reasons=tuple(
                    r
                    for r in profile.requirements_reasons
                    if r.removeprefix("request.") not in waived
                ),
            )
        if assignment is not None and metadata_snapshot is None:
            # Fail closed: a worker's route is admitted only on real metadata.
            receipt = replace(
                receipt,
                admitted=(),
                chosen=None,
                empty_intersection=True,
                free_admitted=(),
                paid_admitted=(),
                requirements=tuple(gate_requirements.names),
                exclusions=receipt.exclusions
                + tuple(
                    NamedDrop(item, REASON_REQUIRED_UNKNOWN, "Core metadata store unavailable")
                    for item in receipt.admitted
                ),
            )
        else:
            receipt = gate_capability(
                receipt,
                gate_requirements,
                snapshot=metadata_for_gate,
                identity_map=identity_map if use_candidate_pool else None,
                now=self._now,
            )
            if metadata_for_gate is not None:
                receipt, _pool = self._apply_candidate_pool(
                    receipt,
                    profile=gate_profile,
                    metadata=metadata_for_gate,
                    identity_map=identity_map,
                    candidate_universe=policy_admitted,
                    capacity=(
                        self._route_capacity(snapshot, policy_admitted)
                        if task_class != "worthy"
                        else None
                    ),
                    policy_allowed=policy_admitted,
                )
        confirm_transport = self._resolve_confirm_transport(endpoint)
        # Live OmniRoute confirm requires consent; fixture/injected transports do not.
        confirm_live = bool(
            live and confirm_transport is not None and self.confirm_transport is None
        )
        from verdict.orchestration.health_cache import default_cache_path

        origin = context.get("_dispatch_gateway_origin") if context else None
        if (
            live
            and assignment is None
            and context
            and isinstance(origin, str)
            and origin
            and context.get("_relay_protocol") in ("openai.chat.completions", "openai.responses")
            and not context.get("execution_path_request")
            and receipt.admitted
            and receipt.task_profile_digest
        ):
            from verdict.orchestration.health_cache import HealthCache
            from verdict.relay import dispatch_scope, revocation_is_active

            # Only subtract from the bounded shortlist. Confirmation cannot lift a fence.
            cache = HealthCache(default_cache_path())
            providers = {item.identity_id: item.provider for item in snapshot.catalog}
            revoked = []
            for route in receipt.admitted:
                scope = dispatch_scope(
                    gateway_origin=origin,
                    provider=providers.get(route, route.split("/", 1)[0]),
                    model=route,
                    route_id=route,
                    profile_digest=receipt.task_profile_digest,
                )
                if revocation_is_active(cache, scope, route, self._now):
                    revoked.append(NamedDrop(route, "dispatch_revoked"))
            if revoked:
                blocked = {drop.model_id for drop in revoked}
                remaining = tuple(route for route in receipt.admitted if route not in blocked)
                receipt = replace(
                    receipt,
                    admitted=remaining,
                    free_admitted=tuple(r for r in receipt.free_admitted if r not in blocked),
                    paid_admitted=tuple(r for r in receipt.paid_admitted if r not in blocked),
                    chosen=remaining[0] if remaining else None,
                    empty_intersection=not remaining,
                    exclusions=receipt.exclusions + tuple(revoked),
                )

        receipt = gate_admit_prove_confirm(
            receipt,
            health_cache_path=default_cache_path() if confirm_live else None,
            passports=self.passports,
            passive_health=snapshot.passive_health,
            passport_store_path=self.passport_store_path,
            confirm_transport=confirm_transport,
            now=self._now,
            live=confirm_live,
            consented=confirm_live or self.confirm_transport is not None,
            max_confirm_candidates=self.candidate_top_k,
        )
        plans, cannot_fit = self._estimate_candidate_context_plans(
            task,
            profile=profile,
            candidates=receipt.admitted,
            metadata=metadata_snapshot,
            identity_map=identity_map,
            context=context,
        )
        if cannot_fit:
            plan_admitted = tuple(item for item in receipt.admitted if item not in cannot_fit)
            receipt = replace(
                receipt,
                admitted=plan_admitted,
                chosen=plan_admitted[0] if plan_admitted else None,
                empty_intersection=not plan_admitted,
                exclusions=receipt.exclusions
                + tuple(
                    NamedDrop(
                        item,
                        "context_plan_budget_insufficient",
                        "estimated mandatory input plus reserves exceeds candidate window",
                    )
                    for item in sorted(cannot_fit)
                ),
                context_plans=plans,
            )
        else:
            receipt = replace(receipt, context_plans=plans)
        eligibility = receipt.as_eligibility_result(snapshot)
        if self.eligibility_gate is not None:
            gated = self.eligibility_gate.evaluate(
                eligibility.admitted, protected=False, dev_mode=(self.profile == "development")
            )
            kept = {model.id for model in gated.admitted}
            extra = tuple(
                NamedDrop(
                    record.model_id, getattr(record.verdict, "value", record.verdict), record.reason
                )
                for record in gated.exclusions
            )
            remaining = tuple(item for item in receipt.admitted if item in kept)
            chosen = (
                receipt.chosen if receipt.chosen in kept else (remaining[0] if remaining else None)
            )
            receipt = replace(
                receipt,
                admitted=remaining,
                exclusions=receipt.exclusions + extra,
                chosen=chosen,
                empty_intersection=chosen is None,
            )
            eligibility = gated
        if receipt.admitted and assignment is None:
            receipt = apply_best_of_admitted(receipt, now=self._now, task_class=ranker_class)
        # Advisory reordering is NOT applied on the live-admit path because
        # the admitted set here contains string IDs, not ModelInfo objects, and the
        # ranker would have no pricing/tier data to sort on.  Record this explicitly
        # so monitoring can see advisory was skipped, not missing.
        _admit_path_advisory_flags: list[str] = []
        try:
            from verdict.decision_signals.advisory import _mode_from_env as _adv_mode_fn

            if _adv_mode_fn() == "ADVISORY" and self.decision_signal_provider is not None:
                _admit_path_advisory_flags.append("advisory:skipped:admit_path_not_supported")
        except Exception:
            pass
        _admit_dec = self._decision_from_admit(
            task,
            final_tier,
            escalated,
            esc_reason,
            receipt,
            eligibility,
            endpoint=endpoint,
            live=live,
            task_class=task_class,
            context=context,
            assignment=assignment,
        )
        result_receipt = _admit_dec.admit_receipt or {}
        all_attempts = tuple(result_receipt.get("execution_attempts", ()))
        error = _admit_dec.execute_preview or ""
        retryable = _admit_dec.transport_outcome == "error" and (
            error.startswith("invalid provider response:")
            or error == "http 429"
            or error in {"JSONDecodeError", "route cooling before dispatch", "quota_exhausted"}
        )
        if retryable:
            from verdict.orchestration.health_cache import ProbeResult

            failed_route = _admit_dec.model

            def record_failure(store: HealthCache) -> None:
                store.record(
                    failed_route,
                    ProbeResult(
                        category="rate_limited" if error == "http 429" else "upstream",
                        chat_ok=False,
                        tool_ok=False,
                        http_status=429 if error == "http 429" else None,
                        failure_scope="route",
                        capacity_evidence=error,
                    ),
                    current,
                )

            cache.merge_and_save(record_failure)
            if len(all_attempts) < 2:
                return self._offload_free_tier(
                    task,
                    final_tier,
                    escalated,
                    esc_reason,
                    context,
                    attempts=all_attempts,
                    assignment=assignment,
                )
            _admit_dec = replace(
                _admit_dec,
                model=NO_ELIGIBLE_TARGET,
                provider="none",
                decision="denied",
                reason=f"fail_closed — 2 execution attempts exhausted: {error}",
                admission_proofs={},
                safety_flags=[*(_admit_dec.safety_flags or []), "fail_closed_attempts_exhausted"],
            )
        if _admit_path_advisory_flags:
            from dataclasses import replace as _dr

            _admit_dec = _dr(
                _admit_dec,
                safety_flags=list(_admit_dec.safety_flags or []) + _admit_path_advisory_flags,
            )
        return _admit_dec

    def _load_admit_snapshot(
        self,
    ) -> tuple[OmniRouteAdmitSnapshot | None, tuple[str, str | None] | None, bool, str | None]:
        if self.admit_snapshot is not None:
            return (self.admit_snapshot, omniroute_endpoint_from_env(self.providers), False, None)
        endpoint = omniroute_endpoint_from_env(self.providers)
        if endpoint is None or not str(endpoint[0] or "").strip():
            return None, None, False, "omniroute_not_configured"
        now = time.monotonic()
        ttl = max(1, int(self.discovery_ttl))
        if (
            self._admit_snapshot_lkg is not None
            and self._admit_snapshot_endpoint == endpoint
            and now - self._admit_snapshot_loaded_at < ttl
        ):
            return self._admit_snapshot_lkg, endpoint, True, self._admit_snapshot_refresh_error
        try:
            snapshot = load_omniroute_admit_snapshot(endpoint[0], endpoint[1])
            if not snapshot.catalog or not snapshot.connections:
                raise LiveAdmitError("invalid_empty", "OmniRoute refresh returned incomplete state")
        except LiveAdmitError as exc:
            self._admit_snapshot_refresh_error = f"{exc.code}:{exc}"
            if self._admit_snapshot_lkg is not None and self._admit_snapshot_endpoint == endpoint:
                return self._admit_snapshot_lkg, endpoint, True, self._admit_snapshot_refresh_error
            return None, endpoint, True, self._admit_snapshot_refresh_error
        self._admit_snapshot_lkg = snapshot
        self._admit_snapshot_endpoint = endpoint
        self._admit_snapshot_loaded_at = now
        self._admit_snapshot_refresh_error = None
        return snapshot, endpoint, True, None

    def _persist_routing_receipt_from_admit(
        self,
        receipt: FreeTierAdmitReceipt,
        *,
        task_class: str,
        decision: str,
        transport_outcome: str,
        verification: dict[str, Any] | None = None,
        preview: str | None = None,
        context_pack: Any | None = None,
    ) -> str | None:
        """Default-on routing receipt persistence (never blocks routing)."""
        if not self.persist_routing_receipts:
            return None
        try:
            from verdict.routing_receipt import (
                attempt_scope,
                build_routing_receipt,
                default_receipt_store,
                finalize_routing_receipt,
                persist_routing_receipt,
            )

            store = self.receipt_store or default_receipt_store(
                Path(self.workspace_root) if self.workspace_root is not None else None
            )
            attempt_id = receipt.receipt_id or (
                "admit-"
                + hashlib.sha256((receipt.chosen or task_class or "task").encode()).hexdigest()[:16]
            )
            story_id = Path(self.workspace_root).name if self.workspace_root is not None else None
            selected = None
            if receipt.chosen:
                provider = receipt.chosen.split("/", 1)[0] if "/" in receipt.chosen else "omniroute"
                selected = {
                    "gateway": "omniroute",
                    "provider": provider,
                    "model": receipt.chosen,
                    "resource_pool": "default",
                    "route_id": receipt.chosen,
                }
            routing = build_routing_receipt(
                admit=receipt,
                context_pack=context_pack,
                selected_identity=selected,
                observed_identity=(
                    selected if transport_outcome not in {None, "", "not_sent"} else None
                ),
                execution_status=transport_outcome,
                verification=verification,
                story_id=story_id,
                work_unit_id=task_class,
                attempt_id=attempt_id,
                state="in_progress",
                extensions={
                    "routing_decision": decision,
                    "preview_len": len(preview or ""),
                    **(
                        {
                            "worker_assignment": dict(receipt.worker_assignment),
                            "requirement_waivers": [dict(w) for w in receipt.requirement_waivers],
                        }
                        if receipt.worker_assignment is not None
                        else {}
                    ),
                },
            )
            scope = attempt_scope(
                story_id=routing.story_id,
                work_unit_id=routing.work_unit_id,
                attempt_id=routing.attempt_id,
            )
            persist_routing_receipt(store, routing, scope=scope)
            if decision in {"selected", "denied"}:
                failed = decision == "denied" or (verification or {}).get("status") == "failed"
                finalize_routing_receipt(
                    store,
                    routing,
                    scope=scope,
                    outcome="failed" if failed else "success",
                    verification=verification,
                    observed_identity=selected,
                    execution_status=transport_outcome or "completed",
                )
            return routing.receipt_id
        except Exception:
            return None

    def _decision_from_admit(
        self,
        task: str,
        final_tier: int,
        escalated: bool,
        esc_reason: str,
        receipt: FreeTierAdmitReceipt,
        eligibility: Any,
        *,
        endpoint: tuple[str, str | None] | None,
        live: bool,
        task_class: str = "ordinary",
        context: dict[str, Any] | None = None,
        assignment: VerifiedWorkerAssignment | None = None,
    ) -> RoutingDecision:
        eligibility_record = eligibility.to_dict() if eligibility is not None else {}
        if receipt.empty_intersection or not receipt.chosen:
            if assignment is not None:
                # Before persisting: the attempt id is the receipt id when one is set, and a
                # denial with none shares one fallback id with every other lane denial.
                receipt = self._with_assigned_denial_id(
                    receipt, assignment, self._assigned_denial_code(receipt, assignment)
                )
            self._persist_routing_receipt_from_admit(
                receipt, task_class=task_class, decision="denied", transport_outcome="not_sent"
            )
            return RoutingDecision(
                model=NO_ELIGIBLE_TARGET,
                provider="none",
                tier=final_tier,
                reason=(
                    FAIL_CLOSED_REASON
                    if assignment is None
                    else self._assigned_denial_reason(receipt, assignment)
                ),
                escalated=escalated,
                escalation_reason=esc_reason or None,
                policy_version=self._policy_version,
                degraded_mode=False,
                managed_backend_status=self.managed_backend_status,
                protected=False,
                task_class=task_class,
                decision="denied",
                transport_outcome="not_sent",
                quality_outcome="unknown",
                candidate_states=eligibility_record.get("records", []),
                safety_flags=(
                    ["fail_closed_empty_free_active_intersection"]
                    if assignment is None
                    else [LANE_FLAG, "worker_assignment_route_denied"]
                ),
                admit_receipt=receipt.to_dict(),
            )
        if assignment is not None:
            return self._assigned_decision(
                receipt,
                eligibility,
                assignment,
                final_tier=final_tier,
                task_class=task_class,
                context=context if isinstance(context, dict) else {},
            )
        chosen = receipt.chosen
        contract = context if isinstance(context, dict) else {}
        provider = next(
            (model.provider for model in eligibility.admitted if model.id == chosen),
            chosen.split("/", 1)[0] if "/" in chosen else "omniroute",
        )
        acceptance_criteria = tuple(
            str(item) for item in contract.get("acceptance_criteria", ()) if str(item).strip()
        )
        proof_criteria = tuple(
            str(item) for item in contract.get("proof_criteria", ()) if str(item).strip()
        )
        errors = tuple(str(item) for item in contract.get("errors", ()) if str(item).strip())
        # Verification commands: pass only commands the task actually declares.
        # Each command is an argv list (Sequence[str]).  The contract may carry
        # them as ``verification_commands: [[cmd, arg, ...], ...]``.
        _raw_vc = contract.get("verification_commands", ())
        verification_commands: tuple[tuple[str, ...], ...] = tuple(
            tuple(str(tok) for tok in cmd)
            for cmd in (_raw_vc if isinstance(_raw_vc, (list, tuple)) else ())
            if isinstance(cmd, (list, tuple)) and cmd
        )
        # Cheap path: gather real provenance units, compile under budget, then
        # execute. Digest + named omissions land on the admit receipt.
        chosen_plan = next(
            (plan for plan in receipt.context_plans if plan.candidate_id == chosen), None
        )
        context_pack = build_cheap_path_context_pack(
            task,
            candidate_id=chosen,
            context_plan=chosen_plan,
            workspace_root=self.workspace_root,
            workspace_roots=self.context_roots,
            mcp_root=self.mcp_root,
            acceptance_criteria=acceptance_criteria,
            proof_criteria=proof_criteria,
            verification_commands=verification_commands,
            errors=errors,
            use_context_fabric=True,
        )
        receipt = replace(
            receipt,
            pack_digest=context_pack.pack_digest,
            omissions=context_pack.omissions,
            included=context_pack.included,
            pack_state=context_pack.pack_state,
            task_complete=context_pack.task_complete,
            required_sources=context_pack.required_sources,
            prompt_digest=context_pack.prompt_digest,
            capability_coverage=context_pack.capability_coverage,
        )
        if not context_pack.task_complete:
            # Pack completeness: the compiled pack no longer carries the task instructions.
            # Executing it would send the model context without the request, so
            # the decision is denied with a named reason instead of "hydrated".
            self._persist_routing_receipt_from_admit(
                receipt,
                task_class=task_class,
                decision="denied",
                transport_outcome="not_sent",
                context_pack=context_pack,
            )
            return RoutingDecision(
                model=NO_ELIGIBLE_TARGET,
                provider="none",
                tier=final_tier,
                reason=TASK_INSTRUCTIONS_OMITTED_REASON,
                escalated=escalated,
                escalation_reason=esc_reason or None,
                policy_version=self._policy_version,
                degraded_mode=False,
                managed_backend_status=self.managed_backend_status,
                protected=False,
                task_class=task_class,
                decision="denied",
                transport_outcome="not_sent",
                quality_outcome="unknown",
                candidate_states=eligibility_record.get("records", []),
                safety_flags=["cheap_path_context_pack", "task_instructions_omitted"],
                admit_receipt=receipt.to_dict(),
            )
        packed_task = context_pack.compiled_prompt
        should_execute = self.execute_offload
        if should_execute is None:
            should_execute = live and self.offload_executor is None
        transport_outcome = "not_sent"
        preview: str | None = None
        attempt: dict[str, Any] = {
            "attempt": len(receipt.execution_attempts) + 1,
            "selected_model": chosen,
            "executed_model": None,
            "transport_outcome": "not_sent",
        }
        if should_execute or self.offload_executor is not None:
            from verdict.orchestration.health_cache import HealthCache, default_cache_path

            dispatch_cache = HealthCache(default_cache_path())
            if dispatch_cache.lookup(chosen, self._now).state == "negative":
                transport_outcome, preview = "error", "route cooling before dispatch"
            elif self.offload_executor is not None:
                transport_outcome, preview = self.offload_executor(chosen, packed_task)
            elif endpoint is not None:
                transport_outcome, preview = execute_offload_chat(
                    endpoint[0], chosen, packed_task, api_key=endpoint[1]
                )
            attempt["transport_outcome"] = transport_outcome
            if transport_outcome == "error":
                attempt["error"] = preview
            attempt["executed_model"] = chosen if transport_outcome == "sent" else None
        verification: dict[str, Any] = {
            "status": "failed" if transport_outcome == "error" else "unknown",
            "reason": preview
            if transport_outcome == "error"
            else "no verification strategy executed",
        }
        expected = contract.get("expected_output_contains")
        proof_criteria = tuple(
            str(item).strip()
            for item in contract.get("proof_criteria", ())
            if isinstance(item, str) and item.strip()
        )
        required_checks: list[str] = []
        if isinstance(expected, str) and expected.strip():
            required_checks.append(expected.strip())
        required_checks.extend(proof_criteria)
        if transport_outcome == "sent" and required_checks:
            output = preview if isinstance(preview, str) else ""
            failed_checks = [check for check in required_checks if check not in output]
            verification = {
                "status": "passed" if not failed_checks else "failed",
                "reason": "bounded_output_contains",
                "criteria": required_checks,
                "failed_criteria": failed_checks,
            }
        receipt_seed = "|".join(
            [chosen, context_pack.pack_digest, transport_outcome, context_pack.prompt_digest]
        )
        receipt = replace(
            receipt,
            execution_attempts=(*receipt.execution_attempts, attempt),
            verification=verification,
            receipt_id="vrct_" + hashlib.sha256(receipt_seed.encode()).hexdigest()[:24],
        )
        chooser_owned = bool(receipt.selected_because) and receipt.chosen is not None
        safety_flags = ["free_tier_active_admit", "prove_confirm_admit", "cheap_path_context_pack"]
        if chooser_owned:
            safety_flags.append("chooser_ranked_admitted")
        if receipt.task_class:
            safety_flags.append(f"worthiness_{receipt.task_class}")
        if receipt.requirements:
            safety_flags.append("capability_hard_gate")
        self._persist_routing_receipt_from_admit(
            receipt,
            task_class=task_class,
            decision="selected",
            transport_outcome=transport_outcome,
            verification=verification,
            preview=preview,
            context_pack=context_pack,
        )
        return RoutingDecision(
            model=chosen,
            provider=provider,
            tier=final_tier,
            reason=f"active ∩ fresh-passport ∩ confirmed admitted {chosen}",
            admission_proofs=_chosen_route_proof(receipt, chosen, provider, contract),
            alternatives=list(receipt.admitted[:8]),
            escalated=escalated,
            escalation_reason=esc_reason or None,
            policy_version=self._policy_version,
            degraded_mode=False,
            managed_backend_status=self.managed_backend_status,
            protected=False,
            task_class=task_class,
            decision="selected",
            transport_outcome=transport_outcome,
            quality_outcome=(
                "verified"
                if verification["status"] == "passed"
                else "failed"
                if verification["status"] == "failed"
                else "unknown"
            ),
            candidate_states=eligibility_record.get("records", []),
            safety_flags=safety_flags,
            admit_receipt=receipt.to_dict(),
            execute_preview=preview,
            context_pack_prompt=packed_task,
        )

    @staticmethod
    def _pinned_drop(
        receipt: FreeTierAdmitReceipt, assignment: VerifiedWorkerAssignment
    ) -> NamedDrop | None:
        """The named drop of the pinned route: the first check that removed it."""
        pinned = assignment.route_id
        return next((item for item in receipt.exclusions if item.model_id == pinned), None)

    @classmethod
    def _assigned_denial_code(
        cls, receipt: FreeTierAdmitReceipt, assignment: VerifiedWorkerAssignment
    ) -> str:
        """The reason code of the check that dropped the pinned route (never free text)."""
        drop = cls._pinned_drop(receipt, assignment)
        return drop.reason if drop is not None else LANE_NO_NAMED_DROP_CODE

    @staticmethod
    def _with_assigned_denial_id(
        receipt: FreeTierAdmitReceipt, assignment: VerifiedWorkerAssignment, reason_code: str
    ) -> FreeTierAdmitReceipt:
        """The denied receipt with its own id, set before the routing receipt is persisted.

        The receipt also names the assignment.  The narrowing already did on every path a request
        can take; the defence-in-depth refusal is the one that can hold a receipt it did not see.
        """
        return replace(
            receipt,
            receipt_id=assigned_denial_receipt_id(
                receipt.task_profile_digest or "", assignment, reason_code
            ),
            worker_assignment=_assignment_record(assignment),
        )

    @classmethod
    def _assigned_denial_reason(
        cls, receipt: FreeTierAdmitReceipt, assignment: VerifiedWorkerAssignment
    ) -> str:
        """Name the check that dropped the pinned route, from its own named drop."""
        pinned = assignment.route_id
        drop = cls._pinned_drop(receipt, assignment)
        if drop is None:
            return f"assigned route {pinned!r} was not admitted for this request"
        detail = f" ({drop.detail})" if drop.detail else ""
        return f"assigned route {pinned!r} denied: {drop.reason}{detail}"

    def _assigned_decision(
        self,
        receipt: FreeTierAdmitReceipt,
        eligibility: Any,
        assignment: VerifiedWorkerAssignment,
        *,
        final_tier: int,
        task_class: str,
        context: dict[str, Any],
    ) -> RoutingDecision:
        """The selected decision for a verified assignment: no pack, no execution, one route.

        The request is forwarded verbatim by the relay, so no cheap-path pack is built (it would
        cap the request and prepend a message) and the decision never carries the pack flag.
        The receipt id is set before the routing receipt is persisted, because that receipt's
        attempt id is the receipt id: without it every node on a route would share one id.
        """
        chosen = receipt.chosen
        pinned = assignment.route_id
        if chosen != pinned or receipt.admitted != (pinned,):
            # Defence in depth: the lane never serves a route other than the signed one.
            denied = self._with_assigned_denial_id(
                replace(
                    receipt,
                    admitted=(),
                    chosen=None,
                    empty_intersection=True,
                    free_admitted=(),
                    paid_admitted=(),
                ),
                assignment,
                LANE_NOT_ONLY_ROUTE_CODE,
            )
            self._persist_routing_receipt_from_admit(
                denied, task_class=task_class, decision="denied", transport_outcome="not_sent"
            )
            return self._assigned_denial(
                f"assigned route {pinned!r} was not the only admitted route",
                flags=[LANE_FLAG, "worker_assignment_route_denied"],
            )
        eligibility_record = eligibility.to_dict() if eligibility is not None else {}
        provider = next(
            (model.provider for model in eligibility.admitted if model.id == chosen),
            chosen.split("/", 1)[0] if "/" in chosen else "omniroute",
        )
        verification = {"status": "unknown", "reason": "no verification strategy executed"}
        attempt = {
            "attempt": len(receipt.execution_attempts) + 1,
            "selected_model": chosen,
            "executed_model": None,
            "transport_outcome": "not_sent",
        }
        receipt = replace(
            receipt,
            execution_attempts=(*receipt.execution_attempts, attempt),
            verification=verification,
            receipt_id=assigned_receipt_id(chosen, receipt.task_profile_digest or "", assignment),
        )
        flags = ["free_tier_active_admit", "prove_confirm_admit"]
        if receipt.requirements:
            flags.append("capability_hard_gate")
        flags.append(LANE_FLAG)
        if receipt.requirement_waivers:
            flags.append(LANE_STREAMING_WAIVED_FLAG)
        self._persist_routing_receipt_from_admit(
            receipt,
            task_class=task_class,
            decision="selected",
            transport_outcome="not_sent",
            verification=verification,
        )
        return RoutingDecision(
            model=chosen,
            provider=provider,
            tier=final_tier,
            reason=f"assigned route {chosen} admitted: active ∩ fresh-passport ∩ confirmed",
            admission_proofs=_chosen_route_proof(receipt, chosen, provider, context),
            alternatives=[],
            escalated=False,
            escalation_reason=None,
            policy_version=self._policy_version,
            degraded_mode=False,
            managed_backend_status=self.managed_backend_status,
            protected=False,
            task_class=task_class,
            decision="selected",
            transport_outcome="not_sent",
            quality_outcome="unknown",
            candidate_states=eligibility_record.get("records", []),
            safety_flags=flags,
            admit_receipt=receipt.to_dict(),
        )

    def _resolve_confirm_transport(
        self, endpoint: tuple[str, str | None] | None
    ) -> ProbeTransport | None:
        """Prefer an injected confirm transport; else OmniRoute OpenAI probe."""
        if self.confirm_transport is not None:
            return self.confirm_transport
        if endpoint is None or not str(endpoint[0] or "").strip():
            return None
        origin = normalize_omniroute_origin(endpoint[0])
        return openai_probe_transport(f"{origin}/v1", api_key=endpoint[1])

    def execute_argv(self, argv: list[str]) -> dict[str, Any]:
        """Execute an argument vector via subprocess and return structured output.

        Args:
            argv: List of command and arguments to execute.

        Returns:
            Dictionary with keys: stdout, stderr, returncode.
        """
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=5.0,  # reasonable default timeout
            )
            return {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
        except subprocess.TimeoutExpired as e:
            return {
                "stdout": e.stdout or "",
                "stderr": e.stderr or "",
                "returncode": -1,
                "error": "timeout",
            }
        except Exception as e:
            return {"stdout": "", "stderr": str(e), "returncode": -2, "error": str(e)}
