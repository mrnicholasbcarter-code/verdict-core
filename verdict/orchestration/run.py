"""Compose the live golden path: goal -> plan -> DAG run -> review -> receipt.

This is the only module that touches live OmniRoute discovery. Everything it
wires together is independently tested against fakes.

Controller survival (minimal demo-safe slice):
- the frontier *planning* call goes through the same select -> classify ->
  cooldown -> reassign loop as workers, so controller-model quota exhaustion
  moves planning to another eligible frontier model instead of hanging;
- the run writes ``progress.json`` after every event so an external supervisor
  (``verdict.orchestration.supervisor``) can detect a stalled controller process;
- state is durable (``graph.json`` + ``events.jsonl``) so a restarted controller
  resumes: nodes already VALIDATED with a commit are not re-executed.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.message
import functools
import hashlib
import http.client
import json
import os
import signal
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

# SHADOW decision signals (import only for type checking)
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from verdict.availability import opaque_connection_token
from verdict.context_pack import ContextPlan, estimate_tokens
from verdict.http_safety import open_no_redirect
from verdict.orchestration.contracts import (
    PLANNER_MIN_CONTEXT_TOKENS,
    PLANNER_REQUIRED_CAPABILITIES,
    FailureClassification,
    FailureClassifier,
    ModelSelector,
    NodeState,
    OrchestrationError,
    Reviewer,
    RunOutcome,
    TaskRequirements,
    WorkerExecutor,
    WorkerTerminal,
    WorkGraph,
    WorkNode,
)
from verdict.orchestration.credential_pools import POOL_COOLDOWN_CATEGORIES, backend_model, pool_of
from verdict.orchestration.explain import missing_proof_hint
from verdict.orchestration.forwarding import build_shared_core_unit, build_upstream_units
from verdict.orchestration.global_pack import (
    GlobalPackError,
    load_or_build_global_pack,
    observe_repo_revision,
    pad_to_budget,
    record_slice_sidecar,
    refresh_stale_items,
    save_global_pack,
    slice_for_node,
)
from verdict.orchestration.harness import DEFAULT_REGISTRY
from verdict.orchestration.planner import FrontierPlanner, PlanValidationError, hydrate_node_prompt
from verdict.orchestration.worker_context import (
    ResearchPack,
    WorkerPrompt,
    merge_coordinator_context,
    observe_research_sources,
    project_research_pack,
    reuse_research_pack,
)
from verdict.planner_band import PlannerBandConfigError, PlannerBandError

if TYPE_CHECKING:
    from verdict.decision_signals.contracts import DecisionSignalProvider
    from verdict.metadata.store import MetadataSnapshot
    from verdict.orchestration.contracts import RouteVerdict
    from verdict.planner_band import BandComputation
from verdict.orchestration.receipt import (
    GRAPH_FILE,
    EventLog,
    capture_producer,
    completion_verdict,
    producer_from_started,
    write_run_receipt,
)
from verdict.orchestration.runtime import (
    DagRuntime,
    DispatchAuthority,
    RuntimePolicy,
    WorkerHandoffs,
)
from verdict.orchestration.worker_isolation import context_artifact_path
from verdict.variants import builder_identity


def _clean_repo_revision(repo: Path) -> str | None:
    """Return HEAD only for a clean worktree eligible for global-pack reuse."""
    try:
        status = subprocess.run(
            [
                "git",
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--",
                ".",
                ":(exclude).verdict/runs",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if status.stdout.strip():
            return None
        return observe_repo_revision(repo)
    except (OSError, subprocess.SubprocessError, GlobalPackError):
        return None


# OpenSpec spec_changed marker
SPEC_CHANGED = "spec_changed"

DEFAULT_GATEWAY = "http://127.0.0.1:20128"
PROGRESS_FILE = "progress.json"
_CONNECTION_FIELDS = ("provider", "authType", "isActive", "testStatus", "backoffLevel")
_PLAN_FIELDS = ("plan", "subscriptionTier", "tier", "organizationType", "organizationRateLimitTier")

# ---------------------------------------------------------------------------
# BOD-203 AC3: OpenJev context_need → advisory context budget
# ---------------------------------------------------------------------------

# STEP thresholds matching the 3-level context_need scale in openjev.py:
#   score 0 → 0.0 ("self-contained"), score 1 → 0.5 ("needs some context"),
#   score 2 → 1.0 ("heavy context required").
# Boundaries at midpoints between adjacent normalised levels.
_CONTEXT_NEED_TIERS: tuple[tuple[float, float], ...] = (
    (0.25, 0.5),  # context_need < 0.25  → "self-contained"  → 50 % budget
    (0.75, 0.75),  # context_need < 0.75  → "needs some context" → 75 % budget
    (float("inf"), 1.0),  # context_need >= 0.75 → "heavy context required" → 100 % budget
)

# Minimum confidence for the signal set to be actionable (matches advisory.py).
_CONTEXT_BUDGET_MIN_CONFIDENCE = 0.6


def _context_need_advisory_budget(
    signals_data: dict[str, Any] | None, *, confidence: float, policy: RuntimePolicy
) -> tuple[int, str]:
    """Map a context_need signal to an advisory context budget.

    Returns ``(advisory_budget_bytes, tier_label)``.  Falls back to the
    baseline budget when the signal is missing, invalid, or low-confidence.
    """
    baseline = policy.context_budget_bytes
    if signals_data is None:
        return baseline, "baseline:no_signals"
    if confidence < _CONTEXT_BUDGET_MIN_CONFIDENCE:
        return baseline, "baseline:low_confidence"

    raw = signals_data.get("context_need")
    if raw is None or not isinstance(raw, (int, float)):
        return baseline, "baseline:missing_context_need"

    need = float(raw)
    if not (0.0 <= need <= 1.0):
        return baseline, "baseline:invalid_context_need"

    # STEP function over the tier table
    for threshold, fraction in _CONTEXT_NEED_TIERS:
        if need < threshold:
            budget = int(fraction * baseline)
            break
    else:
        budget = baseline  # defensive: should not reach here

    # Clamp to [min_context_budget_bytes, context_budget_bytes]
    budget = max(policy.min_context_budget_bytes, min(budget, baseline))
    tier = (
        "self_contained"
        if need < 0.25
        else "needs_some_context"
        if need < 0.75
        else "heavy_context_required"
    )
    return budget, tier


_RISK_ORDER: Mapping[str, int] = {"low": 0, "medium": 1, "high": 2}


def _task_profile(goal: str, repo: Path, graph: WorkGraph | None) -> dict[str, Any]:
    """Deterministic UNDERSTAND profile: goal text + graph only, never a model call.

    Called before planning, so ``risk`` is "unknown" until a ``WorkGraph`` exists
    (either passed in directly or produced by ``plan_with_failover``).
    """
    risk = "unknown"
    if graph is not None and graph.nodes:
        risk = max((n.risk for n in graph.nodes), key=lambda r: _RISK_ORDER.get(r, 0))
    return {
        "goal_chars": len(goal),
        "risk": risk,
        "proof_requirements": ["node verification", "integration barrier", "independent review"],
        "scope": f"repo: {repo.name}",
    }


def resolve_api_key() -> str | None:
    """Gateway key with the credentials_store precedence; never logged or persisted."""
    from verdict.credentials_store import resolve_api_key as resolve_gateway_api_key

    return resolve_gateway_api_key()


def _get_json(url: str, *, api_key: str | None, timeout: float) -> Any:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if urllib.parse.urlsplit(url).scheme not in {"http", "https"}:
        raise OrchestrationError(f"gateway URL must be http(s): {url!r}")
    request = urllib.request.Request(url, headers=headers)
    # Scheme validated above; the gateway URL is operator configuration.
    with open_no_redirect(request, timeout=timeout) as response:
        return json.loads(response.read(64 * 1024 * 1024))


#: One gateway read, retries included. Selection makes two, and acceptance stops
#: ``choose`` after 180 seconds and systemd stops the Prime sync after 90.
_GATEWAY_READ_BUDGET = 60.0


def _get_json_retry(
    url: str,
    *,
    api_key: str | None,
    timeout: float,
    budget: float = _GATEWAY_READ_BUDGET,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    deadline = clock() + budget
    last: BaseException | None = None
    kind = "connection dropped"
    attempts = 0
    for attempt in range(1, 4):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        attempts = attempt
        try:
            return _get_json(url, api_key=api_key, timeout=min(timeout, remaining))
        except urllib.error.HTTPError as exc:
            last, kind = exc, f"HTTP {exc.code}"
            if exc.code not in {502, 503, 504}:
                raise
        except urllib.error.URLError as exc:
            last = exc
            if isinstance(exc.reason, TimeoutError):
                kind = "timeout"
            elif isinstance(exc.reason, ConnectionRefusedError):
                kind = "connection refused"
            elif isinstance(
                exc.reason, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)
            ):
                kind = "connection dropped"
            else:
                raise
        except TimeoutError as exc:
            last, kind = exc, "timeout"
        except (http.client.IncompleteRead, http.client.BadStatusLine) as exc:
            last, kind = exc, "connection dropped"
        except (
            ConnectionRefusedError,
            ConnectionResetError,
            BrokenPipeError,
            ConnectionAbortedError,
        ) as exc:
            last = exc
            kind = (
                "connection refused"
                if isinstance(exc, ConnectionRefusedError)
                else "connection dropped"
            )
        if attempt == 3:
            break
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min((1, 3)[attempt - 1], remaining))
    if last is None:
        raise OrchestrationError("gateway GET deadline expired (0 attempts)")
    message = f"gateway GET failed ({kind}; {attempts} attempts)"
    if isinstance(last, urllib.error.HTTPError):
        raise urllib.error.HTTPError(
            "", last.code, message, email.message.Message(), None
        ) from None
    if isinstance(last, (urllib.error.URLError, http.client.HTTPException)):
        raise urllib.error.URLError(message) from None
    raise type(last)(message) from None


def fetch_inventory(
    gateway: str,
    *,
    api_key: str | None,
    timeout: float | None = None,
    budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """DISCOVERED: live OmniRoute /v1/models rows (discovery only, not availability)."""
    effective_timeout = 30 if timeout is None else timeout
    if budget is not None:
        effective_budget = budget
    elif timeout is not None:
        effective_budget = float(timeout)
    else:
        effective_budget = _GATEWAY_READ_BUDGET
    raw = _get_json_retry(
        gateway.rstrip("/") + "/v1/models",
        api_key=api_key,
        timeout=effective_timeout,
        budget=effective_budget,
        clock=clock,
        sleep=sleep,
    )
    data = raw.get("data") if isinstance(raw, Mapping) else None
    if not isinstance(data, list):
        raise OrchestrationError("OmniRoute /v1/models returned no data array")
    return [row for row in data if isinstance(row, dict)]


def sanitize_connections(raw: Any) -> list[dict[str, Any]]:
    """ENTITLED evidence: allowlisted, credential-free projection of /api/providers."""
    rows = raw.get("connections") if isinstance(raw, Mapping) else raw
    out: list[dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        item: dict[str, Any] = {k: row.get(k) for k in _CONNECTION_FIELDS}
        # Allowlisted evidence only. Never retain provider error free text.
        for field in (
            "pool_id",
            "workspace_id",
            "scope_type",
            "scope_id",
            "model",
            "rateLimitedUntil",
            "lastErrorAt",
            "quota_percent",
            "quotaRemainingPct",
            "quota_models",
            "quota_reset_at",
            "quota_window",
            "quotaWindow",
            "updatedAt",
            "lastTested",
            "observed_at",
        ):
            if field in row:
                item[field] = row[field]
        # Connection and account ids are scoping keys only: keep a stable
        # opaque token (equality is all scoping needs), never the raw id.
        for field in ("id", "account_id", "workspace_id"):
            if row.get(field):
                item[field] = opaque_connection_token(str(row[field]))
        if item.get("id") and not item.get("account_id"):
            item["account_id"] = item["id"]
        error = str(row.get("lastError") or "")[:4096]
        item["lastError"] = "rate_limited" if "429" in error or error == "rate_limited" else None
        psd = row.get("providerSpecificData")
        psd = psd if isinstance(psd, Mapping) else {}
        labels = [str(psd[k]) for k in _PLAN_FIELDS if isinstance(psd.get(k), str) and psd.get(k)]
        item["plan_label"] = " / ".join(dict.fromkeys(labels))
        limited = psd.get("codexScopeRateLimitedUntil")
        item["rate_limited_until"] = (
            {str(k): str(v) for k, v in limited.items()} if isinstance(limited, Mapping) else None
        )
        item["import_free_only"] = psd.get("importFreeModelsOnly") is True
        from verdict.orchestration.connections_snapshot import sanitize_evidence

        out.append(sanitize_evidence(item))
    return out


def fetch_connections(
    gateway: str,
    *,
    api_key: str | None,
    timeout: float | None = None,
    include_quota: bool = False,
    budget: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    if "VERDICT_CONNECTIONS_SNAPSHOT" in os.environ:
        from verdict.orchestration.connections_snapshot import read_connections_snapshot

        return read_connections_snapshot(Path(os.environ["VERDICT_CONNECTIONS_SNAPSHOT"]))
    from verdict.credentials_store import resolve_management_token
    from verdict.free_tier_admit import normalize_omniroute_origin

    origin = normalize_omniroute_origin(gateway)
    providers_key = (
        resolve_management_token() if origin == "http://127.0.0.1:20128" else None
    ) or api_key
    effective_timeout = 30 if timeout is None else timeout
    if budget is not None:
        effective_budget = budget
    elif timeout is not None:
        effective_budget = float(timeout)
    else:
        effective_budget = _GATEWAY_READ_BUDGET
    raw = _get_json_retry(
        origin + "/api/providers",
        api_key=providers_key,
        timeout=effective_timeout,
        budget=effective_budget,
        clock=clock,
        sleep=sleep,
    )
    rows = raw.get("connections") if isinstance(raw, Mapping) else raw
    if include_quota and isinstance(rows, list):
        attach_quota(rows, gateway, api_key=api_key, timeout=min(effective_timeout, 10))
    return sanitize_connections(raw)


def quota_from_usage(body: Any) -> dict[str, Any]:
    """Remaining-quota evidence from one OmniRoute ``/api/usage/{connection}`` body.

    Account windows (5h, weekly, ...) collapse to the scarcest remaining percent.
    Windows named after a model (Antigravity reports per-model quotas) are kept
    per model. Unlimited or unreadable windows are ignored, never guessed.
    """
    quotas = body.get("quotas") if isinstance(body, Mapping) else None
    if not isinstance(quotas, Mapping):
        return {}
    account: list[tuple[float, str | None]] = []
    models: dict[str, float] = {}
    for name, window in quotas.items():
        if not isinstance(window, Mapping) or window.get("unlimited"):
            continue
        total, remaining = window.get("total"), window.get("remaining")
        if isinstance(window.get("remainingPercentage"), (int, float)):
            pct = float(window["remainingPercentage"])
        elif isinstance(total, (int, float)) and total > 0 and isinstance(remaining, (int, float)):
            pct = 100.0 * remaining / total
        else:
            continue
        pct = round(min(100.0, max(0.0, pct)), 1)
        reset = window.get("resetAt") if isinstance(window.get("resetAt"), str) else None
        if "remaining" not in window:
            # Account windows (Claude, Codex) carry an absolute remaining count;
            # Antigravity's per-model windows report only a fraction.
            models[str(name)] = pct
        else:
            account.append((pct, reset))
    evidence: dict[str, Any] = {}
    if account:
        evidence["quota_percent"], evidence["quota_reset_at"] = min(account, key=lambda w: w[0])
    if models:
        evidence["quota_models"] = models
    return evidence


def attach_quota(rows: list[Any], gateway: str, *, api_key: str | None, timeout: float) -> None:
    """Add remaining-quota evidence to active OAuth (subscription) connections in place."""
    from concurrent.futures import ThreadPoolExecutor

    targets = [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("isActive")
        and str(row.get("authType", "")).lower() == "oauth"
        and isinstance(row.get("id"), str)
    ]

    def fetch(row: dict[str, Any]) -> None:
        url = f"{gateway.rstrip('/')}/api/usage/{urllib.parse.quote(row['id'], safe='')}"
        # Quota evidence is optional; selection keeps its other gates without it.
        with contextlib.suppress(OSError, ValueError, OrchestrationError):
            row.update(quota_from_usage(_get_json(url, api_key=api_key, timeout=timeout)))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(fetch, targets))


class _Progress:
    """EventLog wrapper that also publishes a controller liveness/progress file."""

    def __init__(self, log: EventLog, path: Path, run_id: str) -> None:
        self.log, self.path, self.run_id = log, path, run_id
        self.pid = os.getpid()
        self._trace_span: Any = None
        self.on_event: Callable[[], None] | None = None
        self._publish_lock = threading.Lock()

    def set_trace_span(self, span: Any) -> None:
        """Attach the root OTel span so ``emit`` can record child spans."""
        self._trace_span = span

    def emit(self, type: str, node_id: str = "", **data: Any) -> Any:
        # One lock spans the log append and the publish: ``progress.tmp`` is a single shared
        # file, and publishing under the same lock keeps ``progress.json`` from ever
        # regressing to an older ``seq`` when emits come from several threads (#1465).
        with self._publish_lock:
            event = self.log.emit(type, node_id=node_id, **data)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "run_id": self.run_id,
                        "pid": self.pid,
                        "seq": event.seq,
                        "last_event": type,
                        "last_progress_at": event.at,
                        "monotonic": time.monotonic(),
                    }
                )
            )
            tmp.replace(self.path)
        if self.on_event is not None:
            self.on_event()
        # BOD-90: optional OTel child span per event
        if self._trace_span is not None:
            from verdict.tracing import record_event

            record_event(self._trace_span, type, node_id, data)
            if type == "run_finished":
                self._trace_span.end()
        return event


@dataclass(frozen=True)
class GoldenRunResult:
    run_dir: Path
    outcome: str
    reason: str
    receipt_path: Path


class _CheckpointSupervisor:
    """Mutable supervisor snapshot restored through the lifecycle checkpoint port."""

    def __init__(self, restart_count: int, deadline: float) -> None:
        self.restart_count = restart_count
        self.deadline = deadline


def _prepare_planner_band(
    selector: ModelSelector, now: datetime
) -> tuple[BandComputation, MetadataSnapshot, frozenset[str]]:
    """Install ADR-051 ordering for the legacy spec-draft flow."""
    from verdict.metadata.store import load_store
    from verdict.planner_band import _strip_suffix, compute_planner_bands, load_planner_band_config

    config = load_planner_band_config()
    try:
        metadata = load_store()
    except (OSError, ValueError) as exc:
        raise PlannerBandError(
            f"no_frontier_or_fallback_planner: metadata store not found ({type(exc).__name__}: {exc})"
        ) from exc
    routes = selector.inventory_route_ids()
    band = compute_planner_bands(routes, metadata, None, config=config, now=now)
    keys = band.frontier_model_keys | band.fallback_model_keys
    if not keys:
        raise PlannerBandError(
            "no_frontier_or_fallback_planner: no rated model found in inventory for planner selection"
        )
    selector.set_planner_band(band)
    return band, metadata, frozenset(route for route in routes if _strip_suffix(route) not in keys)


def _select_planner_candidate(
    selector: ModelSelector,
    *,
    task_family: str | None,
    exclude_routes: frozenset[str],
    exclude_pools: frozenset[str],
    now: datetime,
) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...], TaskRequirements]:
    """Use identical planner capabilities, ordering and confirmation for plans and drafts."""
    requirements = TaskRequirements(
        required_capabilities=PLANNER_REQUIRED_CAPABILITIES,
        coding=True,
        reasoning=True,
        frontier_worthy=True,
        min_context_tokens=PLANNER_MIN_CONTEXT_TOKENS,
        exclude_routes=exclude_routes,
        exclude_pools=exclude_pools,
        task_family=task_family,
        role_ordering="strongest_first",
        arena_role="planner",
    )
    choice, considered = selector.select(requirements, now=now)
    return choice, considered, requirements


async def plan_with_failover(
    goal: str,
    *,
    repo: Path,
    selector: ModelSelector,
    executor: WorkerExecutor,
    classifier: FailureClassifier,
    events: Any,
    planner_executor: WorkerExecutor | None = None,
    run_dir: Path | None = None,
    max_attempts: int = 6,
    timeout_seconds: float = 600,
    constraints: str = "",
    spec: str = "",
    acceptance: str = "",
    max_parallel: int = 3,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    decision_signal_provider: DecisionSignalProvider | None = None,
    _precollected_signals: dict[str, Any] | None = None,
) -> WorkGraph:
    """Frontier decomposition with the same controller-model failover as workers.

    The planning model is the run's controller intelligence. When its capacity
    fails (quota, rate limit, auth, no final answer, ...) the failure is
    classified from the structured terminal, the route or whole provider is
    cooled down with any parsed reset time, and the NEXT eligible frontier model
    is selected dynamically. Nothing waits on the exhausted model.
    """
    from verdict.candidate_pool import fingerprint_task
    from verdict.orchestration.planner import PlanningExecutorError

    # TYPESAFE credentials migration: auto-wire factory default when no provider injected
    if decision_signal_provider is None:
        from verdict.decision_signals.factory import provider_from_env

        decision_signal_provider = provider_from_env()

    # SHADOW decision signals: SHADOW/ADVISORY decision signal collection (before planning loop)
    # If orchestrate() already collected signals, reuse them (one provider call per run).
    decision_signals_data: dict[str, Any] | None = _precollected_signals
    decision_signals_emitted = False  # emit at most once
    if decision_signals_data is None and decision_signal_provider is not None:
        # Import at call time (not at module load)
        from verdict.decision_signals.shadow import should_collect_signals

        if should_collect_signals():
            try:
                # Import contracts at call time
                from verdict.decision_signals.contracts import DecisionQuestionV1

                question = DecisionQuestionV1(
                    purpose="frontier_planning",
                    task_summary=goal[:500],  # Truncate for digest stability
                    complexity_hints={
                        "max_parallel": max_parallel,
                        "timeout_seconds": timeout_seconds,
                    },
                )
                signal_set = decision_signal_provider.signals(question, now=now())
                decision_signals_data = signal_set.to_dict()
            except Exception:
                # Provider that raises must never break planning
                pass

    task_family = fingerprint_task(goal).task_family

    tried: set[str] = set()
    tried_pools: set[str] = set()
    last = ""
    hint = ""
    for attempt in range(1, max_attempts + 1):
        choice, considered, requirements = _select_planner_candidate(
            selector,
            task_family=task_family,
            exclude_routes=frozenset(tried),
            exclude_pools=frozenset(tried_pools),
            now=now(),
        )
        if choice is None:
            hint = missing_proof_hint(considered)
            break
        events.emit(
            "plan_started",
            route_id=choice.route_id,
            provider=choice.provider,
            capacity_class=choice.capacity_class.value,
            max_capability_tier=requirements.max_capability_tier,
            planner_band=None,
            selection_reason=choice.reason,
            attempt=attempt,
        )
        try:
            plan_kwargs: dict[str, Any] = {}
            if spec:
                plan_kwargs["spec"] = spec
            if acceptance:
                plan_kwargs["acceptance"] = acceptance
            graph, terminal = await FrontierPlanner().plan(
                goal,
                repo=repo,
                executor=planner_executor or executor,
                route_id=choice.route_id,
                timeout_seconds=timeout_seconds,
                constraints=constraints,
                events=events,
                run_dir=run_dir,
                attempt=attempt,
                max_attempts=max_attempts,
                **plan_kwargs,
            )
        except OrchestrationError as exc:
            last = f"{choice.route_id}: {exc}"
            invalid_plan = isinstance(exc, PlanValidationError)
            source: WorkerTerminal | None = None
            if invalid_plan:
                # The model answered; its plan failed validation. That is planning
                # quality, not capacity: no cooldown, and never sniff status codes
                # from node ids or file names in the validation text.
                failure = FailureClassification(
                    category="plan_invalid",
                    action="REROUTE",
                    cooldown_seconds=0,
                    scope="none",
                    evidence=str(exc)[:300],
                )
            else:
                source = (
                    exc.terminal
                    if isinstance(exc, PlanningExecutorError)
                    else _terminal_from_error(choice.route_id, str(exc))
                )
                failure = classifier.classify(source, now=now())
            state = (
                "QUOTA"
                if failure.category in {"quota_exhausted", "rate_limited"}
                else "PLANNER_FAILED"
            )
            events.emit(
                "controller",
                state=state,
                route_id=choice.route_id,
                category=failure.category,
                detail=str(exc)[:300],
                fault_injected=source is not None
                and source.session_ref.startswith("fault-injected"),
            )
            if failure.action == "BLOCK":
                raise OrchestrationError(
                    f"planning blocked by local controller failure: {failure.category}: "
                    f"{failure.evidence}"
                ) from exc
            feedback = getattr(selector, "record_session_failure", None)
            if source is not None and callable(feedback):
                try:
                    recorded = feedback(
                        choice.route_id,
                        failure,
                        source,
                        now=now(),
                        provenance=f"{run_dir.name if run_dir else 'planner'}:plan:a{attempt}",
                    )
                    events.emit(
                        "controller",
                        route_id=choice.route_id,
                        phase="session_feedback",
                        recorded=bool(recorded and recorded.recorded),
                        reason=recorded.reason if recorded is not None else "no_health_cache",
                    )
                except Exception as feedback_error:
                    events.emit(
                        "controller",
                        route_id=choice.route_id,
                        recorded=False,
                        phase="session_feedback",
                        reason=f"persistence_error:{type(feedback_error).__name__}",
                    )
            credential_failure = (
                failure.scope == "provider" and failure.category in POOL_COOLDOWN_CATEGORIES
            )
            if failure.scope != "none" and failure.cooldown_seconds > 0:
                selector.record_failure(choice.route_id, failure, now=now())
                until = datetime.fromtimestamp(
                    now().timestamp() + failure.cooldown_seconds, timezone.utc
                )
                events.emit(
                    "cooldown",
                    key=pool_of(choice.route_id) if credential_failure else choice.route_id,
                    scope="pool" if credential_failure else "route",
                    category=failure.category,
                    until=until.isoformat(timespec="seconds"),
                )
            # Reselection never returns to the same backend through another alias
            # (cc/ and claude/, no-think/ wrappers share one credential pool). A
            # credential failure or an invalid plan drops the whole pool for this
            # planning call; any other failure drops every alias of the same model.
            # An invalid plan is the model's own quality, so the same model id is
            # dropped from other pools too.
            failed_pool, failed_model = backend_model(choice.route_id)
            excluded_pool = failed_pool if credential_failure or invalid_plan else ""
            if excluded_pool:
                tried_pools.add(excluded_pool)
            excluded = {choice.route_id}
            for candidate in considered:
                pool, model = backend_model(candidate.route_id)
                if model == failed_model and (invalid_plan or pool == failed_pool):
                    excluded.add(candidate.route_id)
            tried.update(excluded)
            events.emit(
                "controller",
                state="REPLACING",
                detail=f"reselecting planner after {failure.category}",
                excluded_pool=excluded_pool,
                excluded_routes=sorted(excluded),
            )
            continue
        events.emit(
            "controller",
            state="HEALTHY",
            route_id=choice.route_id,
            detail="plan produced",
            observed_model=terminal.model,
            session_ref=terminal.session_ref,
        )
        del terminal
        if max_parallel != graph.max_parallel:
            graph = WorkGraph(
                graph.goal,
                graph.nodes,
                graph.topology,
                graph.rationale,
                min(max_parallel, graph.max_parallel),
            )
        # SHADOW decision signals: emit decision_signals event if collected (SHADOW mode, at most once)
        # Wrapped in try/except: no SHADOW bookkeeping failure can affect planning outcome
        if decision_signals_data is not None and not decision_signals_emitted:
            try:
                events.emit(
                    "decision_signals",
                    mode="SHADOW",
                    signals=decision_signals_data,
                    actual_decision={
                        "frontier_planner_invoked": True,
                        "route_id": choice.route_id,
                        "provider": choice.provider,
                        "capacity_class": choice.capacity_class.value,
                    },
                )
                decision_signals_emitted = True
            except Exception as exc:
                # SHADOW emit failure: log and continue (planning outcome unaffected)
                import warnings

                warnings.warn(
                    f"BOD-199 SHADOW: decision_signals event emission failed: {exc}", stacklevel=2
                )
        return graph
    raise OrchestrationError(
        f"planning failed on every eligible frontier model; last: {last or 'none eligible'}"
        + (f"; {hint}" if hint else "")
    )


def _terminal_from_error(route_id: str, text: str) -> Any:
    from verdict.orchestration.contracts import WorkerTerminal

    code = None
    for token in ("429", "401", "402", "403", "400", "500", "502", "503", "504"):
        if token in text:
            code = int(token)
            break
    return WorkerTerminal(ok=False, model=route_id, error=text, status_code=code)


def load_or_create_run(root: Path, run_id: str | None) -> Path:
    run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6]
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def prior_validated(run_dir: Path) -> dict[str, tuple[str, str]]:
    """Resume support: node_id -> (commit, implementer route) for VALIDATED nodes.

    The implementer route is restored so reviewer independence survives a
    controller restart (a resumed run must still exclude who wrote the code).
    """
    path = run_dir / "events.jsonl"
    if not path.exists():
        return {}
    done: dict[str, tuple[str, str]] = {}
    for event in EventLog(path).read():
        if event.type == "node_state" and event.data.get("state") == NodeState.VALIDATED.value:
            commit = str(event.data.get("commit") or "")
            if commit:
                done[event.node_id] = (commit, str(event.data.get("route_id") or ""))
    return done


def prior_attempts(run_dir: Path) -> dict[str, int]:
    """node_id -> highest attempt number dispatched in previous controller lives."""
    path = run_dir / "events.jsonl"
    if not path.exists():
        return {}
    highest: dict[str, int] = {}
    for event in EventLog(path).read():
        if event.type == "dispatch":
            number = event.data.get("attempt")
            if isinstance(number, int):
                highest[event.node_id] = max(highest.get(event.node_id, 0), number)
    return highest


def _git_branch(repo: Path) -> str | None:
    import subprocess

    try:
        result = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _update_openspec_progress(
    graph_path: Path, block: dict[str, Any], graph: WorkGraph, log: EventLog, lock: threading.Lock
) -> None:
    """Project node events into durable task/proof state after every event.

    ``lock`` is the run's own lock: the projection mutates the run's shared ``block`` and
    publishes ``graph.json`` through one fixed ``graph.tmp``, and it is reached from every
    thread that emits a run event (#1465).
    """
    with lock:
        _update_openspec_progress_locked(graph_path, block, graph, log)


def _update_openspec_progress_locked(
    graph_path: Path, block: dict[str, Any], graph: WorkGraph, log: EventLog
) -> None:
    import re

    task_ids: dict[str, str] = {}
    change_dir = Path(str(block.get("change_dir", "")))
    tasks_file = change_dir / "tasks.md"
    if tasks_file.is_file():
        try:
            items = re.findall(r"^\s*- \[.\]\s+([\w.-]+)\s+(.+)$", tasks_file.read_text(), re.M)
            for node in graph.nodes:
                matches = [
                    key
                    for key, description in items
                    if node.node_id == key or node.objective.strip() == description.strip()
                ]
                if len(matches) == 1:
                    task_ids[node.node_id] = matches[0]
        except OSError:
            pass
    block["mapping_source"] = "tasks.md_exact_or_node_id" if task_ids else "node_id"
    block["task_mapping"] = {
        node.node_id: task_ids.get(node.node_id, node.node_id) for node in graph.nodes
    }
    states: dict[str, str] = {}
    for event in log.read_complete():
        if event.type == "node_state":
            states[event.node_id] = str(event.data.get("state", ""))
        elif event.type == "dispatch":
            block["worktree"] = event.data.get("worktree") or str(graph_path.parent)
        elif event.type == "run_finished":
            block["proof_state"] = str(event.data.get("outcome", "BLOCKED"))
    block["completed_tasks"] = [
        block["task_mapping"][node.node_id]
        for node in graph.nodes
        if states.get(node.node_id) == NodeState.VALIDATED.value
    ]
    active = next(
        (
            node.node_id
            for node in graph.nodes
            if states.get(node.node_id) not in (NodeState.VALIDATED.value, NodeState.BLOCKED.value)
        ),
        None,
    )
    block["current_task"] = block["task_mapping"][active] if active is not None else None
    raw = json.loads(graph_path.read_text())
    raw["openspec"] = block
    temp = graph_path.with_suffix(".tmp")
    temp.write_text(json.dumps(raw, indent=2))
    temp.replace(graph_path)


def _blocked_before_plan(run_dir: Path, reason: str) -> GoldenRunResult:
    """Settle a run that ended before planning finished, with a verifiable receipt."""
    with contextlib.suppress(Exception):  # receipt evidence must never mask the cause
        write_run_receipt(run_dir)
    return GoldenRunResult(run_dir, RunOutcome.BLOCKED.value, reason, run_dir / "receipt.json")


_P = ParamSpec("_P")
_R = TypeVar("_R")
_TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _signal_is_unclaimed(handler: Any) -> bool:
    """True when nobody but the interpreter (or ``asyncio.run`` for SIGINT) handles the signal.

    ``signal.getsignal`` shows a handler installed with ``loop.add_signal_handler`` as asyncio's
    own no-op, which is not any of these: such a signal is somebody else's, and replacing it
    would lose their callback for good (asyncio cannot give it back).
    """
    if handler in (signal.SIG_DFL, signal.default_int_handler):
        return True
    # Python 3.11+: ``asyncio.run`` handles SIGINT with a partial of ``Runner._on_sigint``.
    runner = getattr(asyncio, "Runner", None)
    target = handler.func if isinstance(handler, functools.partial) else handler
    return runner is not None and isinstance(getattr(target, "__self__", None), runner)


@contextlib.contextmanager
def _cancel_task_on_termination(received: list[int]) -> Iterator[None]:
    """While open, SIGTERM and SIGINT cancel the task that opened it, and say which in ``received``.

    A default SIGTERM ends the process on the spot, and with it the cleanup of every worker the
    run started: workers run in sessions of their own, so nothing else ends them.  Cancelling the
    run's task instead lets each attempt end its worker's processes (the cancellation reaches
    ``DagRuntime.run``, which cancels and awaits its node drivers) before the process exits.

    The first signal takes the handlers down, so a second one has its default effect: the
    operator's way out of a cleanup that hangs.  The previous handlers are put back on the way
    out.  Only in the main thread of a loop that supports signal handlers; anywhere else (a
    worker thread, a platform without them) nothing is installed and the signal keeps its default.
    A signal that something else already handles (:func:`_signal_is_unclaimed`) is left to it.
    """
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    previous: dict[signal.Signals, Any] = {}
    if task is not None and threading.current_thread() is threading.main_thread():

        def on_signal(signum: int) -> None:
            received.append(signum)
            for installed in tuple(previous):
                loop.remove_signal_handler(installed)
            task.cancel()

        for sig in _TERMINATION_SIGNALS:
            before = signal.getsignal(sig)
            if not _signal_is_unclaimed(before):
                continue
            try:
                loop.add_signal_handler(sig, on_signal, sig)
            except (NotImplementedError, RuntimeError, ValueError, OSError):
                continue
            previous[sig] = before
    try:
        yield
    finally:
        for sig, before in previous.items():
            loop.remove_signal_handler(sig)
            if before is not None:
                signal.signal(sig, before)


def _exit_when_signalled(
    run: Callable[_P, Coroutine[Any, Any, _R]],
) -> Callable[_P, Coroutine[Any, Any, _R]]:
    """Run ``run`` so that SIGTERM or SIGINT ends it by cancellation and then ends the process
    with the status of a signalled process (128 plus the signal number), not a traceback.

    The run is left without ``run_finished``: that is how an interrupted controller looks to the
    supervisor, which resumes it.  It is never routed into the operator's cancel request, which
    settles the run as CANCELLED.
    """

    @functools.wraps(run)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        received: list[int] = []
        with _cancel_task_on_termination(received):
            try:
                return await run(*args, **kwargs)
            except asyncio.CancelledError:
                if received:
                    raise SystemExit(128 + received[0]) from None
                raise

    return wrapper


@_exit_when_signalled
async def run_golden_path(
    goal: str,
    *,
    repo: Path,
    runs_root: Path,
    selector: ModelSelector,
    executor: WorkerExecutor,
    classifier: FailureClassifier,
    reviewer: Reviewer | None,
    planner_executor: WorkerExecutor | None = None,
    graph: WorkGraph | None = None,
    run_id: str | None = None,
    policy: RuntimePolicy = RuntimePolicy(),
    constraints: str = "",
    summary: Callable[[], Mapping[str, Any]] | None = None,
    inflight: dict[str, str] | None = None,
    openspec_change_dir: Path | None = None,
    decision_signal_provider: DecisionSignalProvider | None = None,
    mode: str = "",
    dispatch_authority: DispatchAuthority | None = None,
    model_rows: Mapping[str, Mapping[str, Any]] | None = None,
    checkpoint_restore: Callable[..., Any] | None = None,
    checkpoint_save: Callable[..., Any] | None = None,
    handoffs: WorkerHandoffs | None = None,
) -> GoldenRunResult:
    # TYPESAFE credentials migration: auto-wire factory default when no provider injected
    if decision_signal_provider is None:
        from verdict.decision_signals.factory import provider_from_env

        decision_signal_provider = provider_from_env()

    run_dir = load_or_create_run(runs_root, run_id)
    log = EventLog(run_dir / "events.jsonl")
    events = _Progress(log, run_dir / PROGRESS_FILE, run_dir.name)
    # BOD-90: optional OTel root span for this orchestration run
    from verdict.tracing import start_run_span

    _otel_root = start_run_span(run_dir.name, goal, str(repo))
    events.set_trace_span(_otel_root)
    resumed = prior_validated(run_dir)
    graph_path = run_dir / GRAPH_FILE
    if graph_path.exists():
        try:
            existing = json.loads(graph_path.read_text())
            if isinstance(existing.get("openspec"), dict) and isinstance(
                existing["openspec"].get("conformance_result"), dict
            ):
                # Revalidation is required on resume; old check cannot authorize a new run.
                existing["openspec"]["conformance_result"] = None
                graph_path.write_text(json.dumps(existing, indent=2))
        except (OSError, ValueError):
            pass  # Existing graph validation below fails closed as before.
    # BOD-188: record executor identity for harness-independence proof.
    # Planning can now use a distinct answer-only backend from worker dispatch.
    _worker_backend = DEFAULT_REGISTRY.label_for(executor)
    _planner_backend = DEFAULT_REGISTRY.label_for(planner_executor or executor)
    # BOD-225: capture once; resumed starts keep the original producer. Legacy
    # runs without producer remain legacy, even after an upgrade of Verdict.
    prior_started = next((e for e in log.read() if e.type == "run_started"), None)
    producer = capture_producer() if prior_started is None else producer_from_started(prior_started)
    producer_kwargs: dict[str, Any] = {"producer": producer} if producer is not None else {}
    constraints_digest = hashlib.sha256(constraints.encode()).hexdigest() if constraints else ""
    if prior_started is not None:
        # A resumed run may plan again, so it must use the constraints it started with.
        original = str(prior_started.data.get("constraints_sha256") or "")
        if constraints_digest != original:
            reason = "resume constraints differ from the constraints the run was planned under"
            events.emit("run_finished", outcome=RunOutcome.BLOCKED.value, reason=reason)
            _otel_root.end()
            return GoldenRunResult(
                run_dir, RunOutcome.BLOCKED.value, reason, run_dir / "receipt.json"
            )
        constraints_digest = original
    events.emit(
        "run_started",
        run_id=run_dir.name,
        goal=goal,
        repo=str(repo),
        # BOD-267: who controls this run and who owns root failover. Set by the
        # external supervisor (prime_supervisor.py); absent for a bare launch.
        controller_route=os.environ.get("VERDICT_ACTIVE_CONTROLLER_ROUTE", ""),
        controller_generation=os.environ.get("VERDICT_CONTROLLER_GENERATION", ""),
        resumed_nodes=sorted(resumed),
        executor=_worker_backend,
        worker_backend=_worker_backend,
        planner_backend=_planner_backend,
        retry_budget={
            "max_attempts_per_node": policy.max_attempts_per_node,
            "max_parallel": policy.max_parallel,
            "max_cooldown_wait_seconds": policy.max_cooldown_wait_seconds,
        },
        # Authoritative mode marker for replay classification.  Passed explicitly
        # by the caller (e.g. demo_scenario.py); absent ("") for live runs.
        mode=mode,
        **producer_kwargs,
        # Digest only: the text itself reaches the planner prompt, not the event log.
        **({"constraints_sha256": constraints_digest} if constraints_digest else {}),
    )
    if resumed:
        events.emit(
            "controller", state="RESUMED", detail=f"{len(resumed)} validated node(s) reused"
        )
    if summary is not None:
        counts = {k: v for k, v in summary().items() if isinstance(v, int) and k != "node_id"}
        if any(v > 0 for v in counts.values()):
            events.emit("eligibility", "", **counts)
    graph_path = run_dir / GRAPH_FILE
    events.emit("understand", **_task_profile(goal, repo, graph))
    _run_signals_data: dict[str, Any] | None = None  # BOD-203: one provider call per run
    try:
        # Create durable change state before admitting any work.
        openspec_block: dict[str, Any] | None = None
        if openspec_change_dir is not None:
            from verdict.openspec_lifecycle import (
                OpenSpecChange,
                change_id_to_linear_issue,
                spec_revision_digest,
            )

            change = OpenSpecChange(
                change_id=openspec_change_dir.name,
                linear_issue=change_id_to_linear_issue(openspec_change_dir.name),
                schema="verdict-change-v1",
                change_dir=openspec_change_dir,
                artifacts={},
            )
            openspec_block = {
                "linear_issue": change.linear_issue,
                "openspec_change": change.change_id,
                "openspec_schema": change.schema,
                "change_dir": str(change.change_dir),
                "spec_revision_digest": spec_revision_digest(change),
                "current_task": None,
                "completed_tasks": [],
                "mapping_source": "node_id",
                "repo": str(repo.resolve()),
                "worktree": str(repo.resolve()),
                "branch": _git_branch(repo),
                "pr": None,
                "proof_state": "PENDING",
                "conformance_result": None,
            }

        # Check for spec digest changes on resume (OpenSpec spec_changed marker) whenever graph.json exists with a block
        if graph_path.exists():
            graph_raw = json.loads(graph_path.read_text())

            if "openspec" in graph_raw:
                from verdict.openspec_lifecycle import OpenSpecChange, spec_revision_digest

                raw_openspec = graph_raw["openspec"]
                # Fail closed: block must be a dict
                if not isinstance(raw_openspec, dict):
                    events.emit(
                        "controller",
                        message=f"OpenSpec block is not a dict: {SPEC_CHANGED}",
                        block_type=type(raw_openspec).__name__,
                    )
                    events.emit(
                        "run_finished",
                        outcome=RunOutcome.BLOCKED.value,
                        reason=f"OpenSpec block malformed: {SPEC_CHANGED}",
                    )
                    return _blocked_before_plan(
                        run_dir, f"OpenSpec block malformed: {SPEC_CHANGED}"
                    )

                openspec_block = raw_openspec
                change_dir_str = openspec_block.get("change_dir", "")
                persisted_digest = openspec_block.get("spec_revision_digest", "")

                # Fail closed: missing or empty change_dir or digest
                if not change_dir_str or not persisted_digest:
                    events.emit(
                        "controller",
                        message=f"OpenSpec change_dir or digest missing: {SPEC_CHANGED}",
                        has_dir=bool(change_dir_str),
                        has_digest=bool(persisted_digest),
                    )
                    events.emit(
                        "run_finished",
                        outcome=RunOutcome.BLOCKED.value,
                        reason=f"OpenSpec change_dir or digest missing: {SPEC_CHANGED}",
                    )
                    return _blocked_before_plan(run_dir, f"OpenSpec incomplete: {SPEC_CHANGED}")

                change_dir = Path(change_dir_str)
                if not change_dir.exists():
                    events.emit(
                        "controller",
                        message=f"OpenSpec change directory missing: {SPEC_CHANGED}",
                        change_dir=str(change_dir),
                    )
                    events.emit(
                        "run_finished",
                        outcome=RunOutcome.BLOCKED.value,
                        reason=f"OpenSpec change directory missing: {SPEC_CHANGED}",
                    )
                    return _blocked_before_plan(
                        run_dir, f"OpenSpec change directory missing: {SPEC_CHANGED}"
                    )

                # Recompute digest from change_dir
                change = OpenSpecChange(
                    change_id=openspec_block.get("openspec_change", ""),
                    linear_issue=openspec_block.get("linear_issue"),
                    schema=openspec_block.get("openspec_schema", ""),
                    change_dir=change_dir,
                    artifacts={},
                )
                current_digest = spec_revision_digest(change)

                if current_digest != persisted_digest:
                    events.emit(
                        "controller",
                        message=f"OpenSpec {SPEC_CHANGED}: digest mismatch",
                        persisted=persisted_digest[:12],
                        current=current_digest[:12],
                    )
                    events.emit(
                        "run_finished",
                        outcome=RunOutcome.BLOCKED.value,
                        reason=f"OpenSpec {SPEC_CHANGED}: digest mismatch (was {persisted_digest[:12]}, now {current_digest[:12]})",
                    )
                    return _blocked_before_plan(
                        run_dir, f"OpenSpec {SPEC_CHANGED}: digest mismatch"
                    )

            # Load graph from file only if not provided
            if graph is None:
                graph = WorkGraph.from_dict(
                    {k: v for k, v in graph_raw.items() if k != "run_id"},
                    allow_merge_only_owned_files=True,
                )
        if openspec_block is not None:
            from verdict.openspec_lifecycle import OpenSpecChange, admit_significant_change

            change_dir = Path(str(openspec_block.get("change_dir", "")))
            change = OpenSpecChange(
                change_id=str(openspec_block.get("openspec_change", "")),
                linear_issue=openspec_block.get("linear_issue"),
                schema=str(openspec_block.get("openspec_schema", "")),
                change_dir=change_dir,
                artifacts={},
            )
            try:
                admission = admit_significant_change(change if change_dir.is_dir() else None, repo)
                admission_reason = admission.reason
                admitted = admission.admitted
            except Exception as exc:
                admission_reason = f"OpenSpec admission unavailable: {type(exc).__name__}: {exc}"
                admitted = False
            events.emit("openspec_admission", admitted=admitted, reason=admission_reason)
            if not admitted:
                openspec_block["proof_state"] = "BLOCKED"
                graph_path.write_text(
                    json.dumps(
                        {
                            **(
                                graph.to_dict()
                                if graph is not None
                                else {"goal": goal, "nodes": []}
                            ),
                            "run_id": run_dir.name,
                            "openspec": openspec_block,
                        },
                        indent=2,
                    )
                )
                events.emit(
                    "run_finished", outcome=RunOutcome.BLOCKED.value, reason=admission_reason
                )
                return _blocked_before_plan(run_dir, admission_reason)
        # BOD-340: the approved operator policy is the single authority for
        # native execution boundaries; fail closed before any planning or
        # dispatch.  Memory retrieval never approves or promotes rules.
        from verdict.operator_policy import ActionContext, PolicyUnavailableError, admit_action

        try:
            _policy_verdict, _policy_audit = admit_action(
                ActionContext(
                    action="orchestrate.run",
                    argv=("verdict", "orchestrate"),
                    cwd=str(repo),
                    worktree=str(repo),
                    linear_issue=(openspec_block or {}).get("linear_issue"),
                    acceptance_criteria=tuple(
                        str(item) for item in (openspec_block or {}).get("acceptance_criteria", ())
                    ),
                )
            )
        except PolicyUnavailableError as exc:
            admission_reason = f"operator policy unavailable: {exc}"
            return _blocked_before_plan(run_dir, admission_reason)
        if not _policy_verdict.allowed:
            admission_reason = f"operator policy denied: {_policy_verdict.reason}"
            events.emit(
                "operator_policy_denied",
                decision_id=_policy_audit["decision_id"],
                reason=_policy_verdict.reason,
            )
            return _blocked_before_plan(run_dir, admission_reason)
        # BOD-203: collect decision signals ONCE, reuse for both planning
        # and context-budget advisory (one provider call per run).
        if decision_signal_provider is not None:
            from verdict.decision_signals.shadow import should_collect_signals

            if should_collect_signals():
                try:
                    from verdict.decision_signals.contracts import DecisionQuestionV1

                    _q = DecisionQuestionV1(
                        purpose="frontier_planning",
                        task_summary=goal[:500],
                        complexity_hints={"max_parallel": policy.max_parallel},
                    )
                    _sig_set = decision_signal_provider.signals(_q, now=datetime.now(timezone.utc))
                    _run_signals_data = _sig_set.to_dict()
                except Exception:
                    pass  # provider failure must never break the run

        if graph is None:
            graph = await plan_with_failover(
                goal,
                repo=repo,
                selector=selector,
                executor=executor,
                classifier=classifier,
                planner_executor=planner_executor,
                events=events,
                run_dir=run_dir,
                constraints=constraints,
                max_parallel=policy.max_parallel,
                decision_signal_provider=decision_signal_provider,
                _precollected_signals=_run_signals_data,
            )
    except (PlannerBandError, PlannerBandConfigError) as exc:
        # Band config or empty-band failures from plan_with_failover → clean BLOCKED.
        _pb_msg = str(exc)
        events.emit("run_finished", outcome=RunOutcome.BLOCKED.value, reason=_pb_msg[:500])
        error_graph_pb: dict[str, Any] = {"goal": goal, "nodes": [], "run_id": run_dir.name}
        if openspec_block:
            error_graph_pb["openspec"] = openspec_block
        graph_path.write_text(json.dumps(error_graph_pb))
        return _blocked_before_plan(run_dir, _pb_msg)
    except OrchestrationError as exc:
        events.emit("run_finished", outcome=RunOutcome.BLOCKED.value, reason=str(exc)[:500])
        error_graph: dict[str, Any] = {"goal": goal, "nodes": [], "run_id": run_dir.name}
        if openspec_block:
            error_graph["openspec"] = openspec_block
        graph_path.write_text(json.dumps(error_graph))
        return _blocked_before_plan(run_dir, str(exc))
    graph_data = {**graph.to_dict(), "run_id": run_dir.name}
    if openspec_block:
        graph_data["openspec"] = openspec_block
    graph_path.write_text(json.dumps(graph_data, indent=2))
    if openspec_block is not None:
        openspec_block.setdefault("repo", str(repo.resolve()))
        openspec_block.setdefault("worktree", str(repo.resolve()))
        openspec_block.setdefault("branch", _git_branch(repo))
        openspec_block.setdefault("pr", None)
        openspec_block.setdefault("proof_state", "PENDING")
        progress_lock = threading.Lock()
        events.on_event = lambda: _update_openspec_progress(
            graph_path, openspec_block, graph, log, progress_lock
        )
        events.on_event()
    events.emit(
        "plan_ready",
        nodes=[n.to_dict() for n in graph.nodes],
        layers=[list(layer) for layer in graph.layers()],
        topology=graph.topology.value,
        rationale=list(graph.rationale),
    )

    # After the graph is known, check whether any --executor-map keys are missing
    # from the plan.  This surfaces typos regardless of whether --graph was given.
    # Unwrap known single-layer wrappers (FaultInjectingExecutor.inner, etc.) so
    # the check works when --inject is combined with --executor-map.
    from verdict.orchestration.executors import MixedExecutor as _MixedExecutor

    def _find_mixed(ex: object) -> _MixedExecutor | None:
        """Walk single-inner wrappers until we find a MixedExecutor or give up."""
        seen: set[int] = set()
        while ex is not None:
            if id(ex) in seen:
                break
            seen.add(id(ex))
            if isinstance(ex, _MixedExecutor):
                return ex
            inner = getattr(ex, "inner", None)
            if inner is None:
                break
            ex = inner
        return None

    _mixed = _find_mixed(executor)
    if _mixed is not None:
        planned_ids = {n.node_id for n in graph.nodes}
        unmatched = sorted(k for k in _mixed.mapped_node_ids if k not in planned_ids)
        if unmatched:
            import sys as _sys

            _sys.stderr.write(
                f"warning: --executor-map: node id(s) {unmatched!r} "
                f"not found in the final plan; they will never route; "
                f"known ids: {sorted(planned_ids)!r}\n"
            )
            events.emit("executor_map_unmatched", unmatched_keys=unmatched)

    def _git_head(cwd: Path) -> str:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return result.stdout.strip()

    def hydrate_with_research_pack(
        node: WorkNode,
        cwd: Path,
        run_dir: Path,
        *,
        goal: str,
        context_budget_bytes: int = 60_000,
        context_plan: ContextPlan | None = None,
        mandatory_suffix: str = "",
        constraints: str = "",
    ) -> WorkerPrompt:
        """Hydrate a node prompt, reusing a persisted research pack when available.

        On retry/replacement the persisted ResearchPack (same
        research_pack_id/research_revision) is re-bound with any accumulated
        failure/review deltas and passed as prepared_context, so the worker
        does not repeat settled research. A stale or non-fitting pack falls
        back to building fresh context.
        """
        pack_path = run_dir / "context_artifacts" / f"{node.node_id}.json"
        prepared = None
        repo_revision = _clean_repo_revision(cwd) or ""
        if repo_revision:
            try:
                global_pack = load_or_build_global_pack(run_dir, graph, repo=cwd, goal=goal)
                global_pack = refresh_stale_items(global_pack, cwd)
                save_global_pack(run_dir, global_pack)
                node_slice = slice_for_node(
                    global_pack,
                    node,
                    repo=cwd,
                    max_context_bytes=context_budget_bytes,
                    context_plan=context_plan,
                    mandatory_prompt_tokens=estimate_tokens(mandatory_suffix) + 1,
                )
                record_slice_sidecar(run_dir, node_slice)
                core_items = tuple(item for item in node_slice.items if item.scope.shared_core)
                if not core_items:
                    core_items = node_slice.items[:1]
                core_text = "\n".join(item.content for item in core_items)
                core_slice = node_slice.__class__(
                    node.node_id,
                    node_slice.pack_id,
                    tuple(item.item_id for item in core_items),
                    core_items,
                    node_slice.omitted_item_ids,
                    node_slice.context.__class__(
                        core_text, None, node_slice.context.budget_source, ()
                    ),
                )
                control = pad_to_budget(core_slice, node_slice, global_pack.items)
                control_path = context_artifact_path(run_dir, f"{node.node_id}.control.json")
                control_path.write_text(
                    json.dumps(
                        {
                            "node_id": node.node_id,
                            "pack_id": control.pack_id,
                            "item_ids": list(control.item_ids),
                            "tokens": estimate_tokens(control.context.text),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                prepared = node_slice.context
            except GlobalPackError:
                # A bound pack that cannot be rebuilt is not replaced by a silent fallback.
                raise
            except (OSError, ValueError, json.JSONDecodeError):
                prepared = None
        if prepared is None and pack_path.exists():
            try:
                contained = context_artifact_path(run_dir, f"{node.node_id}.json")
                research = ResearchPack.from_dict(json.loads(contained.read_text()))
                repo_revision = _git_head(cwd)
                research = reuse_research_pack(
                    node,
                    research,
                    repo_revision=repo_revision,
                    source_revisions=observe_research_sources(cwd, research.source_revisions),
                )
                prepared = project_research_pack(
                    research,
                    max_context_bytes=context_budget_bytes,
                    context_plan=context_plan,
                    mandatory_prompt_tokens=estimate_tokens(mandatory_suffix) + 1,
                )
            except (ValueError, OSError, json.JSONDecodeError, subprocess.SubprocessError):
                # Stale pack or unreadable worktree: build fresh context.
                prepared = None
        prompt: WorkerPrompt
        if prepared is not None:
            try:
                prompt = hydrate_node_prompt(
                    node,
                    repo=cwd,
                    goal=goal,
                    max_context_bytes=context_budget_bytes,
                    max_prompt_bytes=context_budget_bytes,
                    context_plan=context_plan,
                    mandatory_suffix=mandatory_suffix,
                    structured=True,
                    prepared_context=prepared,
                )
            except ValueError:
                # Prepared context exceeds the budget: build fresh instead.
                prepared = None
                prompt = hydrate_node_prompt(
                    node,
                    repo=cwd,
                    goal=goal,
                    max_context_bytes=context_budget_bytes,
                    max_prompt_bytes=context_budget_bytes,
                    context_plan=context_plan,
                    mandatory_suffix=mandatory_suffix,
                    structured=True,
                )
        else:
            prompt = hydrate_node_prompt(
                node,
                repo=cwd,
                goal=goal,
                max_context_bytes=context_budget_bytes,
                max_prompt_bytes=context_budget_bytes,
                context_plan=context_plan,
                mandatory_suffix=mandatory_suffix,
                structured=True,
            )
        shared, shared_omissions = build_shared_core_unit(
            run_id=run_dir.name,
            goal=goal,
            constraints=constraints,
            required_context=node.required_context,
        )
        upstream, upstream_omissions = build_upstream_units(
            run_dir=run_dir, run_id=run_dir.name, node=node
        )
        extra = tuple(unit for unit in ((shared,) if shared is not None else ()) + upstream)
        merged = merge_coordinator_context(
            prompt.context,
            extra,
            (*shared_omissions, *upstream_omissions),
            repo=cwd,
            max_context_bytes=context_budget_bytes,
            context_plan=context_plan,
            mandatory_prompt_tokens=prompt.mandatory_prompt_tokens,
        )
        if merged.text and merged.text != prompt.context.text:
            text = prompt.text.replace(prompt.context.text, merged.text, 1)
        elif merged.text and prompt.context.text not in prompt.text:
            text = prompt.text + "\n" + merged.text
        else:
            text = prompt.text
        if merged.pack is not None:
            try:
                from verdict.story_lifecycle.ledger import StageLedger
                from verdict.story_lifecycle.research import ResearchBasis

                story_id = run_dir.name
                ledger = StageLedger(run_dir, story_id)
                ResearchBasis(ledger).record_context_consumption(
                    merged.pack,
                    expected_digest=merged.pack.digest,
                    consumer_role="worker",
                    run_id=run_dir.name,
                    story_id=story_id,
                    fence=1,
                )
            except (OSError, ValueError):
                pass
        return WorkerPrompt(
            text,
            merged,
            prompt.mandatory_prompt_tokens,
            prompt.mandatory_prompt_bytes,
            builder_identity(hydrate_node_prompt, hydrate_with_research_pack),
        )

    def prompt_for(
        node: WorkNode,
        cwd: Path,
        *,
        context_budget_bytes: int = 60_000,
        context_plan: ContextPlan | None = None,
        mandatory_suffix: str = "",
    ) -> WorkerPrompt:
        return hydrate_with_research_pack(
            node,
            cwd,
            run_dir,
            goal=goal,
            context_budget_bytes=context_budget_bytes,
            context_plan=context_plan,
            mandatory_suffix=mandatory_suffix,
            constraints=constraints,
        )

    runtime = DagRuntime(
        executor_label=DEFAULT_REGISTRY.label_for,
        repo=repo,
        run_dir=run_dir,
        graph=graph,
        selector=selector,
        executor=executor,
        classifier=classifier,
        events=events,
        prompt_for=prompt_for,
        reviewer=reviewer,
        policy=policy,
        inflight=inflight,
        dispatch_authority=dispatch_authority,
        model_rows=model_rows,
        handoffs=handoffs,
    )
    # Attempts dispatched by an earlier controller life keep their numbers; the
    # next attempt continues after them so the receipt never merges two lives.
    for node_id, attempts in prior_attempts(run_dir).items():
        if node_id in runtime.nodes and node_id not in resumed:
            runtime.nodes[node_id].attempt = attempts
            if attempts:
                events.emit(
                    "controller",
                    state="ABANDONED_ATTEMPT",
                    node_id=node_id,
                    detail=f"{attempts} attempt(s) from a previous controller life",
                )
    for node_id, (commit, route_id) in resumed.items():
        if node_id in runtime.nodes:
            runtime.nodes[node_id].state = NodeState.VALIDATED
            runtime.nodes[node_id].commit = commit
            runtime.nodes[node_id].route_id = route_id

    supervisor_state: Any = None
    restored_counts: Mapping[str, int] = {}
    if checkpoint_restore is not None:
        supervisor_state = _CheckpointSupervisor(0, 0.0)
        try:
            restored = checkpoint_restore(
                runtime.nodes, runtime._processed_controls, supervisor_state
            )
        except Exception as exc:
            if getattr(exc, "code", "") != "checkpoint_unrestorable" and str(exc) != (
                "checkpoint_unrestorable"
            ):
                raise
            events.emit(
                "run_finished", outcome=RunOutcome.BLOCKED.value, reason="checkpoint_unrestorable"
            )
            _otel_root.end()
            return GoldenRunResult(
                run_dir,
                RunOutcome.BLOCKED.value,
                "checkpoint_unrestorable",
                run_dir / "receipt.json",
            )
        if isinstance(restored, Mapping):
            restored_counts = restored
        deadline = float(getattr(supervisor_state, "deadline", 0.0) or 0.0)
        if deadline > 0:
            remaining = deadline - time.time()
            if remaining <= 0:
                events.emit(
                    "run_finished", outcome=RunOutcome.BLOCKED.value, reason="wall_deadline"
                )
                _otel_root.end()
                return GoldenRunResult(
                    run_dir, RunOutcome.BLOCKED.value, "wall_deadline", run_dir / "receipt.json"
                )
            runtime.policy = replace(runtime.policy, run_deadline_seconds=remaining)

    # ------------------------------------------------------------------
    # BOD-203 AC3: advisory context budget from OpenJev context_need
    # ------------------------------------------------------------------
    # Reuse the signal set already collected above (one provider call per run).
    _advisory_ctx: dict[str, Any] | None = None
    try:
        from verdict.decision_signals.shadow import get_signals_mode

        _signals_mode = get_signals_mode()
        if _run_signals_data is not None:
            _sig_signals = _run_signals_data.get("signals")
            _sig_confidence = float(_run_signals_data.get("confidence", 0.0))
            _sig_failure = _run_signals_data.get("failure_class")

            advisory_budget, tier = _context_need_advisory_budget(
                _sig_signals if _sig_failure is None else None,
                confidence=_sig_confidence,
                policy=policy,
            )
            applied = _signals_mode == "ADVISORY" and tier.startswith(
                ("self_contained", "needs_some_context", "heavy_context_required")
            )

            if applied:
                # ADVISORY mode: set initial context_budget on every non-resumed node.
                # Nodes that already have a budget (e.g. from _repack) are not overwritten.
                for nr in runtime.nodes.values():
                    if nr.state != NodeState.VALIDATED and nr.context_budget == 0:
                        nr.context_budget = advisory_budget

            _advisory_ctx = {
                "advisory_context_budget_bytes": advisory_budget,
                "baseline_context_budget_bytes": policy.context_budget_bytes,
                "applied": applied,
                "tier": tier,
                "context_need": (_sig_signals.get("context_need") if _sig_signals else None),
                "confidence": _sig_confidence,
                "mode": _signals_mode,
            }
            events.emit("decision_signals_context_budget", **_advisory_ctx)
    except Exception:
        # BOD-203: advisory budget failure must never break the run.
        pass

    # Settle the previous coordinator's open work before anything new is assigned.
    handoff_problem = (
        "" if handoffs is None else handoffs.open(graph, resumed) or handoffs.restore(runtime.nodes)
    )
    if handoff_problem:
        events.emit("run_finished", outcome=RunOutcome.BLOCKED.value, reason=handoff_problem)
        _otel_root.end()
        return GoldenRunResult(
            run_dir, RunOutcome.BLOCKED.value, handoff_problem, run_dir / "receipt.json"
        )
    result = await runtime.run()
    if checkpoint_save is not None:
        if supervisor_state is None:
            supervisor_state = _CheckpointSupervisor(
                0, time.time() + float(runtime.policy.run_deadline_seconds)
            )
        checkpoint_save(
            runtime.nodes, runtime._processed_controls, supervisor_state, dict(restored_counts)
        )
    if openspec_block is not None:
        from verdict.openspec_lifecycle import OpenSpecChange, check_conformance

        change = OpenSpecChange(
            change_id=str(openspec_block.get("openspec_change", "")),
            linear_issue=openspec_block.get("linear_issue"),
            schema=str(openspec_block.get("openspec_schema", "")),
            change_dir=Path(str(openspec_block.get("change_dir", ""))),
            artifacts={},
        )
        conformance = check_conformance(repo, change)
        if conformance["spec_revision_digest"] != openspec_block.get("spec_revision_digest"):
            conformance["status"] = "BLOCKED"
            conformance["reason"] = SPEC_CHANGED
        openspec_block["conformance_result"] = conformance
        events.emit("openspec_conformance", result=conformance)
    try:
        receipt_path = write_run_receipt(run_dir)
        receipt = json.loads(receipt_path.read_text())
        outcome, reason = completion_verdict(receipt)
    except Exception as exc:  # evidence failure is BLOCKED, never a crash
        events.emit(
            "controller", state="RECEIPT_FAILED", detail=f"{type(exc).__name__}: {exc}"[:300]
        )
        _otel_root.end()
        return GoldenRunResult(
            run_dir,
            RunOutcome.BLOCKED.value,
            f"receipt could not be built: {type(exc).__name__}: {exc}",
            run_dir / "receipt.json",
        )
    if outcome != result.outcome.value:
        # The receipt is authoritative: a runtime COMPLETE without evidence is BLOCKED.
        events.emit(
            "controller",
            state="VERDICT_OVERRIDE",
            detail=f"runtime={result.outcome.value} receipt={outcome}: {reason}",
        )
        # Rewrite receipt so events_digest covers the VERDICT_OVERRIDE event.
        with contextlib.suppress(Exception):
            receipt_path = write_run_receipt(run_dir)
    _otel_root.end()
    return GoldenRunResult(
        run_dir, outcome, reason if outcome != "COMPLETE" else result.reason, receipt_path
    )
