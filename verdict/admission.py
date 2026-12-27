"""Canonical live route admission.

Every controller and worker candidate set starts here. ``admit`` turns live
inventory, provider connections and normalized runtime evidence into an
``AdmittedSet``. Downstream code (ranking, probing, bridges, replacement,
relay alternatives) may only narrow that set. It can never rebuild or widen it:
the only public constructor is ``admit`` and the only derivations are
``narrow`` / ``exclude``.

Catalog presence and an active provider connection are descriptive inputs.
They are never launch authority on their own: a route with live evidence of
exhaustion, cooldown, auth failure or unavailability is dropped before ranking,
and a route with no runtime evidence stays explicitly ``unknown`` (admitted for
a bounded probe, never recorded as proven healthy).

A runtime source that was not found (``<source>:absent``) was not consulted.
With no consulted runtime source, every admitted route stays ``unknown``.

Launch gate: an admitted route may be launched only when its record is
``proven_healthy`` or a bounded live confirmation for that exact route has
succeeded (``record_confirmation``). A failed confirmation drops the route at
``HEALTHY``. ``require_launchable`` is the asserted precondition at every launch
site; it raises ``AdmissionBypassError``.

Construction guard: ``AdmittedSet`` requires a private module token. Building
one with ``object.__new__``, or by reading the private token, is unsupported
and bypasses every guarantee in this module.

Quota rows are evidence only (exhausted -> drop, unknown -> explicit).
Headroom windows and bounded confirmation are handled elsewhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from verdict.availability import QuotaEvidence, account_forms
from verdict.capacity_models import CapacitySnapshot
from verdict.connection_billing import BILLING_KEYLESS, lookup
from verdict.orchestration.credential_pools import pool_of
from verdict.orchestration.provider_catalog import resolve_provider
from verdict.paths import verdict_home
from verdict.subscription_headroom import (
    DEFAULT_SUBSCRIPTION_FRESHNESS_TTL_SECONDS,
    subscription_observations,
)

GATEWAY_PREFIX = "omniroute/"
ACTIVE_CONTROLLER_ENV = "VERDICT_ACTIVE_CONTROLLER_ROUTE"
CONTROLLER_IDENTITY_UNKNOWN = "unknown"
_OPAQUE_PREFIXES = ("auto/", "combo/", "router/", "virtual/")
_OPAQUE_IDS = frozenset({"auto", "default", "best"})
# Bare IDs that count as opaque only when they appear as the model path after a
# provider segment. ``best`` is intentionally excluded: a vendor model literally
# named ``best`` (e.g. ``a/best``) is concrete, not a resolver alias.
_OPAQUE_MODEL_IDS = frozenset({"auto", "default"})
# Known router names that make a following "free" segment opaque
_OPAQUE_ROUTER_NAMES = frozenset({"openrouter"})
_BAD_TEST_STATUS = frozenset(
    {
        "error",
        "failed",
        "expired",
        "unauthorized",
        "invalid",
        "unavailable",
        "disabled",
        "exhausted",
        "quota_exhausted",
        "rate_limited",
        "banned",
        "deactivated",
        "credits_exhausted",
    }
)
_AUTH_CATEGORIES = frozenset({"authentication", "permission", "payment_required", "unauthorized"})
_EXHAUSTED_CATEGORIES = frozenset({"quota_exhausted", "exhausted", "rate_limited"})


class AdmissionStage(str, Enum):
    """Ordered admission stages. The first failed stage is recorded per route."""

    DISCOVERED = "DISCOVERED"  # present in live inventory, concrete (not opaque)
    ENTITLED = "ENTITLED"  # active, authorized provider connection
    HEALTHY = "HEALTHY"  # no fresh live evidence of unhealthiness
    AVAILABLE = "AVAILABLE"  # no cooldown / quota exhaustion / rate-limit window
    CAPABILITY = "CAPABILITY"  # required capabilities and context fit
    POLICY = "POLICY"  # deny policy
    WORKER_SCOPE = "WORKER_SCOPE"  # worker-only route-prefix / family scope
    CONTROLLER_SCOPE = "CONTROLLER_SCOPE"  # controller-only route-prefix scope
    CONTROLLER_EXCLUDED = "CONTROLLER_EXCLUDED"  # active controller identity
    DOWNSTREAM = "DOWNSTREAM"  # any later narrowing (ranking input filters)


class AdmissionUnavailableError(RuntimeError):
    """Authoritative live admission was required but its evidence is missing."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class AdmissionBypassError(RuntimeError):
    """A downstream stage tried to use a route outside the admitted set."""

    def __init__(self, surface: str, route_ids: Iterable[str]) -> None:
        self.surface = surface
        self.route_ids = tuple(sorted(set(route_ids)))
        super().__init__(
            f"{surface}: routes outside the canonical admitted set: {', '.join(self.route_ids)}"
        )


def canonical_route_id(route_id: str) -> str:
    """Gateway-neutral route id: ``omniroute/gc/x`` and ``gc/x`` compare equal."""
    text = str(route_id or "").strip()
    if text.lower().startswith(GATEWAY_PREFIX):
        text = text[len(GATEWAY_PREFIX) :]
    return text


def is_opaque(route_id: str) -> bool:
    """Return True when the route ID names a gateway resolver alias rather than a concrete model.

    After stripping the gateway prefix (``omniroute/``), the remaining path is checked
    for opaque patterns in two ways:
    1. The full path (legacy): exact opaque IDs or opaque prefixes at the start
    2. The model path after provider: same patterns applied after the first ``/``

    A tier suffix (e.g., ``:free``) is stripped from the last segment before matching.

    Opaque patterns:
    - Exact match: ``auto``, ``default`` (bare IDs only as model path after provider;
      ``best`` stays concrete even as a bare model-path ID)
    - Exact match: ``free`` ONLY when the immediately preceding segment is a known router
      (e.g., ``openrouter``), including when the provider segment itself is that router
    - Prefix match: ``auto/``, ``combo/``, ``router/``, ``virtual/``
    - Vendor auto-router: first segment ends with ``-auto`` (case-insensitive)
    """
    lowered = canonical_route_id(route_id).lower()

    # Legacy check: full path matches opaque patterns at the start
    if lowered in _OPAQUE_IDS or lowered.startswith(_OPAQUE_PREFIXES):
        return True

    # New check: model path after provider segment
    if "/" not in lowered:
        return False

    # Split provider and model path
    provider, model_path = lowered.split("/", 1)

    # Strip tier suffix from the last segment (e.g., ":free", ":small")
    segments = model_path.split("/")
    if segments:
        last_seg = segments[-1]
        if ":" in last_seg:
            segments[-1] = last_seg.split(":", 1)[0]
        model_path = "/".join(segments)

    # Check exact opaque model IDs in model path (auto/default only; best stays concrete)
    if model_path in _OPAQUE_MODEL_IDS:
        return True

    # Check opaque prefixes in model path
    for prefix in _OPAQUE_PREFIXES:
        if model_path.startswith(prefix):
            return True

    # Check vendor auto-router: first segment ends with -auto
    first_seg = segments[0] if segments else ""
    if first_seg.endswith("-auto"):
        return True

    # Check for "free" preceded by known router (e.g., openrouter/free).
    # When "free" is the first model segment (i == 0), the provider segment
    # itself is the preceding router (e.g., openrouter/free).
    for i, seg in enumerate(segments):
        if seg == "free":
            if i > 0 and segments[i - 1] in _OPAQUE_ROUTER_NAMES:
                return True
            if i == 0 and provider in _OPAQUE_ROUTER_NAMES:
                return True

    return False


def route_provider_prefix(route_id: str) -> str:
    text = canonical_route_id(route_id)
    return text.split("/", 1)[0].lower() if "/" in text else ""


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class RuntimeObservation:
    """One normalized piece of live runtime evidence for a route or provider.

    ``state`` is one of ``healthy``, ``unhealthy``, ``unauthorized``,
    ``exhausted``, ``cooldown`` or ``unknown``.
    """

    key: str  # "route:<canonical id>" or "provider:<name>"
    state: str
    category: str
    source: str
    observed_at: str | None = None
    until: str | None = None
    pool_id: str | None = None
    reset_at: str | None = None
    provider_id: str | None = None
    account_id: str | None = None
    workspace_id: str | None = None


@dataclass(frozen=True)
class RuntimeEvidence:
    """Normalized runtime evidence. ``sources`` lists every source consulted."""

    observations: tuple[RuntimeObservation, ...] = ()
    sources: tuple[str, ...] = ()

    def for_key(self, key: str) -> tuple[RuntimeObservation, ...]:
        return tuple(o for o in self.observations if o.key == key)

    @property
    def consulted(self) -> tuple[str, ...]:
        """Runtime sources that were actually read. ``:absent`` sources do not count."""
        return tuple(s for s in self.sources if not s.endswith(":absent"))

    def merged(self, other: RuntimeEvidence) -> RuntimeEvidence:
        return RuntimeEvidence(
            self.observations + other.observations,
            tuple(dict.fromkeys(self.sources + other.sources)),
        )


def evidence_from_ladder_state(
    path: Path, *, now: datetime, healthy_ttl_seconds: float = 300.0
) -> RuntimeEvidence:
    """Non-authoritative ladder hints plus authoritative negative evidence.

    The state file is writable process state, not an exact live probe receipt.
    Its fresh healthy rows are deliberately omitted, so they cannot mint
    canonical launch authority.  The ladder may use them as a probe hint, but
    admission still requires an exact bounded confirmation.  Negative health
    categories and active cooldowns remain fail-closed evidence.
    """
    source = f"ladder_state:{path.name}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RuntimeEvidence((), (source + ":absent",))
    out: list[RuntimeObservation] = []
    health = raw.get("health") if isinstance(raw, dict) else None
    for route_id, entry in (health or {}).items() if isinstance(health, dict) else ():
        if not isinstance(entry, dict):
            continue
        checked = _parse_iso(entry.get("checked_at"))
        if checked is None or (now - checked).total_seconds() > healthy_ttl_seconds:
            continue  # stale evidence proves nothing either way
        category = str(entry.get("category", "") or "")
        if entry.get("healthy") is True:
            # A current cached success is only a ladder scheduling hint.  It is
            # intentionally not RuntimeEvidence: otherwise this writable file
            # would make the route launchable without a live exact probe.
            continue
        state = _state_for_category(category)
        out.append(
            RuntimeObservation(
                f"route:{canonical_route_id(route_id)}",
                state,
                category or state,
                source,
                _iso(checked),
            )
        )
    cooldowns = raw.get("cooldowns") if isinstance(raw, dict) else None
    for key, entry in (cooldowns or {}).items() if isinstance(cooldowns, dict) else ():
        if not isinstance(entry, dict):
            continue
        until = _parse_iso(entry.get("until"))
        if until is None or until <= now:
            continue
        scope, _, name = str(key).partition(":")
        if scope not in {"route", "provider"} or not name:
            continue
        norm = canonical_route_id(name) if scope == "route" else name.lower()
        category = str(entry.get("category", "cooldown") or "cooldown")
        out.append(
            RuntimeObservation(f"{scope}:{norm}", "cooldown", category, source, None, _iso(until))
        )
    return RuntimeEvidence(tuple(out), (source,))


def evidence_from_health_cache(path: Path, *, now: datetime) -> RuntimeEvidence:
    """Unexpired worker probe / runtime outcomes from the worker HealthCache."""
    source = f"health_cache:{path.name}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RuntimeEvidence((), (source + ":absent",))
    out: list[RuntimeObservation] = []
    for key, entry in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(entry, dict):
            continue
        expires = _parse_iso(entry.get("expires_at"))
        if expires is None or expires <= now:
            continue
        category = str(entry.get("category", "unknown") or "unknown")
        healthy = entry.get("healthy") is True
        if str(key).startswith("provider:"):
            if healthy:
                continue  # provider-level healthy is not route proof
            out.append(
                RuntimeObservation(
                    str(key).lower(),
                    "cooldown",
                    category,
                    source,
                    entry.get("observed_at"),
                    _iso(expires),
                )
            )
            continue
        if healthy:
            # This cache is local writable state, so a positive entry is a
            # scheduling hint only.  Exact confirmation remains mandatory.
            continue
        state = _state_for_category(category)
        out.append(
            RuntimeObservation(
                f"route:{canonical_route_id(str(key))}",
                state,
                category,
                source,
                entry.get("observed_at"),
                _iso(expires),
            )
        )
    return RuntimeEvidence(tuple(out), (source,))


def evidence_from_at_rest_health_cache(path: Path, *, now: datetime) -> RuntimeEvidence:
    """NEGATIVE-ONLY adapter over the prove-at-rest ``health-cache.json``.

    This is distinct from :func:`evidence_from_health_cache`, which reads the
    flat worker ``subagent-health.json``. The at-rest cache is the prove-at-rest
    prober's schema-1 store (``routes`` map plus an optional ``cooldowns``
    envelope). It is local, writable display evidence, so this adapter admits
    NO positives at all: a healthy route here is only a scheduling hint and
    exact launch confirmation remains mandatory.

    Emitted observations:
      * each route whose entry is an unexpired negative (``healthy`` false and
        ``until`` after ``now``), mapped to its canonical state/category;
      * each unexpired scoped cooldown from the ``cooldowns`` envelope
        (``provider:``/``pool:``/``account:`` etc.), as a cooldown observation.

    Positives, expired negatives and half-open (``until`` at/before ``now``)
    entries are omitted. A missing file is normal (``<source>:absent``).
    """
    source = f"at_rest_health_cache:{path.name}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RuntimeEvidence((), (source + ":absent",))
    if not isinstance(raw, Mapping):
        return RuntimeEvidence((), (source + ":absent",))
    out: list[RuntimeObservation] = []
    routes = raw.get("routes")
    for route_id, entry in (routes or {}).items() if isinstance(routes, Mapping) else ():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("healthy") is True:
            continue  # positive: display hint only, never admission evidence
        until = _parse_iso(entry.get("until"))
        if until is None or until <= now:
            continue  # expired or half-open: not a current blocker
        category = str(entry.get("category", "") or "")
        state = _state_for_category(category)
        out.append(
            RuntimeObservation(
                f"route:{canonical_route_id(str(route_id))}",
                state,
                category or state,
                source,
                entry.get("checked_at") if isinstance(entry.get("checked_at"), str) else None,
                _iso(until),
            )
        )
    cooldowns = raw.get("cooldowns")
    for key, entry in (cooldowns or {}).items() if isinstance(cooldowns, Mapping) else ():
        if not isinstance(entry, Mapping):
            continue
        until = _parse_iso(entry.get("until"))
        if until is None or until <= now:
            continue
        scope, _, name = str(key).partition(":")
        if scope not in {"route", "provider", "pool", "account"} or not name:
            continue
        norm = canonical_route_id(name) if scope == "route" else name.lower()
        category = str(entry.get("category", "cooldown") or "cooldown")
        out.append(
            RuntimeObservation(
                f"{scope}:{norm}",
                "cooldown",
                category,
                source,
                entry.get("checked_at") if isinstance(entry.get("checked_at"), str) else None,
                _iso(until),
                provider_id=(
                    str(entry["provider_id"]) if isinstance(entry.get("provider_id"), str) else None
                ),
                account_id=(
                    str(entry["account_id"]) if isinstance(entry.get("account_id"), str) else None
                ),
            )
        )
    return RuntimeEvidence(tuple(out), (source,))


def evidence_from_quota_rows(
    rows: Iterable[Mapping[str, Any]], *, source: str = "quota"
) -> RuntimeEvidence:
    """Pass-through quota evidence: exhausted drops, anything else is explicit unknown.

    Row shape: ``{"route_id"| "provider": str, "exhausted": bool | None,
    "observed_at": str, "until": str | None, "source": str}``.
    """
    out: list[RuntimeObservation] = []
    for row in rows:
        route_id = row.get("route_id")
        provider = row.get("provider")
        if isinstance(route_id, str) and route_id.strip():
            key = f"route:{canonical_route_id(route_id)}"
        elif isinstance(provider, str) and provider.strip():
            key = f"provider:{provider.strip().lower()}"
        else:
            continue
        exhausted = row.get("exhausted")
        state = "exhausted" if exhausted is True else "unknown"
        out.append(
            RuntimeObservation(
                key,
                state,
                "quota_exhausted" if exhausted is True else "quota_unknown",
                str(row.get("source") or source),
                str(row.get("observed_at")) if row.get("observed_at") else None,
                str(row.get("until")) if row.get("until") else None,
            )
        )
    return RuntimeEvidence(tuple(out), (source,))


def _state_for_category(category: str) -> str:
    lowered = category.strip().lower()
    if lowered in _AUTH_CATEGORIES:
        return "unauthorized"
    if lowered in _EXHAUSTED_CATEGORIES:
        return "exhausted"
    if lowered in {"", "unknown", "unprobed"}:
        return "unknown"
    return "unhealthy"


@dataclass(frozen=True)
class AdmissionRecord:
    """Per-candidate admission trace. ``first_failed_stage`` is None when admitted."""

    route_id: str
    provider: str
    admitted: bool
    first_failed_stage: AdmissionStage | None
    reason: str
    source: str
    observed_at: str | None
    health: str  # healthy | unknown | <failure state>
    until: str | None = None
    reset_at: str | None = None
    # Bounded live confirmation for this exact route, recorded before launch.
    confirmation_source: str | None = None
    confirmed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_id": self.route_id,
            "provider": self.provider,
            "admitted": self.admitted,
            "first_failed_stage": (
                self.first_failed_stage.value if self.first_failed_stage else None
            ),
            "reason": self.reason,
            "source": self.source,
            "observed_at": self.observed_at,
            "health": self.health,
            "until": self.until,
            "reset_at": self.reset_at,
            "confirmation_source": self.confirmation_source,
            "confirmed_at": self.confirmed_at,
        }


class _MintToken:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<admission mint token>"


# Capability, not a flag: only code holding this object can build a set.
_MINT = _MintToken()


def _build_admitted_set(token: object, **kwargs: Any) -> AdmittedSet:
    if token is not _MINT:
        raise TypeError("AdmittedSet can only be produced by verdict.admission.admit()")
    return AdmittedSet(**kwargs, _mint=token)


@dataclass(frozen=True)
class AdmittedSet:
    """Canonical admitted routes. Construct only through ``admit``; narrow only."""

    records: tuple[AdmissionRecord, ...]
    generated_at: str
    sources: tuple[str, ...]
    controller_identity: str = CONTROLLER_IDENTITY_UNKNOWN
    narrowing: tuple[str, ...] = ()
    runtime_consulted: tuple[str, ...] = ()
    _mint: InitVar[object] = None

    def __post_init__(self, _mint: object) -> None:
        # Direct construction and dataclasses.replace() both land here without
        # the private token (replace() does not carry InitVars), so neither can
        # mint or widen an admitted set.
        if _mint is not _MINT:
            raise TypeError("AdmittedSet can only be produced by verdict.admission.admit()")

    # ---------------------------------------------------------------- queries
    @property
    def ids(self) -> frozenset[str]:
        return frozenset(r.route_id for r in self.records if r.admitted)

    def __contains__(self, route_id: object) -> bool:
        return isinstance(route_id, str) and canonical_route_id(route_id) in self.ids

    def __len__(self) -> int:
        return len(self.ids)

    def record_for(self, route_id: str) -> AdmissionRecord | None:
        key = canonical_route_id(route_id)
        for record in self.records:
            if record.route_id == key:
                return record
        return None

    def proven_healthy(self, route_id: str) -> bool:
        record = self.record_for(route_id)
        return bool(record and record.admitted and record.health == "healthy")

    def launchable(self, route_id: str) -> bool:
        """Launch gate: proven healthy, or confirmed live for this exact route.

        Unknown subscription headroom is fail-closed by default, but a
        successful bounded confirmation (``record_confirmation``) for this
        exact route clears it, per the documented UNKNOWN_HEADROOM contract:
        unknown headroom requires bounded confirmation, not a permanent
        block.
        """
        record = self.record_for(route_id)
        if record is None or not record.admitted:
            return False
        if record.reason == "subscription_unknown" and record.confirmation_source is None:
            return False
        return record.health == "healthy" or record.confirmation_source is not None

    def require_launchable(self, route_id: str, *, surface: str) -> AdmissionRecord:
        """Asserted launch precondition. Raises ``AdmissionBypassError`` when violated."""
        if not self.launchable(route_id):
            raise AdmissionBypassError(surface, [canonical_route_id(route_id)])
        record = self.record_for(route_id)
        assert record is not None
        return record

    def launch_authority(self, route_id: str) -> dict[str, Any]:
        """Why ``route_id`` may (or may not) launch, with source and time."""
        record = self.first_failure(route_id)
        if record.admitted and record.health == "healthy":
            basis = "proven_healthy"
            source, observed_at = record.source, record.observed_at
        elif record.admitted and record.confirmation_source is not None:
            basis = "live_confirmation"
            source, observed_at = record.confirmation_source, record.confirmed_at
        else:
            basis = "none"
            source, observed_at = record.source, record.observed_at
        stage = record.first_failed_stage.value if record.first_failed_stage else None
        return {
            "route_id": record.route_id,
            "basis": basis,
            "source": source,
            "observed_at": observed_at,
            "health": record.health,
            "first_failed_stage": stage,
            "reason": record.reason,
        }

    def record_confirmation(
        self, route_id: str, *, healthy: bool, source: str, observed_at: str, category: str = ""
    ) -> AdmittedSet:
        """Record a bounded live confirmation for one exact route.

        Success marks the admitted record as confirmed (``health`` is left as
        observed). Failure drops the route at ``HEALTHY`` with the probe's
        category. A route that is not admitted is never re-admitted.
        """
        key = canonical_route_id(route_id)
        records: list[AdmissionRecord] = []
        for r in self.records:
            if r.route_id != key or not r.admitted:
                records.append(r)
            elif healthy:
                records.append(replace(r, confirmation_source=source, confirmed_at=observed_at))
            else:
                records.append(
                    replace(
                        r,
                        admitted=False,
                        first_failed_stage=AdmissionStage.HEALTHY,
                        reason=category or "confirmation_failed",
                        source=source,
                        observed_at=observed_at,
                        health=_state_for_category(category or "unhealthy"),
                    )
                )
        outcome = "confirmed" if healthy else f"failed:{category or 'unhealthy'}"
        return self._derive(tuple(records), f"CONFIRMATION:{key}:{outcome}@{source}")

    def first_failure(self, route_id: str) -> AdmissionRecord:
        """The record that explains why ``route_id`` is not admitted."""
        record = self.record_for(route_id)
        if record is not None:
            return record
        return AdmissionRecord(
            canonical_route_id(route_id),
            route_provider_prefix(route_id),
            False,
            AdmissionStage.DISCOVERED,
            "absent_from_live_inventory",
            "admission",
            self.generated_at,
            "unknown",
        )

    def require_subset(self, route_ids: Iterable[str], *, surface: str) -> None:
        outside = [r for r in route_ids if r not in self]
        if outside:
            raise AdmissionBypassError(surface, outside)

    # ------------------------------------------------------------- narrowing
    def narrow(
        self, stage: AdmissionStage, reason: str, keep: Callable[[str], bool], *, source: str = ""
    ) -> AdmittedSet:
        """Drop admitted routes for which ``keep`` is False. Never re-admits."""
        records = tuple(
            replace(
                r,
                admitted=False,
                first_failed_stage=stage,
                reason=reason,
                source=source or r.source,
            )
            if r.admitted and not keep(r.route_id)
            else r
            for r in self.records
        )
        return self._derive(records, f"{stage.value}:{reason}")

    def exclude(
        self, route_ids: Iterable[str], stage: AdmissionStage, reason: str, *, source: str = ""
    ) -> AdmittedSet:
        drop = {canonical_route_id(r) for r in route_ids if r}
        return self.narrow(stage, reason, lambda rid: rid not in drop, source=source)

    def restrict_prefixes(self, prefixes: Sequence[str]) -> AdmittedSet:
        """Worker route-prefix scope. An extra narrowing, never a replacement."""
        cleaned = tuple(p.strip() for p in prefixes if p and p.strip())
        if not cleaned:
            return self
        # A bare family ("kr") matches on the family boundary ("kr/..."), so it
        # never admits "krypton/...". A prefix with "/" narrows within a family.
        canon = tuple(
            c if "/" in c else c + "/" for c in (canonical_route_id(p) for p in cleaned) if c
        )
        return self.narrow(
            AdmissionStage.WORKER_SCOPE,
            "outside_worker_route_prefix",
            lambda rid: rid.startswith(canon),
            source="worker_scope",
        )

    def restrict_controller_scope(self, prefixes: Sequence[str]) -> AdmittedSet:
        """Controller route-prefix scope. An extra narrowing, never a replacement.

        Uses the same canonicalisation as ``restrict_prefixes`` but records the
        stage as ``CONTROLLER_SCOPE`` so receipts distinguish controller narrowing
        from worker narrowing.  Empty ``prefixes`` returns self unchanged (parity
        with the unconstrained case).
        """
        cleaned = tuple(p.strip() for p in prefixes if p and p.strip())
        if not cleaned:
            return self
        canon = tuple(
            c if "/" in c else c + "/" for c in (canonical_route_id(p) for p in cleaned) if c
        )
        return self.narrow(
            AdmissionStage.CONTROLLER_SCOPE,
            "outside_controller_route_prefix",
            lambda rid: rid.startswith(canon),
            source="controller_scope",
        )

    def restrict_families(self, families: Sequence[str]) -> AdmittedSet:
        wanted = {f.strip().lower() for f in families if f and f.strip()}
        if not wanted:
            return self
        return self.narrow(
            AdmissionStage.WORKER_SCOPE,
            "outside_provider_family",
            lambda rid: route_provider_prefix(rid) in wanted,
            source="worker_scope",
        )

    def exclude_controller(self, identity: str | None) -> AdmittedSet:
        """Hard-exclude the active controller from worker admission.

        An unknown identity is recorded as ``unknown``; nothing is guessed.
        """
        if not identity or not identity.strip():
            return self._derive(
                self.records,
                "CONTROLLER_EXCLUDED:identity_unknown",
                controller_identity=CONTROLLER_IDENTITY_UNKNOWN,
            )
        canon = canonical_route_id(identity)
        narrowed = self.exclude(
            [canon],
            AdmissionStage.CONTROLLER_EXCLUDED,
            "active_controller_identity",
            source="controller_identity",
        )
        return narrowed._derive(narrowed.records, None, controller_identity=canon)

    def _derive(
        self,
        records: tuple[AdmissionRecord, ...],
        step: str | None,
        *,
        controller_identity: str | None = None,
    ) -> AdmittedSet:
        # Structural guard: a derivation can only keep or drop, never admit.
        before = self.ids
        after = frozenset(r.route_id for r in records if r.admitted)
        if not after <= before:
            raise AdmissionBypassError("AdmittedSet._derive", after - before)
        return _build_admitted_set(
            _MINT,
            records=records,
            generated_at=self.generated_at,
            sources=self.sources,
            controller_identity=controller_identity or self.controller_identity,
            narrowing=self.narrowing + ((step,) if step else ()),
            runtime_consulted=self.runtime_consulted,
        )

    # --------------------------------------------------------------- receipt
    def receipt(self) -> dict[str, Any]:
        body = {
            "schema": "verdict.admission/v1",
            "generated_at": self.generated_at,
            "sources": list(self.sources),
            "runtime_consulted": list(self.runtime_consulted),
            "controller_identity": self.controller_identity,
            "narrowing": list(self.narrowing),
            "admitted": sorted(self.ids),
            "candidates": [r.to_dict() for r in self.records],
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {**body, "digest": f"sha256:{digest}"}

    def write_receipt(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        # BOD-341: selection (and its confirmations) can now run concurrently
        # on worker threads, so concurrent writers to the same receipt path
        # must not collide on one shared tmp name and race os.replace.
        tmp = path.with_suffix(f"{path.suffix}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(self.receipt(), indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return path


def _connections_for(
    connections: Sequence[Mapping[str, Any]], names: Iterable[str]
) -> list[Mapping[str, Any]]:
    wanted = {n.lower() for n in names if n}
    return [c for c in connections if str(c.get("provider", "")).lower() in wanted]


def _account(connection: Mapping[str, Any]) -> str:
    return str(connection.get("account_id") or connection.get("id") or "").strip()


def _encoded_account(route_id: str, row: Mapping[str, Any]) -> str:
    parts = route_id.split("/")
    owned = str(row.get("owned_by") or "").lower()
    return parts[1] if len(parts) > 2 and owned.startswith(parts[0].lower() + "/") else ""


def _scoped_connections(
    connections: Sequence[Mapping[str, Any]], *, route_id: str, row: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """Restrict provider connections to active paths satisfying every inventory binding."""
    route_id = canonical_route_id(route_id)
    encoded = _encoded_account(route_id, row)
    provider = resolve_provider(str(row.get("owned_by") or route_provider_prefix(route_id)))
    codex = provider == "codex" or (encoded and route_provider_prefix(route_id) == "codex")
    active = [
        c
        for c in connections
        if c.get("isActive") is True
        and (not codex or resolve_provider(str(c.get("provider") or "")) == "codex")
    ]
    for binding, field in (
        (row.get("account_id"), "account_id"),
        (encoded, "encoded"),
        (row.get("workspace_id"), "workspace_id"),
        (row.get("subscription_pool_id"), "pool_id"),
        (row.get("pool_id"), "pool_id"),
    ):
        if not binding:
            continue
        forms = account_forms(str(binding))
        matches = []
        for conn in active:
            value = _account(conn) if field in {"account_id", "encoded"} else conn.get(field)
            if field == "pool_id":
                value = value or conn.get("subscription_pool_id")
            # Legacy pool/encoded markers can exist only in subscription evidence.
            if (
                not codex and not value and field in {"pool_id", "encoded", "workspace_id"}
            ) or forms & account_forms(str(value or "")):
                matches.append(conn)
        active = matches
    return active


def _connection_limit_until(
    connection: Mapping[str, Any], *, route_id: str, now: datetime
) -> datetime | None:
    """Latest applicable scoped window, independent of quota and runtime observations."""
    windows = connection.get("rate_limited_until") or {}
    if not isinstance(windows, Mapping):
        return datetime.max.replace(tzinfo=timezone.utc)
    route_id = canonical_route_id(route_id)
    model = route_id.rsplit("/", 1)[-1].lower()
    bucket = "spark" if "spark" in model or "bengalfox" in model else "codex"
    codex = resolve_provider(str(connection.get("provider") or "")) == "codex"
    latest = None
    for key, value in windows.items():
        if "/" in str(key) and canonical_route_id(str(key)) != route_id:
            continue
        if codex and key in ("codex", "spark") and key != bucket:
            continue
        # Unknown bare keys still apply. An unreadable expiry cannot prove recovery.
        until = _parse_iso(value) or datetime.max.replace(tzinfo=timezone.utc)
        if until > now and (latest is None or until > latest):
            latest = until
    return latest


def _quota_blocked_until(
    connection: Mapping[str, Any],
    *,
    route_id: str,
    now: datetime,
    last_success: datetime | None = None,
) -> datetime | None:
    if (
        resolve_provider(str(connection.get("provider") or "")) == "codex"
        and connection.get("rateLimitedUntil") is not None
        and connection.get("scope_type") not in {"model", "account", "provider", "pool"}
    ):
        return _parse_iso(connection.get("rateLimitedUntil")) or datetime.max.replace(
            tzinfo=timezone.utc
        )
    if connection.get("scope_id") and connection.get("scope_type") not in {
        "model",
        "account",
        "provider",
        "pool",
    }:
        return datetime.max.replace(tzinfo=timezone.utc)
    quota = QuotaEvidence.from_connection(connection)
    if quota.scope == "model" and (
        not quota.scope_id or canonical_route_id(quota.scope_id) != canonical_route_id(route_id)
    ):
        return None
    return quota.blocked_until(now, last_success)


RATE_LIMIT_COOLDOWN_CATEGORIES = frozenset({"rate_limited", "rate_limit", "quota_exhausted"})


def live_quota_refutes_rate_limit(
    connection: Mapping[str, Any], *, route_id: str, observed_at: Any, now: datetime
) -> bool:
    """The gateway tested this viable connection after the cooldown and measures quota left."""
    from verdict.orchestration.eligibility import quota_remaining

    cooled_at = observed_at if isinstance(observed_at, datetime) else _parse_iso(observed_at)
    tested_at = _parse_iso(connection.get("lastTested"))
    remaining = quota_remaining(connection, route_id)
    return (
        cooled_at is not None
        and tested_at is not None
        and cooled_at < tested_at <= now
        and remaining is not None
        and remaining > 0
        and _connection_is_viable(connection, route_id=route_id, now=now)
    )


def _connection_is_viable(connection: Mapping[str, Any], *, route_id: str, now: datetime) -> bool:
    """Positive viability for a connection that could serve ``route_id``.

    Absence of bad subscription evidence is not viability. A connection is
    viable only when it is active, its ``testStatus`` is not a known-bad
    status, and it carries no live rate-limit window for the route.
    """
    if connection.get("isActive") is not True:
        return False
    status = str(connection.get("testStatus", "") or "").strip().lower()
    if status in _BAD_TEST_STATUS:
        return False
    return (
        _connection_limit_until(connection, route_id=route_id, now=now) is None
        and _quota_blocked_until(connection, route_id=route_id, now=now) is None
    )


def _availability_blocker(
    route_obs: Sequence[RuntimeObservation],
    provider_obs: Sequence[RuntimeObservation],
    active: Sequence[Mapping[str, Any]],
    *,
    route_id: str,
    now: datetime,
    bound: bool,
    codex: bool,
) -> RuntimeObservation | None:
    """Last reset per account, first recovery across alternatives, then wider limits."""

    def recovery(obs: RuntimeObservation) -> datetime:
        return (
            _parse_iso(obs.until)
            or _parse_iso(obs.reset_at)
            or datetime.max.replace(tzinfo=timezone.utc)
        )

    wide = [o for o in route_obs if o.state in {"exhausted", "cooldown"}]
    scoped = []
    for obs in provider_obs:
        if obs.state not in {"exhausted", "cooldown"}:
            continue
        if (
            bound
            or not obs.account_id
            or obs.key.startswith("pool:")
            or obs.category in _AUTH_CATEGORIES | {"lockout", "payment", "permission_denied"}
        ):
            wide.append(obs)
        else:
            scoped.append(obs)
    if scoped:
        paths = []
        for conn in active:
            account = _account(conn)
            if not account or str(conn.get("testStatus") or "").strip().lower() in _BAD_TEST_STATUS:
                continue
            limits = [
                o
                for o in scoped
                if account in account_forms(o.account_id or "")
                or o.account_id in account_forms(account)
            ]
            if limits:
                paths.append(max(limits, key=recovery))
            elif _connection_is_viable(conn, route_id=route_id, now=now):
                if codex:
                    from verdict.orchestration.eligibility import quota_remaining

                    remaining = quota_remaining(conn, route_id)
                    if remaining is not None and remaining <= 0:
                        continue
                    if any(
                        c.get("authType") != conn.get("authType")
                        or bool(c.get("import_free_only")) != bool(conn.get("import_free_only"))
                        for c in active
                    ):
                        continue
                break  # This identified path is clear; only wider limits remain.
        else:
            wide.append(min(paths, key=recovery) if paths else max(scoped, key=recovery))
    return max(wide, key=recovery, default=None)


def _judge(
    route_id: str,
    row: Mapping[str, Any],
    connections: Sequence[Mapping[str, Any]],
    runtime: RuntimeEvidence,
    *,
    now: datetime,
    connections_source: str,
    required_capabilities: frozenset[str],
    min_context_tokens: int,
    deny: Callable[[str], str | None] | None,
) -> AdmissionRecord:
    owned = str(row.get("owned_by", "") or "").lower()
    prefix = route_provider_prefix(route_id)
    # Resolve owned_by aliases: the inventory may use a UI-internal name
    # (e.g. "devin-cli-agentic") that differs from the connection provider
    # string ("devin-cli").  The alias table bridges the gap.
    resolved = resolve_provider(owned) if owned else ""
    provider = resolved or owned or prefix
    codex = provider == "codex" or prefix == "codex"
    if codex:
        provider = "codex"
    stamp = _iso(now)

    def drop(stage: AdmissionStage, reason: str, source: str, **kw: Any) -> AdmissionRecord:
        return AdmissionRecord(
            route_id,
            provider,
            False,
            stage,
            reason,
            source,
            kw.get("observed_at", stamp),
            kw.get("health", "unknown"),
            kw.get("until"),
            kw.get("reset_at"),
        )

    if is_opaque(route_id) or owned == "combo":
        return drop(AdmissionStage.DISCOVERED, "opaque_route", "inventory")

    conns = _connections_for(connections, (resolved, owned, prefix))
    active = _scoped_connections(conns, route_id=route_id, row=row)
    if not active:
        # BOD-413: keyless providers that have a billing fact are entitled
        # even without an active connection record — they don't need auth.
        if provider:
            fact = lookup(provider, None)
            if fact is not None and fact.billing == BILLING_KEYLESS:
                return AdmissionRecord(
                    route_id,
                    provider,
                    True,
                    None,
                    "admitted_unverified",
                    connections_source,
                    stamp,
                    "unknown",
                )
        reason = "no_connection_evidence" if not conns else "no_active_account"
        return drop(AdmissionStage.ENTITLED, reason, connections_source)
    statuses = {str(c.get("testStatus", "") or "").strip().lower() for c in active}
    if statuses and statuses <= _BAD_TEST_STATUS:
        status = sorted(statuses)[0]
        return drop(
            AdmissionStage.ENTITLED,
            f"connection_status:{status}",
            connections_source,
            health=_state_for_category(status),
        )
    route_obs = tuple(
        obs
        for obs in runtime.for_key(f"route:{route_id}")
        if obs.state != "healthy"
        or obs.until is None
        or ((expires := _parse_iso(obs.until)) is not None and expires > now)
    )
    provider_obs_all = tuple(
        o for name in {provider, owned, prefix} if name for o in runtime.for_key(f"provider:{name}")
    )
    # Feed observed gateway cooldowns into the existing scoped admission path.
    # A usable sibling account can suppress an account cooldown, never a provider one.
    gateway_obs: list[RuntimeObservation] = []
    for conn in active:
        window = _connection_limit_until(conn, route_id=route_id, now=now)
        if window is not None:
            gateway_obs.append(
                RuntimeObservation(
                    f"provider:{provider}",
                    "exhausted",
                    "provider_rate_limited",
                    connections_source,
                    stamp,
                    _iso(window),
                    account_id=(
                        (_account(conn) or None)
                        if provider == "codex" and conn.get("scope_type") != "unknown"
                        else None
                    ),
                )
            )
    # A provider, pool or model block on another connection still governs
    # the bound account. Only account-scoped evidence narrows with the path.
    last_success = max(
        (
            success_at
            for o in route_obs
            if o.state in {"healthy", "success_hint"}
            # Passive rows are stamped at fetch time, not actual success time.
            if o.category != "passive_success"
            if (success_at := _parse_iso(o.observed_at)) is not None
        ),
        default=None,
    )
    for conn in conns:
        if conn.get("isActive") is not True:
            continue
        quota = QuotaEvidence.from_connection(conn)
        until = _quota_blocked_until(
            conn,
            route_id=route_id,
            now=now,
            last_success=last_success if provider != "codex" else None,
        )
        if until is None:
            continue
        if (
            provider == "codex"
            and conn.get("rateLimitedUntil") is not None
            and conn.get("scope_type") == "unknown"
        ):
            quota = replace(quota, scope="provider", scope_id=provider)
        if quota.scope == "model":
            key = f"route:{canonical_route_id(quota.scope_id or '')}"
        elif quota.scope == "account":
            key = f"account:{quota.scope_id or _account(conn)}"
        elif quota.scope == "pool":
            key = f"pool:{quota.scope_id or ''}"
        else:
            key = f"provider:{provider}"
        gateway_obs.append(
            RuntimeObservation(
                key,
                "cooldown",
                "rate_limit",
                quota.source,
                _iso(quota.observed_at) if quota.observed_at else None,
                _iso(until),
                pool_id=quota.scope_id if quota.scope == "pool" else None,
                account_id=quota.scope_id if quota.scope == "account" else None,
            )
        )
    route_obs += tuple(o for o in gateway_obs if o.key == f"route:{route_id}")
    provider_obs_all += tuple(
        o for o in gateway_obs if o.key.startswith(("provider:", "account:", "pool:"))
    )
    encoded_account = _encoded_account(route_id, row)
    markers = account_forms(str(row.get("subscription_pool_id") or row.get("pool_id") or ""))
    pool_markers = markers | (account_forms(pool_of(route_id)) if codex else set())
    bound = bool(markers or encoded_account or row.get("account_id") or row.get("workspace_id"))
    active_accounts = {form for c in active for form in account_forms(_account(c))}
    if not active_accounts and encoded_account:
        active_accounts.update(account_forms(encoded_account))
    active_workspaces = {
        form for c in active for form in account_forms(str(c.get("workspace_id") or ""))
    }
    active_pools = {
        form
        for c in active
        for form in account_forms(str(c.get("pool_id") or c.get("subscription_pool_id") or ""))
    }
    if provider == "codex":
        pools = pool_markers | {
            form
            for c in active
            for form in account_forms(str(c.get("pool_id") or c.get("subscription_pool_id") or ""))
        }
        for observation in runtime.observations:
            scope, _, name = observation.key.partition(":")
            if scope == "account" and account_forms(name) & active_accounts:
                provider_obs_all += (replace(observation, account_id=name),)
            elif scope == "pool" and account_forms(name) & pools:
                provider_obs_all += (replace(observation, pool_id=name),)
    provider_obs = tuple(
        o
        for o in provider_obs_all
        if (not o.account_id or account_forms(o.account_id) & active_accounts)
        and (
            not o.workspace_id
            or account_forms(o.workspace_id) & active_workspaces
            or (not active_workspaces and len(active) == 1)
        )
        and (
            not o.pool_id
            or (not codex and not markers)
            or account_forms(o.pool_id) & pool_markers
            or account_forms(o.pool_id) & active_pools
            or o.pool_id in route_id
        )
    )
    # BOD-407: a locally persisted provider rate-limit cooldown is refuted by
    # newer live evidence: the gateway tested an active, viable connection for
    # this provider after the cooldown was recorded and measures quota left.
    # Gateway-sourced cooldowns, auth/permission/payment blockers, untimed
    # cooldowns and unmeasured quota still block.
    provider_obs = tuple(
        o
        for o in provider_obs
        if o in gateway_obs
        or o.account_id
        or o.pool_id
        or o.workspace_id
        or o.state not in {"cooldown", "exhausted"}
        or o.category not in RATE_LIMIT_COOLDOWN_CATEGORIES
        or not any(
            live_quota_refutes_rate_limit(c, route_id=route_id, observed_at=o.observed_at, now=now)
            for c in active
        )
    )
    for obs in route_obs + provider_obs:
        if obs.state == "unauthorized":
            return drop(
                AdmissionStage.ENTITLED,
                obs.category,
                obs.source,
                observed_at=obs.observed_at,
                health=obs.state,
                until=obs.until,
                reset_at=obs.reset_at,
            )
    for obs in route_obs:
        if obs.state == "unhealthy":
            return drop(
                AdmissionStage.HEALTHY,
                obs.category,
                obs.source,
                observed_at=obs.observed_at,
                health=obs.state,
                until=obs.until,
            )
    blocker = _availability_blocker(
        route_obs,
        provider_obs,
        active,
        route_id=route_id,
        now=now,
        bound=bound,
        codex=provider == "codex",
    )
    if blocker is not None:
        return drop(
            AdmissionStage.AVAILABLE,
            blocker.category
            if blocker.category
            in {
                "subscription_exhaustion",
                "subscription_unknown",
                "provider_rate_limited",
                "rate_limit",
                "concurrency_limit",
                "provider_overload",
                "lockout",
                "payment",
            }
            else f"{blocker.state}:{blocker.category}",
            blocker.source,
            observed_at=blocker.observed_at,
            health=blocker.state,
            until=blocker.until,
            reset_at=blocker.reset_at,
        )

    # Unknown subscription headroom is admitted only for bounded confirmation;
    # unrelated healthy route evidence cannot make it launchable.
    unknown_subscription = next(
        (
            o
            for o in route_obs + provider_obs
            if o.category == "subscription_unknown"
            or (o.state == "unknown" and o.source.startswith("subscription_headroom:"))
        ),
        None,
    )
    if unknown_subscription is not None:
        return AdmissionRecord(
            route_id,
            provider,
            True,
            None,
            "subscription_unknown",
            unknown_subscription.source,
            unknown_subscription.observed_at,
            "unknown",
            unknown_subscription.until,
            unknown_subscription.reset_at,
        )

    if required_capabilities or min_context_tokens:
        caps = row.get("capabilities") or {}
        caps = caps if isinstance(caps, Mapping) else {}
        for needed in sorted(required_capabilities):
            key = {"tools": "tool_calling"}.get(needed, needed)
            if caps.get(key) is not True:
                return drop(AdmissionStage.CAPABILITY, f"missing_capability:{needed}", "inventory")
        context = int(row.get("max_input_tokens") or row.get("context_length") or 0)
        if context < min_context_tokens:
            return drop(AdmissionStage.CAPABILITY, "insufficient_context", "inventory")

    if deny is not None:
        denied = deny(route_id)
        if denied:
            return drop(AdmissionStage.POLICY, denied, "policy")

    blocked_accounts = {
        form
        for o in provider_obs
        if o.state in {"exhausted", "cooldown"} and o.account_id
        for form in account_forms(o.account_id)
    }
    healthy = [
        o
        for o in route_obs + provider_obs
        if o.state == "healthy"
        and not (o.account_id and account_forms(o.account_id) & blocked_accounts)
    ]
    if healthy:
        latest = healthy[-1]
        return AdmissionRecord(
            route_id, provider, True, None, "admitted", latest.source, latest.observed_at, "healthy"
        )
    # No runtime truth: admitted for a bounded probe, explicitly unknown.
    return AdmissionRecord(
        route_id, provider, True, None, "admitted_unverified", connections_source, stamp, "unknown"
    )


def admit(
    inventory_rows: Sequence[Mapping[str, Any]] | None,
    connections: Sequence[Mapping[str, Any]] | None,
    runtime: RuntimeEvidence | None,
    *,
    now: datetime,
    require_runtime: bool = True,
    inventory_source: str = "omniroute:/v1/models",
    connections_source: str = "omniroute:/api/providers",
    required_capabilities: frozenset[str] = frozenset(),
    min_context_tokens: int = 0,
    deny: Callable[[str], str | None] | None = None,
    subscription_snapshots: Sequence[CapacitySnapshot] | None = None,
    subscription_freshness_ttl_seconds: float = DEFAULT_SUBSCRIPTION_FRESHNESS_TTL_SECONDS,
) -> AdmittedSet:
    """Build the canonical admitted set from live evidence.

    Raises ``AdmissionUnavailableError`` when inventory or connections are
    missing, or when ``require_runtime`` is set and no runtime evidence object
    was supplied. There is no catalog-only fallback.

    Runtime sources marked ``:absent`` were not consulted. When none was
    consulted, every admitted route is ``admitted_unverified`` / ``unknown``
    and ``runtime_consulted`` is empty: nothing is launchable until a bounded
    live confirmation for that exact route succeeds.
    """
    if inventory_rows is None:
        raise AdmissionUnavailableError("live_inventory_unavailable", inventory_source)
    if connections is None:
        raise AdmissionUnavailableError("connection_evidence_unavailable", connections_source)
    if (
        runtime is None
        and require_runtime
        and not subscription_snapshots
        and not any("/subscription/" in str(r.get("id", "")) for r in inventory_rows)
    ):
        raise AdmissionUnavailableError(
            "runtime_evidence_unavailable", "no runtime health/cooldown/quota source"
        )
    evidence = runtime or RuntimeEvidence()
    if subscription_snapshots:
        # Subscription observations are part of the canonical evidence object,
        # not a downstream advisory check.  Stale snapshots are omitted by the
        # projector and therefore cannot overwrite fresh route evidence.
        subscription_rows, subscription_sources = subscription_observations(
            subscription_snapshots,
            now=now,
            freshness_ttl_seconds=subscription_freshness_ttl_seconds,
        )
        subscription_evidence = RuntimeEvidence(
            observations=tuple(
                RuntimeObservation(
                    key=row["key"],
                    state=row["state"],
                    category=row["category"],
                    source=row["source"],
                    observed_at=row.get("observed_at"),
                    until=row.get("until"),
                    pool_id=row.get("pool_id"),
                    reset_at=row.get("reset_at"),
                    provider_id=row.get("provider_id"),
                    account_id=row.get("account_id"),
                    workspace_id=row.get("workspace_id"),
                )
                for row in subscription_rows
            ),
            sources=subscription_sources,
        )
        evidence = evidence.merged(subscription_evidence)
    rows: dict[str, Mapping[str, Any]] = {}
    for row in inventory_rows:
        rid = row.get("id")
        if isinstance(rid, str) and rid.strip():
            rows.setdefault(canonical_route_id(rid), row)
    records = tuple(
        _judge(
            rid,
            rows[rid],
            list(connections),
            evidence,
            now=now,
            connections_source=connections_source,
            required_capabilities=frozenset(required_capabilities),
            min_context_tokens=min_context_tokens,
            deny=deny,
        )
        for rid in sorted(rows)
    )
    return _build_admitted_set(
        _MINT,
        records=records,
        generated_at=_iso(now),
        sources=tuple(dict.fromkeys((inventory_source, connections_source, *evidence.sources))),
        runtime_consulted=evidence.consulted,
    )


def active_controller_route(env: Mapping[str, str] | None = None) -> str | None:
    """Active controller identity exported by the supervisor, or None if unknown."""
    value = (env if env is not None else os.environ).get(ACTIVE_CONTROLLER_ENV, "")
    value = value.strip()
    return value or None


def default_runtime_evidence(
    *, now: datetime, state_dir: Path | None = None, ladder_state: Path | None = None
) -> RuntimeEvidence:
    """Local persisted runtime evidence: ladder health/cooldowns + worker HealthCache.

    ``ladder_state`` names the ladder state file the caller actually uses
    (for example a ``--state-file`` or a per-run chaos file). It defaults to
    ``orchestration-health.json`` in ``state_dir``.
    """
    base = state_dir or verdict_home()
    ladder = ladder_state or (base / "orchestration-health.json")
    return (
        evidence_from_ladder_state(ladder, now=now)
        .merged(evidence_from_health_cache(base / "subagent-health.json", now=now))
        # BOD-292: merge NEGATIVE-ONLY at-rest probe evidence (unexpired route
        # negatives + scoped cooldowns). All positives are omitted; exact launch
        # confirmation stays mandatory. Read from ``base`` so a test ``state_dir``
        # fully controls hermeticity (the env cache override is not consulted here).
        .merged(evidence_from_at_rest_health_cache(base / "health-cache.json", now=now))
    )


def load_live_admission(
    gateway: str,
    *,
    now: datetime,
    api_key: str | None = None,
    state_dir: Path | None = None,
    inventory_rows: Sequence[Mapping[str, Any]] | None = None,
    timeout: float = 30,
    required_capabilities: frozenset[str] = frozenset(),
    min_context_tokens: int = 0,
) -> AdmittedSet:
    """Read-only live admission against an OmniRoute gateway (GET only).

    When the caller knows the task requirements, pass them so CAPABILITY drops
    appear in the canonical receipt.

    Any fetch failure is ``AdmissionUnavailableError``: authoritative callers
    fail closed instead of falling back to catalog truth.
    """
    from verdict.omniroute_health import load_omniroute_health
    from verdict.orchestration.run import fetch_connections, fetch_inventory

    base = gateway.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    try:
        rows = (
            list(inventory_rows)
            if inventory_rows is not None
            else fetch_inventory(base, api_key=api_key, timeout=timeout)
        )
    except Exception as exc:
        raise AdmissionUnavailableError("live_inventory_unavailable", str(exc)[:200]) from exc
    try:
        connections = fetch_connections(base, api_key=api_key, timeout=timeout)
    except Exception as exc:
        raise AdmissionUnavailableError("connection_evidence_unavailable", str(exc)[:200]) from exc
    return admit(
        rows,
        connections,
        default_runtime_evidence(now=now, state_dir=state_dir).merged(
            load_omniroute_health(base, api_key=api_key, now=now, timeout=timeout)
        ),
        now=now,
        required_capabilities=required_capabilities,
        min_context_tokens=min_context_tokens,
    )


__all__ = [
    "ACTIVE_CONTROLLER_ENV",
    "CONTROLLER_IDENTITY_UNKNOWN",
    "AdmissionBypassError",
    "AdmissionRecord",
    "AdmissionStage",
    "AdmissionUnavailableError",
    "AdmittedSet",
    "RuntimeEvidence",
    "RuntimeObservation",
    "active_controller_route",
    "admit",
    "canonical_route_id",
    "default_runtime_evidence",
    "evidence_from_at_rest_health_cache",
    "evidence_from_health_cache",
    "evidence_from_ladder_state",
    "evidence_from_quota_rows",
    "is_opaque",
    "load_live_admission",
]
