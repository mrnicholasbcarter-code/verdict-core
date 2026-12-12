"""Bounded verification refresh coordinator (BOD-292, unit 3).

One safe, bounded refresh path that keeps at-rest health current the moment a
consumer needs it, without probing thousands of routes or spending metered
quota without consent.

Operator decisions (2026-10-08) this module implements:

* health evidence is auto-refreshed the moment a consumer needs it (verified
  view open, Prime picker preview/apply for the involved ids, selection before
  dispatch);
* consumers WAIT for the bounded refresh (progress only, no provisional list)
  then render from reloaded evidence; fresh needed entries => zero calls and no
  wait;
* auto-refresh only probes prepaid FREE/SUBSCRIPTION routes; METERED/UNKNOWN
  need explicit digest-bound consent elsewhere; ``VERDICT_AUTO_REFRESH=0``
  disables auto-refresh;
* autocomplete never probes or waits (it never calls this module).

The coordinator is a single-flight owner: one nonblocking cross-process job
lock beside the configured health-cache plus an atomic in-progress marker. A
second trigger joins and waits on the in-flight job rather than queueing a
second sweep. Every cache write is serialized through
``HealthCache.merge_and_save`` so a daemon prober and a joined worker cannot
clobber each other.

The projection itself (unit 1's ``verdict/orchestration/verified_models.py``)
is pure and read-only. This module does not import it; it depends only on the
narrow :class:`VerifiedRow` structural protocol defined here so the coordinator
is testable with fixtures. Unit 2 integrates the real projection.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from verdict.orchestration.credential_pools import canonical_route, pool_of
from verdict.orchestration.health_cache import (
    CATEGORY_AUTH,
    CATEGORY_OK,
    CATEGORY_PAYMENT,
    CATEGORY_PERMISSION,
    CATEGORY_RATE_LIMITED,
    STATE_FRESH,
    BucketReservation,
    HealthCache,
    HealthCacheLockTimeoutError,
    ScopedCooldown,
    negative_seconds,
)
from verdict.prove_at_rest import (
    AdmittedRoute,
    FullProbeOutcome,
    ProbeExchange,
    probe_full,
    probe_liveness,
)

# ---------------------------------------------------------------------------
# Narrow input contract from unit 1's pure projection (fixture-testable).
# ---------------------------------------------------------------------------

# Status strings produced by unit 1. Only STALE/UNVERIFIED (and eligible
# half-open UNVERIFIED) are refreshable candidates; the rest are never probed.
STATUS_VERIFIED = "VERIFIED"
STATUS_STALE = "STALE"
STATUS_FAILED = "FAILED"
STATUS_UNAVAILABLE = "UNAVAILABLE"
STATUS_UNVERIFIED = "UNVERIFIED"
STATUS_INVENTORY_ONLY = "INVENTORY_ONLY"
STATUS_EXCLUDED = "EXCLUDED"

# Capacity classes (mirror of contracts.CapacityClass values; kept local so the
# coordinator reads the projection's plain strings without a hard dependency).
CAPACITY_FREE = "free"
CAPACITY_SUBSCRIPTION = "subscription"
CAPACITY_METERED = "metered"
CAPACITY_UNKNOWN = "unknown"
PREPAID_CAPACITY_CLASSES = frozenset({CAPACITY_FREE, CAPACITY_SUBSCRIPTION})
# Consent order for a manual plan: prepaid groups first, possible charges last.
CAPACITY_ORDER = (CAPACITY_FREE, CAPACITY_SUBSCRIPTION, CAPACITY_UNKNOWN, CAPACITY_METERED)


def capacity_group(capacity_class: str) -> str:
    """The consent group for a row's capacity; an unrecognised class is UNKNOWN."""
    value = capacity_class.lower()
    return value if value in CAPACITY_ORDER else CAPACITY_UNKNOWN


@runtime_checkable
class VerifiedRow(Protocol):
    """The minimal projection-row shape the coordinator consumes.

    Unit 1 emits richer rows; the coordinator reads only these fields. Any
    object (dataclass, namedtuple, or a small fixture) exposing them works.
    """

    route_id: str
    provider: str
    status: str
    capacity_class: str
    refreshable: bool
    refresh_reason: str | None
    last_success_at: datetime | None
    rank_hint: int | None


@dataclass(frozen=True)
class RowInput:
    """Concrete :class:`VerifiedRow` for callers/tests that want a value type."""

    route_id: str
    provider: str
    status: str
    capacity_class: str
    refreshable: bool = False
    refresh_reason: str | None = None
    last_success_at: datetime | None = None
    rank_hint: int | None = None
    pool: str | None = None
    capacity_evidence: str | None = None


# ---------------------------------------------------------------------------
# Configuration + limits
# ---------------------------------------------------------------------------

DEFAULT_MAX_ROUTES = 20
DEFAULT_MAX_REQUESTS = 40
DEFAULT_WALL_SECONDS = 120.0
DEFAULT_CONCURRENCY = 4

HARD_MAX_ROUTES = 50
HARD_MAX_REQUESTS = 100
HARD_MAX_WALL_SECONDS = 120.0
HARD_MAX_CONCURRENCY = 4

DEFAULT_PAGE_SIZE = 50
DEBOUNCE_SECONDS = 10.0
REQUESTS_PER_FULL_PROBE = 2
PER_CALL_TIMEOUT_CAP = 15.0

ENV_AUTO_REFRESH = "VERDICT_AUTO_REFRESH"
ENV_MAX_ROUTES = "VERDICT_REFRESH_MAX_ROUTES"
ENV_MAX_REQUESTS = "VERDICT_REFRESH_MAX_REQUESTS"
ENV_WALL_SECONDS = "VERDICT_REFRESH_WALL_SECONDS"
ENV_CONCURRENCY = "VERDICT_REFRESH_CONCURRENCY"
ENV_OUTPUT_TOKENS = "VERDICT_REFRESH_OUTPUT_TOKENS"
ENV_REQUEST_TIMEOUT_SECONDS = "VERDICT_REFRESH_REQUEST_TIMEOUT_SECONDS"
ENV_MAX_PER_PROVIDER = "VERDICT_REFRESH_MAX_PER_PROVIDER"
ENV_COOLDOWN_SECONDS = "VERDICT_REFRESH_COOLDOWN_SECONDS"

# Qualification bounds (BOD-297/S05): one request reserves this many output
# tokens, gets this long, and one provider may contribute at most this many
# routes per cycle (maintenance lane only; interactive has no per-provider
# cap); a negative scoped cooldown defaults to this duration.
DEFAULT_OUTPUT_TOKENS = 4096
DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
MAINTENANCE_MAX_PER_PROVIDER = 2
DEFAULT_COOLDOWN_SECONDS = 300.0

# Maintenance lane defaults: the bounded shared-owner cycle producers join.
MAINTENANCE_MAX_ROUTES = 4
MAINTENANCE_MAX_REQUESTS = 16
MAINTENANCE_WALL_SECONDS = 600.0
MAINTENANCE_CONCURRENCY = 4
MAINTENANCE_DEBOUNCE_SECONDS = 10.0
MAINTENANCE_OUTPUT_TOKENS = 4096

HARD_MAX_OUTPUT_TOKENS = 32_768
HARD_MAX_REQUEST_TIMEOUT_SECONDS = 120.0
HARD_MAX_COOLDOWN_SECONDS = 3600.0
# Only the maintenance lane may run longer than the interactive hard max.
HARD_MAX_WALL_SECONDS_MAINTENANCE = 600.0


class RefreshConfigError(ValueError):
    """Raised when refresh configuration is invalid (before any model call)."""


@dataclass(frozen=True)
class RefreshConfig:
    """Validated bounds for one refresh job.

    Defaults may be lowered or raised within the hard maxima. ``auto_refresh``
    gates automatic triggers only; an explicit manual plan/execute path builds
    its own config and does not consult ``VERDICT_AUTO_REFRESH``.
    """

    max_routes: int = DEFAULT_MAX_ROUTES
    max_requests: int = DEFAULT_MAX_REQUESTS
    wall_seconds: float = DEFAULT_WALL_SECONDS
    concurrency: int = DEFAULT_CONCURRENCY
    auto_refresh: bool = True
    page_size: int = DEFAULT_PAGE_SIZE
    debounce_seconds: float = DEBOUNCE_SECONDS
    output_tokens: int = DEFAULT_OUTPUT_TOKENS
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    max_per_provider: int | None = None
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    maintenance: bool = False

    def __post_init__(self) -> None:
        if not (1 <= self.max_routes <= HARD_MAX_ROUTES):
            raise RefreshConfigError(
                f"max_routes must be in 1..{HARD_MAX_ROUTES}, got {self.max_routes}"
            )
        if not (1 <= self.max_requests <= HARD_MAX_REQUESTS):
            raise RefreshConfigError(
                f"max_requests must be in 1..{HARD_MAX_REQUESTS}, got {self.max_requests}"
            )
        wall_hard_max = (
            HARD_MAX_WALL_SECONDS_MAINTENANCE if self.maintenance else HARD_MAX_WALL_SECONDS
        )
        if not (0 < self.wall_seconds <= wall_hard_max):
            raise RefreshConfigError(
                f"wall_seconds must be in (0, {wall_hard_max}], got {self.wall_seconds}"
            )
        if not (1 <= self.concurrency <= HARD_MAX_CONCURRENCY):
            raise RefreshConfigError(
                f"concurrency must be in 1..{HARD_MAX_CONCURRENCY}, got {self.concurrency}"
            )
        if self.page_size < 1:
            raise RefreshConfigError("page_size must be >= 1")
        if self.debounce_seconds < 0:
            raise RefreshConfigError("debounce_seconds must be >= 0")
        if not (1 <= self.output_tokens <= HARD_MAX_OUTPUT_TOKENS):
            raise RefreshConfigError(
                f"output_tokens must be in 1..{HARD_MAX_OUTPUT_TOKENS}, got {self.output_tokens}"
            )
        if not (0 < self.request_timeout_seconds <= HARD_MAX_REQUEST_TIMEOUT_SECONDS):
            raise RefreshConfigError(
                "request_timeout_seconds must be in "
                f"(0, {HARD_MAX_REQUEST_TIMEOUT_SECONDS}], got {self.request_timeout_seconds}"
            )
        if self.max_per_provider is not None and not (
            1 <= self.max_per_provider <= HARD_MAX_ROUTES
        ):
            raise RefreshConfigError(
                f"max_per_provider must be in 1..{HARD_MAX_ROUTES}, got {self.max_per_provider}"
            )
        if not (0 <= self.cooldown_seconds <= HARD_MAX_COOLDOWN_SECONDS):
            raise RefreshConfigError(
                f"cooldown_seconds must be in 0..{HARD_MAX_COOLDOWN_SECONDS}, "
                f"got {self.cooldown_seconds}"
            )


def _parse_int(env: Mapping[str, str], name: str, default: int, *, hard_max: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise RefreshConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if not (1 <= value <= hard_max):
        raise RefreshConfigError(f"{name} must be in 1..{hard_max}, got {value}")
    return value


def _parse_per_provider(
    env: Mapping[str, str], default: int | None, *, hard_max: int
) -> int | None:
    if not (env.get(ENV_MAX_PER_PROVIDER) or "").strip():
        return default
    return _parse_int(env, ENV_MAX_PER_PROVIDER, hard_max, hard_max=hard_max)


def _parse_float(env: Mapping[str, str], name: str, default: float, *, hard_max: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise RefreshConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not (0 < value <= hard_max):
        raise RefreshConfigError(f"{name} must be in (0, {hard_max}], got {value}")
    return value


def config_from_env(env: Mapping[str, str] | None = None) -> RefreshConfig:
    """Build and validate a :class:`RefreshConfig` from the environment.

    Invalid values raise :class:`RefreshConfigError` BEFORE any call is made.
    """
    source = env if env is not None else os.environ
    auto_raw = source.get(ENV_AUTO_REFRESH, "1").strip().lower()
    auto = auto_raw not in {"0", "false", "no", "off"}
    return RefreshConfig(
        max_routes=_parse_int(source, ENV_MAX_ROUTES, DEFAULT_MAX_ROUTES, hard_max=HARD_MAX_ROUTES),
        max_requests=_parse_int(
            source, ENV_MAX_REQUESTS, DEFAULT_MAX_REQUESTS, hard_max=HARD_MAX_REQUESTS
        ),
        wall_seconds=_parse_float(
            source, ENV_WALL_SECONDS, DEFAULT_WALL_SECONDS, hard_max=HARD_MAX_WALL_SECONDS
        ),
        concurrency=_parse_int(
            source, ENV_CONCURRENCY, DEFAULT_CONCURRENCY, hard_max=HARD_MAX_CONCURRENCY
        ),
        auto_refresh=auto,
        output_tokens=_parse_int(
            source, ENV_OUTPUT_TOKENS, DEFAULT_OUTPUT_TOKENS, hard_max=HARD_MAX_OUTPUT_TOKENS
        ),
        request_timeout_seconds=_parse_float(
            source,
            ENV_REQUEST_TIMEOUT_SECONDS,
            DEFAULT_REQUEST_TIMEOUT_SECONDS,
            hard_max=HARD_MAX_REQUEST_TIMEOUT_SECONDS,
        ),
        max_per_provider=_parse_per_provider(source, None, hard_max=HARD_MAX_ROUTES),
        cooldown_seconds=_parse_float(
            source,
            ENV_COOLDOWN_SECONDS,
            DEFAULT_COOLDOWN_SECONDS,
            hard_max=HARD_MAX_COOLDOWN_SECONDS,
        ),
    )


def maintenance_from_env(env: Mapping[str, str] | None = None) -> RefreshConfig:
    """Build the maintenance-lane :class:`RefreshConfig` from the environment.

    Same env knobs and hard-max guard style as :func:`config_from_env`, with
    the maintenance defaults (4 routes, 16 requests, 600 s wall, concurrency
    4, 10 s debounce) and the maintenance wall hard max. Invalid values raise
    :class:`RefreshConfigError` BEFORE any call is made.
    """
    source = env if env is not None else os.environ
    auto_raw = source.get(ENV_AUTO_REFRESH, "1").strip().lower()
    auto = auto_raw not in {"0", "false", "no", "off"}
    return RefreshConfig(
        max_routes=_parse_int(
            source, ENV_MAX_ROUTES, MAINTENANCE_MAX_ROUTES, hard_max=MAINTENANCE_MAX_ROUTES
        ),
        max_requests=_parse_int(
            source, ENV_MAX_REQUESTS, MAINTENANCE_MAX_REQUESTS, hard_max=MAINTENANCE_MAX_REQUESTS
        ),
        wall_seconds=_parse_float(
            source,
            ENV_WALL_SECONDS,
            MAINTENANCE_WALL_SECONDS,
            hard_max=HARD_MAX_WALL_SECONDS_MAINTENANCE,
        ),
        concurrency=_parse_int(
            source, ENV_CONCURRENCY, MAINTENANCE_CONCURRENCY, hard_max=HARD_MAX_CONCURRENCY
        ),
        auto_refresh=auto,
        debounce_seconds=MAINTENANCE_DEBOUNCE_SECONDS,
        output_tokens=_parse_int(
            source, ENV_OUTPUT_TOKENS, MAINTENANCE_OUTPUT_TOKENS, hard_max=MAINTENANCE_OUTPUT_TOKENS
        ),
        request_timeout_seconds=_parse_float(
            source,
            ENV_REQUEST_TIMEOUT_SECONDS,
            DEFAULT_REQUEST_TIMEOUT_SECONDS,
            hard_max=HARD_MAX_REQUEST_TIMEOUT_SECONDS,
        ),
        max_per_provider=_parse_per_provider(
            source, MAINTENANCE_MAX_PER_PROVIDER, hard_max=MAINTENANCE_MAX_PER_PROVIDER
        ),
        cooldown_seconds=_parse_float(
            source,
            ENV_COOLDOWN_SECONDS,
            DEFAULT_COOLDOWN_SECONDS,
            hard_max=HARD_MAX_COOLDOWN_SECONDS,
        ),
        maintenance=True,
    )


# ---------------------------------------------------------------------------
# Snapshot + outcome types
# ---------------------------------------------------------------------------


_GATEWAY_DERIVED_PREFIX = "gateway:"


@dataclass(frozen=True)
class RefreshSnapshot:
    """Everything the coordinator needs from a reloaded projection snapshot.

    ``rows`` are the projection rows (one per canonical route). ``now`` is the
    snapshot clock. ``generation`` is the legacy evidence-revision token:
    still readable, but it is NOT scope authority -- an own evidence update
    must not invalidate a running or debounced scope. ``scope`` is the stable
    configuration/profile/consent scope key (gateway endpoint, route profile,
    consent typing): debounce and join reuse bind to it, so a different
    gateway/profile never reuses another scope's outcomes, while an external
    epoch change (a different ``scope``) always does. ``gateway_origin`` is the
    CURRENT gateway endpoint (so a consented plan can refuse to run against a
    different endpoint than it was digest-bound to). The coordinator reads rows
    read-only; it never mutates the snapshot.
    """

    rows: tuple[RowInput, ...]
    generation: str = ""
    gateway_origin: str = ""
    scope: str = ""

    @property
    def effective_scope(self) -> str:
        """The scope debounce/join bind to; an unset scope derives from the gateway.

        Two snapshots for different gateways can therefore never match, even
        when a caller supplies no explicit scope.
        """
        if self.scope:
            return self.scope
        digest = hashlib.sha256(f"gateway_origin={self.gateway_origin}".encode()).hexdigest()
        return f"{_GATEWAY_DERIVED_PREFIX}{digest}"

    def by_id(self) -> dict[str, RowInput]:
        return {row.route_id: row for row in self.rows}


# Trigger kinds, in priority order used when several rows compete for the cap.
TRIGGER_EXPLICIT = "explicit"  # picker / selection supplied exact ids
CONSUMER_VERIFIED_VIEW = "verified_view"
CONSUMER_PICKER = "picker"
CONSUMER_SELECTION = "selection"
CONSUMER_CENSUS = "census"
CONSUMER_PROVE_AT_REST = "prove_at_rest"

# Outcome kinds.
OUTCOME_REUSED_FRESH = "reused_fresh"  # needed entries already fresh: zero calls, no wait
OUTCOME_AUTO_DISABLED = "auto_refresh_disabled"  # VERDICT_AUTO_REFRESH=0
OUTCOME_COMPLETED = "completed"  # job ran to completion within caps
OUTCOME_CAPPED = "capped"  # a cap fired; some rows left unrefreshed
OUTCOME_CANCELLED = "cancelled"  # shared cancel requested
OUTCOME_DEBOUNCED = "debounced"  # matching trigger within the debounce window
OUTCOME_JOINED = "joined"  # joined an in-flight job owned by another trigger
OUTCOME_LOCK_TIMEOUT = "lock_timeout"
OUTCOME_NOTHING_ELIGIBLE = "nothing_eligible"  # no refreshable prepaid candidate

# Per-route refresh reasons for rows that were NOT refreshed this job.
REASON_LOCK_TIMEOUT = "lock_timeout"
JOIN_POLL_CAP = 2401
REASON_ROUTE_CAP = "route_cap"
REASON_REQUEST_CAP = "request_cap"
REASON_WALL_CAP = "wall_cap"
REASON_BUCKET = "bucket"
REASON_JOINED_NOT_COVERED = "joined_job_not_covered"
REASON_PROVIDER_STOP = "provider_scope_stopped"
REASON_NOT_TESTED = "not_tested"
REASON_CANCELLED = "cancelled"
REASON_REUSED_FRESH = "reused_fresh"
REASON_AUTH_OUTAGE = "auth_outage"  # confirmed gateway-key outage (BOD-338 breaker)
REASON_PROBE_ERROR = "probe_error"  # the probe itself raised; nothing written


@dataclass(frozen=True)
class RouteOutcome:
    """What happened to one candidate route in this job."""

    route_id: str
    provider: str
    probed: bool
    verified: bool
    category: str | None = None
    http_status: int | None = None
    refresh_reason: str | None = None
    requests_made: int = 0
    alive: bool = False  # chat-only success, never coding-worker verification
    # Sanitized provider message (e.g. a guard_transport fake-200 marker), so a
    # consumer-side state machine can tell a fake-billing 402 apart from a
    # genuine payment-required rejection without re-deriving it.
    detail: str = ""


@dataclass(frozen=True)
class ProgressEvent:
    """One bounded progress tick fed to the consumer's UI thread.

    No worker mutates UI or cache directly; the coordinator emits these in
    monotonic ``sequence`` order so a consumer can render progress strictly
    BEFORE the final outcome.
    """

    sequence: int
    job_id: str
    probed: int
    total: int
    verified: int
    failed: int
    unavailable: int
    requests_made: int
    requests_reserved: int
    elapsed_seconds: float
    per_provider: Mapping[str, int]
    last_reason: str | None
    kind: str = "progress"  # "progress" | "final"
    alive: int = 0


@dataclass(frozen=True)
class RefreshOutcome:
    """The result a consumer renders AFTER the bounded job ends.

    ``outcome`` is one of the ``OUTCOME_*`` constants. ``route_outcomes`` maps
    canonical route id to its :class:`RouteOutcome`. ``complete`` is False when
    a cap/cancel/busy left candidates untested (the consumer must not treat a
    stale row as fresh). ``requests_made`` never exceeds the request cap.
    """

    outcome: str
    job_id: str
    consumer: str
    probed: int
    verified: int
    failed: int
    unavailable: int
    requests_made: int
    elapsed_seconds: float
    route_outcomes: Mapping[str, RouteOutcome]
    cap_reason: str | None = None
    complete: bool = True
    note: str | None = None
    alive: int = 0

    @property
    def made_calls(self) -> bool:
        return self.requests_made > 0


# ---------------------------------------------------------------------------
# Candidate selection (read-only; no selector.select)
# ---------------------------------------------------------------------------


def _is_refreshable(row: RowInput, *, authorized: bool = False) -> bool:
    """Is this row a candidate for a refresh job?

    Automatic triggers (``authorized`` False): prepaid FREE/SUBSCRIPTION only,
    STALE/UNVERIFIED only, and the row's own ``refreshable`` flag (from unit 1,
    which already applied the active entitlement/cooldown/identity/policy gate
    checks). Fresh (VERIFIED) rows never re-probe; METERED/UNKNOWN never
    auto-probe; FAILED/UNAVAILABLE/INVENTORY_ONLY/EXCLUDED are never candidates.

    A consented manual plan (``authorized`` True) is the digest-bound authority
    for its exact ids, so the prepaid-only capacity gate is lifted: METERED and
    UNKNOWN DO execute (chat-only liveness) under explicit consent. The status
    gate still applies. Rows marked ``requires_confirmation`` by unit 1 become
    candidates only after consent; blocked/not_refreshable rows never do.
    """
    if row.status not in {STATUS_STALE, STATUS_UNVERIFIED}:
        return False
    if row.refresh_reason in {"blocked", "not_refreshable"}:
        return False
    if authorized and row.refresh_reason == "requires_confirmation":
        return True
    if not authorized and row.capacity_class not in PREPAID_CAPACITY_CLASSES:
        return False
    return bool(row.refreshable)


def _priority(row: RowInput) -> int:
    """Lower sorts first. Priority bands per design section 5.

    0: previously validated success now stale (STALE with a last_success_at)
    1: half-open negatives surfaced as UNVERIFIED with a success history
    2: never-verified admitted routes (UNVERIFIED, no success history)
    """
    if row.status == STATUS_STALE:
        return 0
    if row.last_success_at is not None:
        return 1
    return 2


def _rank_hint(row: RowInput) -> tuple[int, str]:
    """Canonical ladder rank hint; unknown rank (None) sorts last, then route id."""
    hint = row.rank_hint
    return (hint if hint is not None else 1_000_000_000, row.route_id)


def order_candidates(rows: Sequence[RowInput]) -> list[RowInput]:
    """The coordinator's probe order: priority band, then round-robin by provider.

    Within a band, providers take turns and each provider's routes run in rank
    order with the route id as the stable tie-break (unknown rank last). This is
    the single definition of probe order: ``select_candidates`` uses it to pick
    what runs, and the manual plan uses it to print routes in the order they
    will actually be probed. It only orders; it never adds or drops a row.
    """
    banded: dict[int, list[RowInput]] = {}
    for row in rows:
        banded.setdefault(_priority(row), []).append(row)
    ordered: list[RowInput] = []
    for band in sorted(banded):
        ordered.extend(_round_robin_by_provider(banded[band]))
    return ordered


def select_candidates(
    snapshot: RefreshSnapshot,
    *,
    needed_ids: Sequence[str],
    explicit: bool,
    config: RefreshConfig,
    authorized: bool = False,
) -> list[RowInput]:
    """Ordered, capped candidate list. Only supplied ids may enter the plan.

    Priority: explicit consumer ids (picker/selection) first, then previously
    validated success now stale, then half-open negatives, then never-verified
    admitted routes in canonical ladder rank order. Within each priority band,
    round-robin by provider with a stable route tie-break and unknown rank last.
    Inventory/capacity alone never makes a route eligible.

    ``authorized`` marks a consented manual plan, which lifts the prepaid-only
    capacity gate for its exact ids (METERED/UNKNOWN are then eligible).
    """
    by_id = snapshot.by_id()
    wanted = [by_id[rid] for rid in dict.fromkeys(needed_ids) if rid in by_id]
    candidates = [row for row in wanted if _is_refreshable(row, authorized=authorized)]
    # One probe per alias family: agy/x and antigravity/x reach one backend
    # model on one credential, so probing both mints two independent proofs of
    # the same capability. Keep the highest-priority member per family; effort
    # variants stay distinct -- a no-think proof never qualifies another effort.
    return shape_candidates(candidates, config)[: config.max_routes]


def shape_candidates(candidates: list[RowInput], config: RefreshConfig) -> list[RowInput]:
    """Collapse alias families, put routes in probe order, apply the fairness cap.

    The one definition of which of these routes the coordinator probes, and in
    what order. It does NOT apply the route cap: ``select_candidates`` slices to
    ``max_routes`` after this, and the manual plan slices by capacity group
    first and then calls this, so a plan lists exactly what execution probes.
    Nothing is back-filled when a slot is freed by collapsing an alias family.
    """
    # One probe per alias family: agy/x and antigravity/x reach one backend
    # model on one credential, so probing both mints two independent proofs of
    # the same capability. Keep the highest-priority member per family; effort
    # variants stay distinct -- a no-think proof never qualifies another effort.
    ordered = order_candidates(_one_per_alias_family(candidates))
    # Fairness cap: one provider may contribute at most ``max_per_provider``
    # routes per cycle, so a large single-provider pool cannot crowd out the
    # rest of the plan before the route cap is even reached.
    if config.max_per_provider is None:
        return ordered
    per_provider: dict[str, int] = {}
    fair: list[RowInput] = []
    for row in ordered:
        key = row.provider.strip().lower()
        taken = per_provider.get(key, 0)
        if taken >= config.max_per_provider:
            continue
        per_provider[key] = taken + 1
        fair.append(row)
    return fair


def _one_per_alias_family(candidates: list[RowInput]) -> list[RowInput]:
    """Keep one representative per canonical route (alias family).

    Alias prefixes (agy/antigravity, af/api-airforce, ...) reach the same
    backend model on one credential, so one member's probe covers the family.
    Effort variants and ``no-think/`` wrappers keep distinct canonical ids and
    are never collapsed onto each other.
    """
    kept: dict[str, RowInput] = {}
    for row in sorted(candidates, key=lambda r: (_priority(r), _rank_hint(r))):
        kept.setdefault(canonical_route(row.route_id), row)
    return list(kept.values())


def _round_robin_by_provider(rows: Sequence[RowInput]) -> list[RowInput]:
    """Spread rows across providers; stable rank/route tie-break within each."""
    groups: dict[str, list[RowInput]] = {}
    for row in sorted(rows, key=_rank_hint):
        groups.setdefault(row.provider, []).append(row)
    queues = list(groups.values())
    if not queues:
        return []
    depth = max(len(q) for q in queues)
    out: list[RowInput] = []
    for i in range(depth):
        for q in queues:
            if i < len(q):
                out.append(q[i])
    return out


# ---------------------------------------------------------------------------
# Single-flight job lock + in-progress marker (cross-process)
# ---------------------------------------------------------------------------


class _JobLock:
    """A nonblocking cross-process exclusive lock beside the health-cache.

    ``acquire`` returns True when this process owns the job, False when another
    live owner holds it (the caller then JOINs via the marker). The lock file
    stays open for the whole job; closing it (or process death) releases it so
    a stale marker with no live lock is safely discarded.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None

    def live(self) -> bool:
        """True when some process currently holds the lock (we probe non-blockingly)."""
        if self._handle is not None:
            return True
        if not self.path.exists():
            return False
        probe = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True  # someone else holds it
        else:
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            return False
        finally:
            probe.close()


@dataclass
class _Marker:
    """Atomic in-progress / result marker. Holds no credentials."""

    path: Path

    def write(self, payload: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def read(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


def _provider_token_key(row: RowInput) -> str:
    return row.provider if not row.pool else f"{row.provider}/{row.pool}"


def _admitted_route(row: RowInput) -> AdmittedRoute:
    # AdmittedRoute accepts all four capacity classes; pass the row's real
    # class through so a consented METERED/UNKNOWN liveness probe keeps its
    # true capacity (it is never silently reclassified as FREE).
    return AdmittedRoute(
        route_id=row.route_id,
        provider=row.provider,
        capacity=row.capacity_class,
        pool=row.pool,
        capacity_evidence=row.capacity_evidence,
    )


def _probe_requests_for(row: RowInput) -> int:
    """Request budget for one route's probe.

    Prepaid FREE/SUBSCRIPTION run the full chat+tool probe (2 requests).
    A consented METERED/UNKNOWN route runs a chat-only liveness probe (1
    request): it is never auto-probed, and even under consent it must not burn
    the second (tool) request.
    """
    return 1 if row.capacity_class not in PREPAID_CAPACITY_CLASSES else REQUESTS_PER_FULL_PROBE


def _lanes(row: RowInput) -> frozenset[str]:
    """Concurrency lanes a probe of ``row`` occupies (BOD-297/S05-D).

    One probe per credential pool and per provider at a time: the pool lane
    keeps two aliases of one quota from overlapping, and the provider lane
    makes a provider stop visible before the next same-provider probe is
    admitted. An empty set means the pool is unknown (UNKNOWN capacity, or a
    bare route id with no pool): that probe runs alone.
    """
    if capacity_group(row.capacity_class) == CAPACITY_UNKNOWN or (
        not row.pool and "/" not in row.route_id
    ):
        return frozenset()
    pool = row.pool or pool_of(row.route_id)
    return frozenset({f"pool:{pool.lower()}", f"provider:{row.provider.strip().lower()}"})


@dataclass(frozen=True)
class _InFlight:
    """One dispatched probe: its row, bucket reservation, reserved requests, lanes, and observed time."""

    row: RowInput
    reservation: BucketReservation
    requests: int
    lanes: frozenset[str]
    observed_at: datetime


class _Scopes:
    """Tracks per-provider scope stops for the cycle."""

    def __init__(self) -> None:
        self._stopped: dict[str, str] = {}
        self._stopped_routes: dict[str, str] = {}

    def provider_stopped(self, provider: str) -> str | None:
        return self._stopped.get(provider)

    def route_stopped(self, route_id: str) -> str | None:
        return self._stopped_routes.get(route_id)

    def stop_provider(self, provider: str, category: str) -> None:
        self._stopped.setdefault(provider, category)

    def stop_route(self, route_id: str, category: str) -> None:
        self._stopped_routes.setdefault(route_id, category)


# Categories that stop a whole provider scope for the cycle.
_PROVIDER_STOP_CATEGORIES = frozenset(
    {CATEGORY_AUTH, CATEGORY_PAYMENT, CATEGORY_PERMISSION, CATEGORY_RATE_LIMITED}
)


def _marker_scope_matches(payload: Mapping[str, Any], scope: str) -> bool:
    """True when a marker belongs to ``scope``.

    A marker with no scope key predates scope binding. It carries no foreign-scope
    evidence, so it matches only a caller whose scope was derived from the gateway
    (no explicit scope); an explicit configuration/profile/consent scope never
    adopts it.
    """
    marker_scope = str(payload.get("scope") or "")
    if marker_scope:
        return marker_scope == scope
    return scope.startswith(_GATEWAY_DERIVED_PREFIX)


@dataclass
class RefreshCoordinator:
    """The single owner that runs one bounded full-probe job.

    All I/O is injected so tests drive it deterministically: the health-cache
    (and its directory), a timeout-respecting ``transport``, a ``clock`` and
    ``monotonic`` source, and the lock/marker paths (defaulting beside the
    cache). ``refresh_for_consumer`` is the single public entry point.

    ``auth_gate`` (BOD-338 breaker, optional) is called with ``(route_id,
    http_status, remaining_requests)`` ONLY for a 401/403 outcome, BEFORE
    any write. ``remaining_requests`` is THIS job's own
    ``config.max_requests - requests_made`` (after the triggering probe's
    own spend), so the gate checks the coordinator's real budget directly
    instead of a separate counter that can drift from it (review finding
    19, 2026-10-19: the gate tested ``Prober.stats.requests``, which stays
    0 for the whole job until ``_run_chat_phase`` adds the coordinator's
    ``requests_made`` back AFTER the job returns -- so the gate always saw
    budget as free and spent a live check the coordinator's own cap had
    already used up).

    Returns ``(result, requests_spent)``: ``requests_spent`` is how many
    real HTTP calls the gate itself made confirming this outcome (0 when it
    reused a memoized result or never called out), so the coordinator can
    fold the gate's own spend into this job's ``requests_made`` (review
    finding 18b, 2026-10-19). ``result`` is one of three values:

    - ``True``: a CONFIRMED gateway-key outage. The route's auth failure is
      NOT written (``REASON_AUTH_OUTAGE``, no poison) and the job stops with
      ``stats.auth_outage`` True, matching ``prove_at_rest.Prober``'s
      existing buffer-then-confirm behaviour.
    - ``False`` (including the default ``None`` hook, which always returns
      False): a genuine per-route/provider auth failure, written as today.
    - ``None``: the gate could not run its confirmation at all
      (``remaining_requests < 1``, or its own wall budget is exhausted,
      review finding 18a). The route's auth failure is still NOT written --
      an unconfirmed 401/403 must never poison the cache -- but the job
      stops for the REAL reason (``REASON_REQUEST_CAP``/``REASON_WALL_CAP``),
      not a reported outage nobody actually checked.
    """

    cache: HealthCache
    transport: Callable[[str, str, float], ProbeExchange] | None = None
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    monotonic: Callable[[], float] = field(default=time.monotonic)
    sleep: Callable[[float], None] = field(default=time.sleep)
    lock_path: Path | None = None
    marker_path: Path | None = None
    auth_gate: Callable[[str, int | None, int], tuple[bool | None, int]] | None = None
    _seq: int = field(default=0, init=False, repr=False)

    def _paths(self) -> tuple[Path, Path]:
        base = self.cache.path.parent
        lock = self.lock_path or (base / "verified-refresh.lock")
        marker = self.marker_path or (base / "verified-refresh.json")
        return lock, marker

    def _cancel_path(self, job_id: str) -> Path:
        """Cancellation is bound to one published job, never a later owner."""
        _, marker = self._paths()
        key = hashlib.sha256(job_id.encode()).hexdigest()
        return marker.with_suffix(marker.suffix + f".{key}.cancel")

    def _request_shared_cancel(self, job_id: str) -> None:
        path = self._cancel_path(job_id)
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def _shared_cancel_requested(self, job_id: str) -> bool:
        return self._cancel_path(job_id).exists()

    def _clear_shared_cancel(self, job_id: str) -> None:
        with contextlib.suppress(OSError):
            self._cancel_path(job_id).unlink()

    # -- public entry point ------------------------------------------------

    def refresh_for_consumer(
        self,
        snapshot: RefreshSnapshot,
        *,
        consumer: str,
        needed_ids: Sequence[str],
        config: RefreshConfig,
        explicit: bool = False,
        authorized: bool = False,
        on_progress: Callable[[ProgressEvent], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        job_id: str | None = None,
    ) -> RefreshOutcome:
        """Refresh the needed stale/unverified rows, waiting for the job.

        Returns a :class:`RefreshOutcome` only after the bounded job ends.
        ``explicit`` marks picker/selection triggers whose ids are top priority
        (still an AUTOMATIC trigger, governed by ``auto_refresh`` and the
        prepaid-only rule). ``authorized`` marks a separately typed consented
        manual plan (``models.refresh.execute``): it is NOT an automatic
        trigger, so ``VERDICT_AUTO_REFRESH`` does not gate it, and it lifts the
        prepaid-only rule so its exact METERED/UNKNOWN ids run a chat-only
        liveness probe. ``cancel`` lets the consumer request shared
        cancellation. ``on_progress`` receives bounded progress ticks in
        monotonic order BEFORE the final result. Fresh-only needed entries
        bypass the lock/join entirely.
        """
        cancel = cancel or (lambda: False)
        by_id = snapshot.by_id()
        wanted = [by_id[rid] for rid in dict.fromkeys(needed_ids) if rid in by_id]

        # BOD-297 durable screening cursor: which refreshable rows of this
        # snapshot make up the fleet this cycle should cover. Prove-at-rest
        # manages its own fleet rotation through cache.cursor and pre-filters
        # its rows, so it opts out of the shared cursor.
        fleet: set[str] | None = None
        if consumer != CONSUMER_PROVE_AT_REST:
            fleet = {row.route_id for row in snapshot.rows if _is_refreshable(row)}

        # Disabled auto-refresh governs EVERY automatic trigger -- verified-view
        # open, picker preview/apply and selection-before-dispatch are all
        # automatic even though picker/selection are ``explicit``. Only a
        # separately typed consented manual plan (``authorized``) runs while
        # auto-refresh is disabled. ``explicit`` alone never bypasses the gate.
        if not config.auto_refresh and not authorized:
            return self._empty(
                OUTCOME_AUTO_DISABLED, consumer, job_id or "disabled", wanted, REASON_NOT_TESTED
            )

        # The full eligible set (uncapped) lets us label rows cut by the route
        # cap with ``route_cap`` even though they never enter the probed plan.
        all_eligible = select_candidates(
            snapshot,
            needed_ids=needed_ids,
            explicit=explicit,
            config=replace(config, max_routes=HARD_MAX_ROUTES),
            authorized=authorized,
        )
        candidates_pre_cap = all_eligible[: config.max_routes]
        cut_by_route_cap = all_eligible[config.max_routes :]

        # Fresh-only bypass, checked BEFORE the lock/join: if no needed entry is
        # a refreshable candidate, return immediately with zero calls, no wait.
        if not candidates_pre_cap:
            return self._empty(
                OUTCOME_REUSED_FRESH if wanted else OUTCOME_NOTHING_ELIGIBLE,
                consumer,
                job_id or "fresh",
                wanted,
                None,
            )

        lock_path, marker_path = self._paths()
        lock = _JobLock(lock_path)
        marker = _Marker(marker_path)

        # Debounce: a matching page/id trigger completed within the window
        # returns the prior result with a debounce note (no calls). Checked
        # BEFORE the cursor filter so a re-trigger of ids already screened by
        # a sibling job still reuses the prior result. Picker/selection still
        # perform their exact fresh checks above.
        prior = marker.read()
        if prior is not None and self._debounce_match(
            prior, candidates_pre_cap, config, lock, scope=snapshot.effective_scope
        ):
            return self._from_marker(prior, consumer, OUTCOME_DEBOUNCED, note="debounced")

        # BOD-297 cursor fairness: routes already screened this cycle by this
        # or another coordinator consumer are not re-screened; the next job
        # continues the backlog instead of re-probing the head. Filter the
        # wanted ids before the route cap so the cap spends budget on
        # unscreened routes. Prove-at-rest manages its own fleet rotation
        # through cache.cursor and pre-filters its rows, so it opts out here.
        candidates = candidates_pre_cap
        if consumer != CONSUMER_PROVE_AT_REST:
            fleet = {row.route_id for row in snapshot.rows if _is_refreshable(row)}
            screening = self.cache.cursor.get("screening") or {}
            if screening.get("cycle_open"):
                screened_ids = set(screening.get("probed_ids") or [])
                if screened_ids:
                    wanted = [row for row in wanted if row.route_id not in screened_ids]
                    all_eligible = select_candidates(
                        snapshot,
                        needed_ids=[row.route_id for row in wanted],
                        explicit=explicit,
                        config=replace(config, max_routes=HARD_MAX_ROUTES),
                        authorized=authorized,
                    )
                    candidates = all_eligible[: config.max_routes]
                    cut_by_route_cap = all_eligible[config.max_routes :]
                    if not candidates:
                        return self._empty(
                            OUTCOME_REUSED_FRESH if wanted else OUTCOME_NOTHING_ELIGIBLE,
                            consumer,
                            job_id or "cursor-filtered",
                            wanted,
                            None,
                        )
        # Fresh-evidence reuse is bound to the stable scope: evidence a
        # different scope produced is never reused (scope isolation), so a
        # job under another gateway/profile/consent always re-probes. With
        # a matching scope (or no prior marker), a row whose shared-cache
        # entry is already fresh is skipped entirely -- zero calls, no wait.
        reuse_fresh = True
        if prior is not None:
            marker_scope = str(prior.get("scope") or "")
            if marker_scope and marker_scope != snapshot.effective_scope:
                reuse_fresh = False
        if (
            reuse_fresh
            and wanted
            and all(
                self.cache.lookup(row.route_id, self.clock()).state == STATE_FRESH for row in wanted
            )
        ):
            return self._empty(OUTCOME_REUSED_FRESH, consumer, job_id or "fresh", wanted, None)
        if lock.acquire():
            try:
                return self._run_owned_job(
                    candidates,
                    cut_by_route_cap=cut_by_route_cap,
                    consumer=consumer,
                    config=config,
                    marker=marker,
                    on_progress=on_progress,
                    cancel=cancel,
                    job_id=job_id or self._new_job_id(),
                    scope=snapshot.effective_scope,
                    reuse_fresh=reuse_fresh,
                    fleet=fleet,
                )
            finally:
                lock.release()
        else:
            return self._join_and_wait(
                candidates,
                consumer=consumer,
                config=config,
                marker=marker,
                lock=lock,
                on_progress=on_progress,
                cancel=cancel,
                scope=snapshot.effective_scope,
            )

    # -- owned job ---------------------------------------------------------

    def _run_owned_job(
        self,
        candidates: list[RowInput],
        *,
        cut_by_route_cap: Sequence[RowInput] = (),
        consumer: str,
        config: RefreshConfig,
        marker: _Marker,
        on_progress: Callable[[ProgressEvent], None] | None,
        cancel: Callable[[], bool],
        job_id: str,
        scope: str = "",
        reuse_fresh: bool = True,
        fleet: set[str] | None = None,
    ) -> RefreshOutcome:
        started = self.monotonic()
        deadline = started + config.wall_seconds
        total = len(candidates)
        outcomes: dict[str, RouteOutcome] = {}
        scopes = _Scopes()
        requests_made = 0
        verified = alive = failed = unavailable = probed = 0
        per_provider: dict[str, int] = {}
        cap_reason: str | None = None
        cancelled = False
        self._seq = 0
        self._attempts: dict[str, str] = {}

        timeout_cap = min(PER_CALL_TIMEOUT_CAP, config.request_timeout_seconds, config.wall_seconds)

        # Fresh job: drop any stale shared-cancel flag so a prior cycle's Esc
        # does not pre-cancel this one. The owner cancels when its local cancel
        # fires OR a joined consumer raises the shared flag (design s5:131).
        self._clear_shared_cancel(job_id)
        local_cancel = cancel

        def combined_cancel() -> bool:
            return local_cancel() or self._shared_cancel_requested(job_id)

        cancel = combined_cancel

        self._write_marker(
            marker,
            job_id,
            consumer,
            candidates,
            started,
            deadline,
            outcomes,
            running=True,
            scope=scope,
        )

        # BOD-297/S05-D: up to ``config.concurrency`` probes run at once, at
        # most one per credential pool or provider (a provider stop seen on one
        # probe is applied before the next same-provider probe is admitted), and
        # a route with no known pool runs alone. Only the probes themselves run
        # on worker threads: admission (cancel, deadline, request cap, scope
        # stops, bucket reservation), the auth gate and every cache write stay
        # on this thread, so they are serialized without extra locks.
        pending = list(candidates)
        order = {row.route_id: index for index, row in enumerate(candidates)}
        inflight: dict[Future[FullProbeOutcome], _InFlight] = {}
        admitting = True
        # Set once a sibling confirms a gateway-key outage, so a probe already
        # in flight stops before its next dispatch (its tool call).
        outage = threading.Event()

        def probe_cancel() -> bool:
            return outage.is_set() or cancel()

        def busy_lanes() -> set[str]:
            return {lane for job in inflight.values() for lane in job.lanes}

        def admit() -> None:
            nonlocal admitting, cancelled, cap_reason
            for row in list(pending):
                if len(inflight) >= config.concurrency:
                    return
                if any(not job.lanes for job in inflight.values()):
                    return  # an exclusive (unknown-pool) probe is running
                if cancel():
                    cancelled = True
                    admitting = False
                    return
                if deadline - self.monotonic() <= 0:
                    cap_reason = REASON_WALL_CAP
                    admitting = False
                    return
                probe_requests = _probe_requests_for(row)
                reserved = sum(job.requests for job in inflight.values())
                if requests_made + reserved + probe_requests > config.max_requests:
                    if not inflight:
                        cap_reason = REASON_REQUEST_CAP
                        admitting = False
                    # Otherwise wait: an in-flight probe may hand back unused spend.
                    return
                stop = scopes.provider_stopped(row.provider)
                if stop is not None:
                    pending.remove(row)
                    outcomes[row.route_id] = RouteOutcome(
                        row.route_id,
                        row.provider,
                        False,
                        False,
                        category=stop,
                        refresh_reason=REASON_PROVIDER_STOP,
                    )
                    continue
                if scopes.route_stopped(row.route_id) is not None:
                    pending.remove(row)
                    outcomes[row.route_id] = RouteOutcome(
                        row.route_id,
                        row.provider,
                        False,
                        False,
                        refresh_reason=REASON_PROVIDER_STOP,
                    )
                    continue
                lanes = _lanes(row)
                if not lanes and inflight:
                    return  # an unknown-pool route waits until it can run alone
                if lanes & busy_lanes():
                    continue  # its pool/provider lane is busy; try the next row
                # Reuse fresh observed liveness instead of re-checking it: a
                # sibling producer may have proven this route after the
                # snapshot was taken, so skip the probe and keep its bucket
                # token unspent. Only a FRESH entry (healthy and inside the
                # evidence window) is reused; stale and half-open rows are
                # still re-probed by this job. Reuse is scope-bound: when a
                # different stable scope produced the shared evidence (see
                # refresh_for_consumer), this job re-probes instead of
                # adopting another scope's proof.
                if reuse_fresh:
                    lookup = self.cache.lookup(row.route_id, self.clock())
                    if lookup.entry is not None and lookup.state == STATE_FRESH:
                        pending.remove(row)
                        outcomes[row.route_id] = RouteOutcome(
                            row.route_id,
                            row.provider,
                            False,
                            False,
                            refresh_reason=REASON_REUSED_FRESH,
                        )
                        continue
                # Per-provider token bucket: reserve the whole probe up front
                # and PERSIST the reservation under the shared lock before
                # dispatch, so a following same-provider route (and the next
                # merge_and_save disk reload) sees the spend. An in-memory
                # consume was dropped by the reload, letting 8 routes each see
                # a full bucket (review finding).
                try:
                    reservation = self.cache.reserve_bucket(
                        row.provider,
                        self.clock(),
                        pool=row.pool,
                        amount=probe_requests,
                        deadline=deadline,
                        monotonic=self.monotonic,
                        sleep=self.sleep,
                    )
                except HealthCacheLockTimeoutError:
                    cap_reason = REASON_LOCK_TIMEOUT
                    admitting = False
                    return
                pending.remove(row)
                if not reservation:
                    outcomes[row.route_id] = RouteOutcome(
                        row.route_id, row.provider, False, False, refresh_reason=REASON_BUCKET
                    )
                    continue
                per_call_timeout = min(timeout_cap, max(0.001, deadline - self.monotonic()))
                # Durable attempt state: while the probe is on the wire the
                # attempt is MAYBE_SENT, persisted before dispatch so a crash
                # or a sibling process sees it (BOD-297 fenced accounting).
                # Written before submit so the worker cannot observe the
                # marker before the attempt is recorded.
                self._attempts[row.route_id] = "maybe_sent"
                self._write_marker(
                    marker,
                    job_id,
                    consumer,
                    candidates,
                    started,
                    deadline,
                    outcomes,
                    running=True,
                    scope=scope,
                    attempts=self._attempts,
                )
                observed_at = self.clock()
                future = executor.submit(
                    self._probe_one, row, per_call_timeout, deadline=deadline, cancel=probe_cancel
                )
                inflight[future] = _InFlight(
                    row, reservation, probe_requests, lanes, observed_at=observed_at
                )

        with ThreadPoolExecutor(max_workers=config.concurrency) as executor:
            while True:
                if admitting:
                    admit()
                if not inflight:
                    break
                done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda f: order[inflight[f].row.route_id]):
                    job = inflight.pop(future)
                    row, reservation, probe_requests = job.row, job.reservation, job.requests
                    try:
                        outcome = future.result()
                    except Exception:
                        # The probe raised (a transport or probe bug). How many
                        # calls it sent is unknown, so the whole reservation is
                        # counted as sent and kept (no refund), and nothing is
                        # written for the route: no proof, no negative.
                        requests_made += probe_requests
                        outcomes[row.route_id] = RouteOutcome(
                            row.route_id,
                            row.provider,
                            False,
                            False,
                            category=REASON_PROBE_ERROR,
                            refresh_reason=REASON_PROBE_ERROR,
                            requests_made=probe_requests,
                        )
                        continue
                    requests_made += outcome.requests_made
                    if cap_reason == REASON_AUTH_OUTAGE:
                        # A sibling confirmed a gateway-key outage while this
                        # probe was in flight: its result is not trusted, so
                        # nothing is written for it, whatever its category.
                        outcomes[row.route_id] = RouteOutcome(
                            row.route_id,
                            row.provider,
                            False,
                            False,
                            category=outcome.category,
                            http_status=outcome.http_status,
                            refresh_reason=REASON_AUTH_OUTAGE,
                            requests_made=outcome.requests_made,
                        )
                        continue
                    try:
                        # Release only unused spend before persisting the proof.
                        if outcome.requests_made < probe_requests and self.monotonic() < deadline:
                            self.cache.release_bucket(
                                reservation,
                                probe_requests - outcome.requests_made,
                                deadline=deadline,
                                monotonic=self.monotonic,
                                sleep=self.sleep,
                            )
                        # BOD-338 breaker: confirm a 401/403 failure is a real
                        # per-route/provider rejection, not a broken gateway
                        # key, BEFORE any write (matches
                        # Prober._buffer_auth_failure's own (401, 403) check,
                        # not just CATEGORY_AUTH -- a 403 classifies as
                        # CATEGORY_PERMISSION, not CATEGORY_AUTH). True stops
                        # admission as a CONFIRMED outage; None means the gate
                        # itself could not run its own confirmation within
                        # budget -- the failure is still never written, but the
                        # job must report the REAL cap that stopped it
                        # (request/wall), never an outage nobody actually
                        # checked. False means a genuine per-route failure:
                        # written as today. Probes already in flight still
                        # finish and pass through this same gate.
                        gate_result: bool | None = False
                        if (
                            not outcome.no_write
                            and outcome.http_status in (401, 403)
                            and self.auth_gate is not None
                        ):
                            remaining_requests = (
                                config.max_requests
                                - requests_made
                                - sum(other.requests for other in inflight.values())
                            )
                            gate_result, gate_requests = self.auth_gate(
                                row.route_id, outcome.http_status, remaining_requests
                            )
                            requests_made += gate_requests
                        if gate_result is not False:
                            outcomes[row.route_id] = RouteOutcome(
                                row.route_id,
                                row.provider,
                                False,
                                False,
                                category=outcome.category,
                                http_status=outcome.http_status,
                                refresh_reason=(
                                    REASON_AUTH_OUTAGE if gate_result else REASON_NOT_TESTED
                                ),
                                requests_made=outcome.requests_made,
                            )
                            if gate_result:
                                outage.set()
                            if cap_reason is None:
                                cap_reason = (
                                    REASON_AUTH_OUTAGE
                                    if gate_result
                                    else (
                                        REASON_WALL_CAP
                                        if self.monotonic() >= deadline
                                        else REASON_REQUEST_CAP
                                    )
                                )
                            admitting = False
                            continue
                        route_out = self._persist_and_classify(
                            row, outcome, scopes, deadline=deadline, observed_at=job.observed_at
                        )
                    except HealthCacheLockTimeoutError:
                        cap_reason = cap_reason or (
                            REASON_WALL_CAP if self.monotonic() >= deadline else REASON_LOCK_TIMEOUT
                        )
                        admitting = False
                        continue

                    if outcome.no_write_reason == "deadline":
                        cap_reason = REASON_WALL_CAP
                        admitting = False
                    outcomes[row.route_id] = route_out
                    # Durable attempt state: the finished attempt is SETTLED.
                    self._attempts[row.route_id] = "settled"
                    self._write_marker(
                        marker,
                        job_id,
                        consumer,
                        candidates,
                        started,
                        deadline,
                        outcomes,
                        running=True,
                        scope=scope,
                        attempts=self._attempts,
                    )
                    if route_out.probed:
                        probed += 1
                        per_provider[row.provider] = per_provider.get(row.provider, 0) + 1
                        if route_out.verified:
                            verified += 1
                        elif route_out.alive:
                            alive += 1
                        elif route_out.category in _PROVIDER_STOP_CATEGORIES or (
                            route_out.http_status in {401, 402, 403, 429}
                        ):
                            unavailable += 1
                        else:
                            failed += 1
                    elif outcome.no_write_reason in {"cancelled"}:
                        cancelled = True
                        admitting = False

                    self._emit(
                        on_progress,
                        job_id,
                        probed,
                        total,
                        verified,
                        failed,
                        unavailable,
                        requests_made,
                        requests_made + sum(other.requests for other in inflight.values()),
                        started,
                        per_provider,
                        route_out.category,
                        alive=alive,
                    )
                    self._write_marker(
                        marker,
                        job_id,
                        consumer,
                        candidates,
                        started,
                        deadline,
                        outcomes,
                        running=True,
                        scope=scope,
                    )

        # Mark in-plan rows never reached by a cap/cancel.
        for row in candidates:
            if row.route_id not in outcomes:
                reason = cap_reason or (REASON_CANCELLED if cancelled else REASON_ROUTE_CAP)
                outcomes[row.route_id] = RouteOutcome(
                    row.route_id, row.provider, False, False, refresh_reason=reason
                )
        # Eligible rows cut by the route cap are reported but never probed.
        for row in cut_by_route_cap:
            if row.route_id not in outcomes:
                outcomes[row.route_id] = RouteOutcome(
                    row.route_id, row.provider, False, False, refresh_reason=REASON_ROUTE_CAP
                )

        elapsed = self.monotonic() - started
        route_capped = bool(cut_by_route_cap)
        if cancelled:
            result_kind = OUTCOME_CANCELLED
        elif cap_reason == REASON_LOCK_TIMEOUT:
            result_kind = OUTCOME_LOCK_TIMEOUT
        elif cap_reason is not None:
            result_kind = OUTCOME_CAPPED
        elif route_capped:
            result_kind = OUTCOME_CAPPED
            cap_reason = REASON_ROUTE_CAP
        elif any(o.refresh_reason == REASON_BUCKET for o in outcomes.values()):
            # A real bucket denial (no token to spend) caps the job. A
            # provider/route stop (REASON_PROVIDER_STOP) is a per-route
            # outcome only -- every candidate was still probed or correctly
            # skipped because a sibling already stopped that scope, so it
            # never demotes an otherwise-complete job to "capped".
            result_kind = OUTCOME_CAPPED
            cap_reason = cap_reason or REASON_BUCKET
        else:
            result_kind = OUTCOME_COMPLETED
        complete = result_kind == OUTCOME_COMPLETED

        outcome_obj = RefreshOutcome(
            outcome=result_kind,
            job_id=job_id,
            consumer=consumer,
            probed=probed,
            verified=verified,
            failed=failed,
            unavailable=unavailable,
            alive=alive,
            requests_made=requests_made,
            elapsed_seconds=elapsed,
            route_outcomes=outcomes,
            cap_reason=cap_reason,
            complete=complete,
        )
        self._write_marker(
            marker,
            job_id,
            consumer,
            candidates,
            started,
            deadline,
            outcomes,
            running=False,
            finished_at=self._wall_now(),
            result=result_kind,
            scope=scope,
            attempts=self._attempts,
        )
        self._emit_final(
            on_progress,
            job_id,
            probed,
            total,
            verified,
            failed,
            unavailable,
            requests_made,
            started,
            per_provider,
            alive=alive,
        )
        # BOD-297 durable screening cursor: record the ids this job screened
        # so the next job of the cycle continues the backlog; clear the
        # cursor once the whole fleet is covered. Prove-at-rest opts out and
        # rotates its own cache.cursor instead.
        if consumer != CONSUMER_PROVE_AT_REST and fleet is not None:
            screening = dict(self.cache.cursor.get("screening") or {})
            screened = set(screening.get("probed_ids") or [])
            screened.update(row.route_id for row in candidates)
            cursor = dict(self.cache.cursor)
            if screened >= fleet:
                cursor.pop("screening", None)
            else:
                screening["cycle_open"] = True
                screening["probed_ids"] = sorted(screened)
                cursor["screening"] = screening
            self.cache.set_cursor(cursor)
            # Cursor persistence is best-effort fairness bookkeeping; a
            # contended cache lock must not fail the whole job.
            with contextlib.suppress(HealthCacheLockTimeoutError):
                self.cache.save(monotonic=self.monotonic, sleep=self.sleep)
        # Keep this job's cancel signal for waiters; later UUID jobs cannot
        # inherit it. Only the owner clears its own flag before publication.
        return outcome_obj

    def _probe_one(
        self, row: RowInput, timeout_seconds: float, *, deadline: float, cancel: Callable[[], bool]
    ) -> FullProbeOutcome:
        if self.transport is None:
            # No transport => nothing can be probed; treat as not-tested.
            return FullProbeOutcome(row.route_id, None, 0, False, True, "not_tested", "not_tested")

        def deadline_ok() -> bool:
            return self.monotonic() < deadline

        # Prepaid routes get the full chat+tool coding proof; a consented
        # METERED/UNKNOWN route gets a chat-only liveness probe (one request).
        prober = probe_full if row.capacity_class in PREPAID_CAPACITY_CLASSES else probe_liveness
        return prober(
            _admitted_route(row),
            self.transport,
            timeout_seconds=timeout_seconds,
            deadline_ok=deadline_ok,
            cancelled=cancel,
        )

    def _persist_and_classify(
        self,
        row: RowInput,
        outcome: FullProbeOutcome,
        scopes: _Scopes,
        *,
        deadline: float,
        observed_at: datetime | None = None,
    ) -> RouteOutcome:
        """Serialize cache write + scope bookkeeping; return the row outcome."""
        if outcome.no_write:
            # Partial / cancelled / deadline / request-infra: leave prior proof.
            reason = {
                "cancelled": REASON_CANCELLED,
                "deadline": REASON_WALL_CAP,
                "partial_not_tested": REASON_NOT_TESTED,
            }.get(outcome.no_write_reason, REASON_NOT_TESTED)
            if outcome.no_write_reason not in {"cancelled", "deadline", "partial_not_tested"}:
                # context_length / gateway_busy: request/infra scope, no poison.
                reason = outcome.no_write_reason
            return RouteOutcome(
                row.route_id,
                row.provider,
                False,
                False,
                category=outcome.category,
                http_status=outcome.http_status,
                refresh_reason=reason,
                requests_made=outcome.requests_made,
            )

        result = outcome.result
        assert result is not None  # no_write is False here
        now = observed_at if observed_at is not None else self.clock()
        category = result.category
        retry_after = outcome.retry_after_seconds
        # A chat-only liveness probe (consented METERED/UNKNOWN) records a
        # successful chat as a healthy LIVENESS entry (tool_ok stays false),
        # never as a coding-worker proof and never as a negative.
        liveness_success = outcome.liveness and result.chat_ok and category == CATEGORY_OK
        # A full probe that succeeds (chat + tool) without echoing the served
        # model id is also recorded as chat liveness: fresh and healthy, but
        # no tool-capability proof is minted for an unidentified reply.
        recorded_as_liveness = liveness_success or (
            result.chat_ok
            and result.tool_ok
            and category == CATEGORY_OK
            and result.identity != "verified"
        )
        is_verified = (
            bool(result.healthy and result.tool_ok and result.identity == "verified")
            and not outcome.liveness
        )
        # Determine scope stop BEFORE the write so a provider block persists even
        # if a sibling later succeeds; the write records the scoped cooldown too.
        # Per-model 403 (explicit model denial) and per-model 429 (per-model
        # quota) stop ONLY that route so sibling routes stay eligible
        # (design s7:156,159). Empty/unknown detail stays provider-scoped: the
        # conservative default keeps a sibling from remaining VERIFIED behind an
        # account-wide blocker.
        model_scoped = outcome.model_scoped
        provider_stop = category in _PROVIDER_STOP_CATEGORIES and not model_scoped

        def _mutate(cache: HealthCache) -> None:
            # A late completion must not overwrite a newer durable observation:
            # preserve the original observed timestamps and let newer
            # negatives win. merge_and_save reloaded disk first, so existing
            # is the authoritative on-disk entry.
            existing = cache._routes.get(row.route_id)
            if existing is not None and existing.checked_at >= now:
                return
            if liveness_success:
                cache.record_liveness(
                    row.route_id,
                    latency_ms=result.latency_ms,
                    pool=row.pool,
                    capacity_evidence=row.capacity_evidence,
                    now=now,
                    identity=result.identity,
                )
            elif result.identity == "verified":
                # Tool-capability strength is minted only from a strict
                # served-identity receipt; an unidentified reply is chat
                # liveness only and never carries tool_ok proof.
                cache.record(row.route_id, result, now)
            elif (
                result.chat_ok
                and result.tool_ok
                and result.category == CATEGORY_OK
                and result.identity != "verified"
            ):
                # Fully successful probe (chat + tool) whose gateway never
                # echoed the served model id: record chat liveness only, no
                # tool-capability proof for an unidentified reply (rule 4).
                # Model mismatches and tool failures keep the record() path
                # so their categories/negatives are preserved.
                cache.record_liveness(
                    row.route_id,
                    latency_ms=result.latency_ms,
                    pool=row.pool,
                    capacity_evidence=row.capacity_evidence,
                    now=now,
                    identity=result.identity,
                )
            else:
                cache.record(row.route_id, result, now)
            if provider_stop:
                seconds = negative_seconds(
                    category, http_status=outcome.http_status, retry_after_seconds=retry_after
                )
                cache.record_cooldown(
                    ScopedCooldown(
                        key=f"provider:{row.provider.lower()}",
                        category=category,
                        checked_at=now,
                        until=now + timedelta(seconds=seconds),
                        provider_id=row.provider,
                    )
                )
                if category == CATEGORY_RATE_LIMITED:
                    cache.zero_bucket(row.provider, now + timedelta(seconds=seconds), pool=row.pool)
            elif model_scoped:
                # Route-scoped cooldown: the route's own negative entry carries
                # the retry gate; a scoped cooldown keyed on the route records
                # the explicit model-level block without poisoning siblings or
                # zeroing the whole provider bucket.
                seconds = negative_seconds(
                    category, http_status=outcome.http_status, retry_after_seconds=retry_after
                )
                cache.record_cooldown(
                    ScopedCooldown(
                        key=f"route:{row.route_id}",
                        category=category,
                        checked_at=now,
                        until=now + timedelta(seconds=seconds),
                        provider_id=row.provider,
                        pool=row.pool,
                    )
                )

        self.cache.merge_and_save(
            _mutate, deadline=deadline, monotonic=self.monotonic, sleep=self.sleep
        )

        if provider_stop:
            scopes.stop_provider(row.provider, category)
        elif model_scoped:
            scopes.stop_route(row.route_id, category)

        return RouteOutcome(
            row.route_id,
            row.provider,
            probed=True,
            verified=is_verified,
            alive=recorded_as_liveness,
            category=category,
            http_status=outcome.http_status,
            refresh_reason=None,
            requests_made=outcome.requests_made,
            detail=outcome.detail,
        )

    # -- join path ---------------------------------------------------------

    def _join_and_wait(
        self,
        candidates: list[RowInput],
        *,
        consumer: str,
        config: RefreshConfig,
        marker: _Marker,
        lock: _JobLock,
        on_progress: Callable[[ProgressEvent], None] | None,
        cancel: Callable[[], bool],
        scope: str,
    ) -> RefreshOutcome:
        """Join an in-flight job: WAIT (bounded) and read its results.

        A joined consumer never queues a second sweep. Ids the in-flight job
        does not cover stay unrefreshed with ``joined_job_not_covered``. Only a
        MATCHING stable scope may join: a different configuration/profile/
        consent scope never reuses another owner's outcomes; it returns a
        bounded ``lock_timeout`` with zero calls instead.
        """
        started = self.monotonic()
        deadline = started + config.wall_seconds
        last_seq = -1
        job_running_at_exit = True
        joined_id: str | None = None
        poll_cap = min(JOIN_POLL_CAP, max(1, math.ceil(config.wall_seconds / 0.05) + 1))
        for _poll in range(poll_cap):
            payload = marker.read()
            if payload is not None:
                published_id = str(payload.get("job_id") or "")
                if joined_id is not None and published_id != joined_id:
                    break  # never cancel or consume a different owner's job
                if not _marker_scope_matches(payload, scope):
                    if payload.get("running"):
                        return self._scope_mismatch(candidates, consumer)
                    # A finished marker of another scope is stale history: the
                    # live same-scope owner may not have published yet.
                    payload = None
            if payload is not None:
                if payload.get("running") and published_id:
                    joined_id = published_id
                    if cancel():
                        self._request_shared_cancel(joined_id)
                # A completed previous marker is not this owner's publication.
                if joined_id == published_id:
                    seq = payload.get("sequence")
                    if isinstance(seq, int) and seq != last_seq:
                        last_seq = seq
                        self._emit_join_progress(on_progress, payload, started)
                    if not payload.get("running", True):
                        job_running_at_exit = False
                        break
            if not lock.live():
                # Owner released the lock. Re-read once: a finished marker beats
                # a crash. If it is still "running", the owner crashed and the
                # job did NOT finish -- unfinished routes stay NOT_TESTED.
                payload = marker.read()
                job_running_at_exit = bool(payload is None or payload.get("running", True))
                if (
                    joined_id is not None
                    and payload is not None
                    and str(payload.get("job_id") or "") != joined_id
                ):
                    job_running_at_exit = True  # a foreign marker never finishes our job
                break
            if self.monotonic() >= deadline:
                job_running_at_exit = True  # deadline hit a still-running job
                break
            self.sleep(min(0.05, max(0.0, deadline - self.monotonic())))

        payload = marker.read() or {}
        if joined_id is not None and str(payload.get("job_id") or "") != joined_id:
            payload = {"job_id": joined_id, "running": True}
        elif not _marker_scope_matches(payload, scope):
            # A marker from a different scope is never consumed.
            return self._scope_mismatch(candidates, consumer)
        if not payload.get("running", True) and not lock.live():
            job_running_at_exit = False
        job_id = str(payload.get("job_id") or "joined")
        covered = payload.get("outcomes") or {}
        outcomes: dict[str, RouteOutcome] = {}
        verified = alive = failed = unavailable = probed = 0
        for row in candidates:
            raw = covered.get(row.route_id) if isinstance(covered, Mapping) else None
            if isinstance(raw, Mapping) and raw.get("probed"):
                probed += 1
                is_verified = bool(raw.get("verified"))
                outcomes[row.route_id] = RouteOutcome(
                    row.route_id,
                    row.provider,
                    True,
                    is_verified,
                    category=raw.get("category"),
                    http_status=raw.get("http_status"),
                    refresh_reason=None,
                    alive=bool(raw.get("alive")),
                )
                if is_verified:
                    verified += 1
                elif raw.get("alive"):
                    alive += 1
                elif raw.get("category") in _PROVIDER_STOP_CATEGORIES or raw.get("http_status") in {
                    401,
                    402,
                    403,
                    429,
                }:
                    unavailable += 1
                else:
                    failed += 1
            else:
                outcomes[row.route_id] = RouteOutcome(
                    row.route_id,
                    row.provider,
                    False,
                    False,
                    refresh_reason=REASON_JOINED_NOT_COVERED,
                )
        cancelled = (
            cancel()
            or payload.get("result") == OUTCOME_CANCELLED
            or (joined_id is not None and self._shared_cancel_requested(joined_id))
        )
        result_kind = (
            OUTCOME_CANCELLED
            if cancelled
            else OUTCOME_LOCK_TIMEOUT
            if job_running_at_exit
            else OUTCOME_JOINED
        )
        all_covered = all(o.refresh_reason is None for o in outcomes.values())
        # A join is complete ONLY when every needed id was covered AND the owner
        # had finished. If the wait ended while the owner was still running
        # (deadline or crash), unfinished routes stay NOT_TESTED, never reported
        # healthy, and the outcome is not complete (design s5:127, s5:131).
        complete = result_kind == OUTCOME_JOINED and all_covered and not job_running_at_exit
        return RefreshOutcome(
            outcome=result_kind,
            job_id=job_id,
            consumer=consumer,
            probed=probed,
            verified=verified,
            failed=failed,
            unavailable=unavailable,
            requests_made=0,  # joined consumers make no calls themselves
            elapsed_seconds=self.monotonic() - started,
            route_outcomes=outcomes,
            cap_reason=(
                REASON_LOCK_TIMEOUT
                if result_kind == OUTCOME_LOCK_TIMEOUT
                else None
                if complete
                else REASON_JOINED_NOT_COVERED
            ),
            complete=complete,
            note="joined",
            alive=alive,
        )

    def _emit_join_progress(
        self,
        on_progress: Callable[[ProgressEvent], None] | None,
        payload: Mapping[str, Any],
        started: float,
    ) -> None:
        """Mirror the owner's marker progress to a joined consumer's UI.

        A joined waiter makes no calls of its own; it renders the shared job's
        probed/verified/failed counts so all waiters see the same progress.
        """
        if on_progress is None:
            return
        covered = payload.get("outcomes") or {}
        probed = verified = alive = failed = unavailable = 0
        per_provider: dict[str, int] = {}
        if isinstance(covered, Mapping):
            for raw in covered.values():
                if isinstance(raw, Mapping) and raw.get("probed"):
                    probed += 1
                    provider = str(raw.get("provider") or "")
                    per_provider[provider] = per_provider.get(provider, 0) + 1
                    if raw.get("verified"):
                        verified += 1
                    elif raw.get("alive"):
                        alive += 1
                    elif raw.get("category") in _PROVIDER_STOP_CATEGORIES or raw.get(
                        "http_status"
                    ) in {401, 402, 403, 429}:
                        unavailable += 1
                    else:
                        failed += 1
        self._seq += 1
        total = len(payload.get("ids") or [])
        on_progress(
            ProgressEvent(
                sequence=self._seq,
                job_id=str(payload.get("job_id") or "joined"),
                probed=probed,
                total=total,
                verified=verified,
                failed=failed,
                unavailable=unavailable,
                alive=alive,
                requests_made=0,
                requests_reserved=0,
                elapsed_seconds=self.monotonic() - started,
                per_provider=per_provider,
                last_reason=None,
                kind="progress",
            )
        )

    # -- helpers -----------------------------------------------------------

    def _debounce_match(
        self,
        prior: Mapping[str, Any],
        candidates: list[RowInput],
        config: RefreshConfig,
        lock: _JobLock,
        *,
        scope: str = "",
    ) -> bool:
        if not _marker_scope_matches(prior, scope):
            return False  # a different gateway/profile/consent scope never reuses
        if prior.get("running", False):
            return False  # an in-flight job is JOINed, not debounced
        if lock.live():
            return False
        finished = prior.get("finished_wall")
        if not isinstance(finished, (int, float)):
            return False
        if (self._wall_now() - float(finished)) > config.debounce_seconds:
            return False
        prior_ids = prior.get("ids")
        if not isinstance(prior_ids, list):
            return False
        want = {row.route_id for row in candidates}
        return want.issubset(set(str(i) for i in prior_ids))

    def _from_marker(
        self, payload: Mapping[str, Any], consumer: str, outcome: str, *, note: str
    ) -> RefreshOutcome:
        covered = payload.get("outcomes") or {}
        outcomes: dict[str, RouteOutcome] = {}
        verified = alive = failed = unavailable = probed = 0
        if isinstance(covered, Mapping):
            for rid, raw in covered.items():
                if not isinstance(raw, Mapping):
                    continue
                is_probed = bool(raw.get("probed"))
                is_verified = bool(raw.get("verified"))
                outcomes[str(rid)] = RouteOutcome(
                    str(rid),
                    str(raw.get("provider") or ""),
                    is_probed,
                    is_verified,
                    category=raw.get("category"),
                    http_status=raw.get("http_status"),
                    alive=bool(raw.get("alive")),
                )
                if is_probed:
                    probed += 1
                    if is_verified:
                        verified += 1
                    elif raw.get("alive"):
                        alive += 1
                    elif raw.get("category") in _PROVIDER_STOP_CATEGORIES or raw.get(
                        "http_status"
                    ) in {401, 402, 403, 429}:
                        unavailable += 1
                    else:
                        failed += 1
        return RefreshOutcome(
            outcome=outcome,
            job_id=str(payload.get("job_id") or "debounced"),
            consumer=consumer,
            probed=probed,
            verified=verified,
            failed=failed,
            unavailable=unavailable,
            alive=alive,
            requests_made=0,
            elapsed_seconds=0.0,
            route_outcomes=outcomes,
            complete=True,
            note=note,
        )

    def _scope_mismatch(self, candidates: Sequence[RowInput], consumer: str) -> RefreshOutcome:
        """Bounded fail-closed answer for a caller whose stable scope differs.

        The caller made no calls and reuses none of the other scope's outcomes
        or proofs; every candidate stays untested under this scope.
        """
        return self._empty(
            OUTCOME_LOCK_TIMEOUT, consumer, "scope_mismatch", candidates, REASON_LOCK_TIMEOUT
        )

    def _empty(
        self,
        outcome: str,
        consumer: str,
        job_id: str,
        wanted: Sequence[RowInput],
        reason: str | None,
    ) -> RefreshOutcome:
        outcomes = {
            row.route_id: RouteOutcome(
                row.route_id, row.provider, False, False, refresh_reason=reason
            )
            for row in wanted
        }
        return RefreshOutcome(
            outcome=outcome,
            job_id=job_id,
            consumer=consumer,
            probed=0,
            verified=0,
            failed=0,
            unavailable=0,
            requests_made=0,
            elapsed_seconds=0.0,
            route_outcomes=outcomes,
            complete=True,
        )

    def _write_marker(
        self,
        marker: _Marker,
        job_id: str,
        consumer: str,
        candidates: Sequence[RowInput],
        started: float,
        deadline: float,
        outcomes: Mapping[str, RouteOutcome],
        *,
        running: bool,
        finished_at: float | None = None,
        result: str | None = None,
        scope: str = "",
        attempts: Mapping[str, str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "job_id": job_id,
            "owner": consumer,
            "scope": scope,
            "ids": [row.route_id for row in candidates],
            "start_monotonic": started,
            "deadline_monotonic": deadline,
            "running": running,
            "sequence": self._seq,
            "outcomes": {
                rid: {
                    "provider": o.provider,
                    "probed": o.probed,
                    "verified": o.verified,
                    "alive": o.alive,
                    "category": o.category,
                    "http_status": o.http_status,
                    "refresh_reason": o.refresh_reason,
                }
                for rid, o in outcomes.items()
            },
        }
        if attempts:
            payload["attempts"] = {rid: state for rid, state in attempts.items()}
        if finished_at is not None:
            payload["finished_wall"] = finished_at
        if result is not None:
            payload["result"] = result
        marker.write(payload)

    def _emit(
        self,
        on_progress: Callable[[ProgressEvent], None] | None,
        job_id: str,
        probed: int,
        total: int,
        verified: int,
        failed: int,
        unavailable: int,
        requests_made: int,
        requests_reserved: int,
        started: float,
        per_provider: Mapping[str, int],
        last_reason: str | None,
        *,
        alive: int = 0,
    ) -> None:
        self._seq += 1
        if on_progress is None:
            return
        on_progress(
            ProgressEvent(
                sequence=self._seq,
                job_id=job_id,
                probed=probed,
                total=total,
                verified=verified,
                failed=failed,
                unavailable=unavailable,
                requests_made=requests_made,
                requests_reserved=requests_reserved,
                elapsed_seconds=self.monotonic() - started,
                per_provider=dict(per_provider),
                last_reason=last_reason,
                alive=alive,
            )
        )

    def _emit_final(
        self,
        on_progress: Callable[[ProgressEvent], None] | None,
        job_id: str,
        probed: int,
        total: int,
        verified: int,
        failed: int,
        unavailable: int,
        requests_made: int,
        started: float,
        per_provider: Mapping[str, int],
        *,
        alive: int = 0,
    ) -> None:
        self._seq += 1
        if on_progress is None:
            return
        on_progress(
            ProgressEvent(
                sequence=self._seq,
                job_id=job_id,
                probed=probed,
                total=total,
                verified=verified,
                failed=failed,
                unavailable=unavailable,
                requests_made=requests_made,
                requests_reserved=requests_made,
                elapsed_seconds=self.monotonic() - started,
                per_provider=dict(per_provider),
                last_reason=None,
                kind="final",
                alive=alive,
            )
        )

    def _new_job_id(self) -> str:
        return uuid.uuid4().hex

    def _wall_now(self) -> float:
        return self.clock().timestamp()


def refresh_for_consumer(
    snapshot: RefreshSnapshot,
    *,
    consumer: str,
    needed_ids: Sequence[str],
    config: RefreshConfig,
    cache: HealthCache,
    transport: Callable[[str, str, float], ProbeExchange] | None = None,
    clock: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    explicit: bool = False,
    authorized: bool = False,
    on_progress: Callable[[ProgressEvent], None] | None = None,
    cancel: Callable[[], bool] | None = None,
    lock_path: Path | None = None,
    marker_path: Path | None = None,
    job_id: str | None = None,
) -> RefreshOutcome:
    """Module-level convenience wrapper over :class:`RefreshCoordinator`.

    Matches the design signature; all I/O is injected for hermetic tests.
    ``authorized`` marks a consented manual plan (see the coordinator method).
    """
    coordinator = RefreshCoordinator(
        cache=cache,
        transport=transport,
        clock=clock or (lambda: datetime.now(timezone.utc)),
        monotonic=monotonic or time.monotonic,
        sleep=sleep or time.sleep,
        lock_path=lock_path,
        marker_path=marker_path,
    )
    return coordinator.refresh_for_consumer(
        snapshot,
        consumer=consumer,
        needed_ids=needed_ids,
        config=config,
        explicit=explicit,
        authorized=authorized,
        on_progress=on_progress,
        cancel=cancel,
        job_id=job_id,
    )


__all__ = [
    "CAPACITY_FREE",
    "CAPACITY_METERED",
    "CAPACITY_ORDER",
    "CAPACITY_SUBSCRIPTION",
    "CAPACITY_UNKNOWN",
    "CONSUMER_CENSUS",
    "CONSUMER_PICKER",
    "CONSUMER_PROVE_AT_REST",
    "CONSUMER_SELECTION",
    "CONSUMER_VERIFIED_VIEW",
    "DEBOUNCE_SECONDS",
    "DEFAULT_CONCURRENCY",
    "DEFAULT_MAX_REQUESTS",
    "DEFAULT_MAX_ROUTES",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_WALL_SECONDS",
    "ENV_AUTO_REFRESH",
    "ENV_CONCURRENCY",
    "ENV_MAX_REQUESTS",
    "ENV_MAX_ROUTES",
    "ENV_WALL_SECONDS",
    "HARD_MAX_CONCURRENCY",
    "HARD_MAX_REQUESTS",
    "HARD_MAX_ROUTES",
    "HARD_MAX_WALL_SECONDS",
    "OUTCOME_AUTO_DISABLED",
    "OUTCOME_CANCELLED",
    "OUTCOME_CAPPED",
    "OUTCOME_COMPLETED",
    "OUTCOME_DEBOUNCED",
    "OUTCOME_JOINED",
    "OUTCOME_LOCK_TIMEOUT",
    "OUTCOME_NOTHING_ELIGIBLE",
    "OUTCOME_REUSED_FRESH",
    "PREPAID_CAPACITY_CLASSES",
    "REASON_BUCKET",
    "REASON_CANCELLED",
    "REASON_JOINED_NOT_COVERED",
    "REASON_LOCK_TIMEOUT",
    "REASON_NOT_TESTED",
    "REASON_PROVIDER_STOP",
    "REASON_REQUEST_CAP",
    "REASON_ROUTE_CAP",
    "REASON_WALL_CAP",
    "ProbeExchange",
    "ProgressEvent",
    "RefreshConfig",
    "RefreshConfigError",
    "RefreshCoordinator",
    "RefreshOutcome",
    "RefreshSnapshot",
    "RouteOutcome",
    "RowInput",
    "VerifiedRow",
    "capacity_group",
    "config_from_env",
    "maintenance_from_env",
    "order_candidates",
    "refresh_for_consumer",
    "select_candidates",
    "shape_candidates",
]
