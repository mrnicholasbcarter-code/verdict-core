"""File-backed route health cache with three states and per-provider buckets.

This is the single store the prove-at-rest prober writes. The selection ladder
does not read it yet (Story 3). Readers use ``lookup`` and ``healthy_routes``.

States
------
``fresh``     checked inside the fresh window and healthy.
``stale``     past the fresh window but still inside the usable window.
``negative``  a failed probe whose ``until`` has not elapsed.
A route with no entry, or a negative whose ``until`` has elapsed, is
``unprobed``. ``unprobed`` is never healthy.

TTL policy (pure functions in ``ttl_for`` / ``next_backoff_seconds``)
----------------------------------------------------------------------
- healthy evidence: configurable fresh lifetime, 6 h by default (bounded to 60 s..48 h), then 20 min stale grace;
- dispatch permits: independently capped at 10 min;
- 429: ``Retry-After`` when given, otherwise 60 s;
- 5xx / timeout: 60 s, doubling on each consecutive failure, capped at 15 min;
- 401 / 402 / 403 / 404 / 410 / catalog_stale: 6 h, growing to 24 h;
- half-open success: the next backoff is half the previous one.

A half-open negative is a negative entry whose ``until`` is at or before
``now``. Probing it and succeeding halves the backoff instead of clearing it
to the healthy window only when the success is a recovery from failure; a
clean healthy result always uses the healthy window.

The store is one JSON file. Writers take an ``fcntl`` exclusive lock and
replace the file atomically. SQLite is not used: one daemon is the writer and
JSON contention is not measurable.

Buckets
-------
One sliding-window token bucket per provider (or ``provider/pool``). The
window defaults to 10 requests per 60 s and is overridable per provider.
A 429 zeroes the bucket until ``Retry-After``. Real calls decrement it
through ``consume``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import stat
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from verdict.orchestration.contracts import CapacityClass
from verdict.paths import verdict_home

HEALTH_CACHE_SCHEMA_VERSION = "1"

STATE_FRESH = "fresh"
STATE_STALE = "stale"
STATE_NEGATIVE = "negative"
STATE_UNPROBED = "unprobed"
_STORED_STATES = frozenset({STATE_FRESH, STATE_STALE, STATE_NEGATIVE})

CATEGORY_OK = "ok"
CATEGORY_RATE_LIMITED = "rate_limited"
CATEGORY_TIMEOUT = "timeout"
CATEGORY_UPSTREAM = "upstream"
CATEGORY_AUTH = "authentication"
CATEGORY_PAYMENT = "payment_required"
CATEGORY_PERMISSION = "permission"
CATEGORY_NOT_FOUND = "not_found"
CATEGORY_GONE = "gone"
CATEGORY_CATALOG_STALE = "catalog_stale"
CATEGORY_MODEL_MISMATCH = "model_mismatch"

# Status codes whose failure is about the account or the catalog, not a blip.
_LONG_TTL_STATUSES = frozenset({401, 402, 403, 404, 410})
_LONG_TTL_CATEGORIES = frozenset(
    {
        CATEGORY_AUTH,
        CATEGORY_PAYMENT,
        CATEGORY_PERMISSION,
        CATEGORY_NOT_FOUND,
        CATEGORY_GONE,
        CATEGORY_CATALOG_STALE,
    }
)

DEFAULT_EVIDENCE_FRESH_SECONDS = 6 * 60 * 60.0
MIN_EVIDENCE_FRESH_SECONDS = 60.0
MAX_EVIDENCE_FRESH_SECONDS = 48 * 60 * 60.0


def _evidence_fresh_seconds() -> float:
    raw = os.getenv("VERDICT_EVIDENCE_FRESH_SECONDS")
    if raw and raw.strip():
        try:
            value = float(raw.strip())
            if math.isfinite(value):
                return min(MAX_EVIDENCE_FRESH_SECONDS, max(MIN_EVIDENCE_FRESH_SECONDS, value))
        except ValueError:
            pass
    return DEFAULT_EVIDENCE_FRESH_SECONDS


EVIDENCE_FRESH_SECONDS = _evidence_fresh_seconds()
# Backward-compatible public name; it means healthy-evidence freshness only.
FRESH_SECONDS = EVIDENCE_FRESH_SECONDS
USABLE_STALE_GRACE_SECONDS = 1200.0
USABLE_SECONDS = EVIDENCE_FRESH_SECONDS + USABLE_STALE_GRACE_SECONDS
PERMIT_PROOF_MAX_VALIDITY_SECONDS = 600.0

# Multi-turn tool use is a stable model property; current liveness is gated
# separately at HEALTHY. One constant sets both how long a probe-based agentic
# PASS qualifies a route and how often the prober re-runs the agentic probe.
AGENTIC_PROBE_TTL_SECONDS = 24 * 3600.0
# #1466: a route whose agentic probe failed is unlisted until this many later
# 3-turn probe passes, each started strictly after the failure.
AGENTIC_RECOVERY_PASSES = 2
# Failures that are not the model's tool behaviour. They neither start nor reset
# recovery; every other category (including unknown ones) counts.
AGENTIC_RECOVERY_IGNORED_CATEGORIES: frozenset[str] = frozenset(
    {
        "rate_limited",
        "authentication",
        "payment_required",
        "permission",
        "not_found",
        "gone",
        "catalog_stale",
        "model_mismatch",
    }
)
AGENTIC_FAILURE_SOURCE_PROBE = "agentic_probe"
AGENTIC_FAILURE_SOURCE_ACCEPTANCE = "acceptance_independent_check"
AGENTIC_FAILURE_SOURCE_LEGACY = "legacy_agentic_failure"
# The minimal entry for a route with no entry carries this ``checked_at`` (D6): older
# than any probe, so it cannot supersede one in flight.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
RATE_LIMIT_SECONDS = 60.0
TRANSIENT_BASE_SECONDS = 60.0
TRANSIENT_CAP_SECONDS = 900.0
LONG_BASE_SECONDS = 6 * 3600.0
LONG_CAP_SECONDS = 24 * 3600.0

# BOD-433/S03 dispatch permits. A commit only consumes a proof whose deadline
# is still ahead of ``now`` (basic proof expires at its deadline, equality
# included) and no further ahead than the independent 10-minute permit window.
PERMIT_STATE_MAYBE_SENT = "maybe_sent"

DEFAULT_BUCKET_CAPACITY = 10
DEFAULT_BUCKET_WINDOW_SECONDS = 60.0

ENV_CACHE_PATH = "VERDICT_HEALTH_CACHE"

EVIDENCE_SOURCE_TRAFFIC = "omniroute_traffic"
EVIDENCE_SOURCE_WEBHOOK = "omniroute_webhook"
# Gateway and Verdict clocks may disagree slightly; anything further ahead is not evidence.
PASSIVE_CLOCK_SKEW_SECONDS = 60.0


class HealthCacheError(ValueError):
    """Raised when cache state or inputs violate the contract."""


class HealthCacheLockTimeoutError(TimeoutError):
    """Typed failure: no cache mutation ran because the lock wait expired."""

    reason = "lock_timeout"


LOCK_POLL_CAP = 40
LOCK_WAIT_SECONDS = 2.0
LOCK_POLL_SECONDS = 0.05


def _acquire_cache_lock(
    fd: int,
    *,
    deadline: float | None,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    start = monotonic()
    end = (
        min(start + LOCK_WAIT_SECONDS, deadline)
        if deadline is not None
        else start + LOCK_WAIT_SECONDS
    )
    poll_cap = min(LOCK_POLL_CAP, max(1, math.ceil((end - start) / LOCK_POLL_SECONDS) + 1))
    for poll in range(poll_cap):
        if monotonic() >= end:
            break
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if monotonic() >= end:
                fcntl.flock(fd, fcntl.LOCK_UN)
                break
            return
        except BlockingIOError:
            if poll + 1 < poll_cap:
                sleep(min(LOCK_POLL_SECONDS, max(0.0, end - monotonic())))
    raise HealthCacheLockTimeoutError("lock_timeout")


def default_cache_path() -> Path:
    """``VERDICT_HEALTH_CACHE``, else ``$VERDICT_HOME/health-cache.json``, else ``~/.verdict``.

    Every writer and reader must resolve the same file: the verified-refresh
    job and admission already honour ``VERDICT_HOME``, so the ladder must too
    (an isolated home, as in CI certification, otherwise reads ``~/.verdict``).
    """
    configured = os.getenv(ENV_CACHE_PATH)
    if configured and configured.strip():
        return Path(configured).expanduser().resolve()
    return (verdict_home() / "health-cache.json").resolve()


def _aware(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise HealthCacheError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def format_datetime(value: datetime) -> str:
    """Stable UTC ISO-8601 with a ``Z`` suffix."""
    return _aware(value, "timestamp").isoformat().replace("+00:00", "Z")


def parse_datetime(value: Any, field_name: str) -> datetime:
    """Parse an ISO-8601 timestamp. Naive values are rejected."""
    if not isinstance(value, str) or not value.strip():
        raise HealthCacheError(f"{field_name} must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HealthCacheError(f"{field_name} is not a valid timestamp") from exc
    return _aware(parsed, field_name)


# ---------------------------------------------------------------------------
# Pure TTL math
# ---------------------------------------------------------------------------


def is_long_negative(category: str, http_status: int | None) -> bool:
    """Auth, payment, permission and catalog failures use the long TTL."""
    if http_status in _LONG_TTL_STATUSES:
        return True
    return category in _LONG_TTL_CATEGORIES


def negative_seconds(
    category: str,
    *,
    http_status: int | None = None,
    retry_after_seconds: float | None = None,
    consecutive_failures: int = 1,
) -> float:
    """How long a failed probe stays negative before it is half-open.

    ``consecutive_failures`` counts the failure being recorded (1 on the
    first failure).
    """
    failures = max(1, int(consecutive_failures))
    if category == CATEGORY_RATE_LIMITED or http_status == 429:
        if retry_after_seconds is not None and retry_after_seconds > 0:
            return float(retry_after_seconds)
        return RATE_LIMIT_SECONDS
    if is_long_negative(category, http_status):
        return _capped(LONG_BASE_SECONDS, failures, LONG_CAP_SECONDS)
    return _capped(TRANSIENT_BASE_SECONDS, failures, TRANSIENT_CAP_SECONDS)


def _capped(base: float, failures: int, cap: float) -> float:
    grown = base * float(2 ** (failures - 1))
    if grown > cap:
        return cap
    return grown


def next_backoff_seconds(previous_seconds: float) -> float:
    """Half-open success shrinks the backoff (Envoy-style), floor 60 s."""
    if previous_seconds <= 0:
        return TRANSIENT_BASE_SECONDS
    return max(TRANSIENT_BASE_SECONDS, previous_seconds / 2.0)


def usable_until(checked_at: datetime) -> datetime:
    """End of the usable-stale window for a healthy check."""
    return _aware(checked_at, "checked_at") + timedelta(seconds=USABLE_SECONDS)


def classify_state(*, healthy: bool, checked_at: datetime, until: datetime, now: datetime) -> str:
    """Map a stored entry onto ``fresh``, ``stale``, ``negative`` or ``unprobed``.

    A healthy entry is fresh for the configured evidence lifetime. A negative entry stays negative
    until ``until``, then becomes unprobed (half-open: eligible to probe,
    not healthy).
    """
    checked = _aware(checked_at, "checked_at")
    deadline = _aware(until, "until")
    current = _aware(now, "now")
    if healthy:
        if current < checked + timedelta(seconds=EVIDENCE_FRESH_SECONDS):
            return STATE_FRESH
        if current < checked + timedelta(seconds=USABLE_SECONDS):
            return STATE_STALE
        return STATE_UNPROBED
    if current < deadline:
        return STATE_NEGATIVE
    return STATE_UNPROBED


# ---------------------------------------------------------------------------
# Entries and buckets
# ---------------------------------------------------------------------------


class _FrozenList(tuple):  # type: ignore[type-arg]
    """A JSON array held as a hashable tuple."""

    __slots__ = ()


class _FrozenMap(tuple):  # type: ignore[type-arg]
    """A JSON object held as a hashable tuple of key and value pairs."""

    __slots__ = ()


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _FrozenMap((str(key), _freeze(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return _FrozenList(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, _FrozenMap):
        return {key: _thaw(item) for key, item in value}
    if isinstance(value, _FrozenList):
        return [_thaw(item) for item in value]
    return value


_HEALTH_ENTRY_KEYS = frozenset(
    {
        "route_id",
        "write_revision",
        "category",
        "checked_at",
        "until",
        "consecutive_failures",
        "chat_ok",
        "tool_ok",
        "healthy",
        "latency_ms",
        "pool",
        "capacity_evidence",
        "http_status",
        "identity",
        "probe_class",
        "agentic_ok",
        "session_agentic_ok",
        "session_agentic_at",
        "agentic_source",
        "agentic_child_id",
        "agentic_checked_at",
        "last_success_at",
        "last_failure_at",
        "failure_scope",
        "feedback_source",
        "feedback_category",
        "feedback_turn_count",
        "feedback_turns_source",
        "feedback_provenance",
        "evidence_source",
        "agentic_recovering",
        "agentic_pass_streak",
        "agentic_failure_at",
        "agentic_failure_source",
    }
)


def _stored_recovery(
    value: Mapping[str, Any], agentic_checked_at: datetime | None = None
) -> tuple[bool, int, datetime | None, str | None] | None:
    """The stored recovery fields, or ``None`` when absent or not trustworthy.

    A wrongly typed ``agentic_recovering`` is read as if the key were absent, so the
    caller classifies the entry from its category (D8). A valid stored ``true`` with a
    malformed sibling field fails CLOSED: the entry stays recovering with streak 0, its
    failure at the proof's own time (the epoch when there is none) and the legacy source.
    It is never reclassified by category. Never raises.
    """
    recovering = value.get("agentic_recovering")
    if not isinstance(recovering, bool):
        return None

    def untrusted() -> tuple[bool, int, datetime | None, str | None] | None:
        if not recovering:
            return None
        return (
            True,
            0,
            agentic_checked_at or datetime(1970, 1, 1, tzinfo=timezone.utc),
            AGENTIC_FAILURE_SOURCE_LEGACY,
        )

    streak = value.get("agentic_pass_streak", 0)
    if isinstance(streak, bool) or not isinstance(streak, int) or streak < 0:
        return untrusted()
    failure_at: datetime | None = None
    raw_at = value.get("agentic_failure_at")
    if raw_at is not None:
        try:
            failure_at = parse_datetime(raw_at, "agentic_failure_at")
        except HealthCacheError:
            return untrusted()
    source = value.get("agentic_failure_source")
    if source is not None and not isinstance(source, str):
        return untrusted()
    if recovering and failure_at is None:
        return untrusted()
    return recovering, streak, failure_at, source


def _classify_legacy_recovery(
    *, agentic_ok: bool, agentic_checked_at: datetime | None, category: str
) -> tuple[bool, int, datetime | None, str | None]:
    """D8: classify an entry stored without recovery fields, once, at load."""
    if (
        not agentic_ok
        and agentic_checked_at is not None
        and category not in AGENTIC_RECOVERY_IGNORED_CATEGORIES
    ):
        return True, 0, agentic_checked_at, AGENTIC_FAILURE_SOURCE_LEGACY
    return False, 0, None, None


def _recovery_after_probe(
    previous: HealthEntry | None, result: ProbeResult | None, current: datetime
) -> dict[str, Any]:
    """The recovery fields after one probe result (D2, D3).

    Only a 3-turn agentic result moves the state: a pass counts when it started
    strictly after the recorded failure; a failure whose category is not ignored
    starts or restarts recovery and only ever moves the failure time forward.
    """
    recovering = previous.agentic_recovering if previous else False
    streak = previous.agentic_pass_streak if previous else 0
    failure_at = previous.agentic_failure_at if previous else None
    source = previous.agentic_failure_source if previous else None
    if result is not None and result.probe_class == "agentic":
        if result.agentic_ok:
            if recovering and failure_at is not None and current > failure_at:
                streak += 1
                if streak >= AGENTIC_RECOVERY_PASSES:
                    recovering, streak, failure_at, source = False, 0, None, None
        elif result.category not in AGENTIC_RECOVERY_IGNORED_CATEGORIES:
            if failure_at is None or current > failure_at:
                failure_at = current
                source = AGENTIC_FAILURE_SOURCE_PROBE
            recovering, streak = True, 0
    return {
        "agentic_recovering": recovering,
        "agentic_pass_streak": streak,
        "agentic_failure_at": failure_at,
        "agentic_failure_source": source,
    }


@dataclass(frozen=True)
class HealthEntry:
    """One route's stored probe result. ``state`` is derived at read time."""

    route_id: str
    category: str
    checked_at: datetime
    until: datetime
    consecutive_failures: int
    chat_ok: bool
    tool_ok: bool
    latency_ms: float | None = None
    pool: str | None = None
    capacity_evidence: str | None = None
    http_status: int | None = None
    healthy: bool = False
    # Defect 5 fix: "not_reported" when the gateway did not echo the model id;
    # "verified" when the reported id matched.  Empty string means unknown/legacy.
    identity: str = ""
    probe_class: str = "single_call"  # "agentic" | "single_call"
    agentic_ok: bool = False  # True only when a 3-turn agentic probe passed
    agentic_checked_at: datetime | None = None  # when the last agentic probe ran
    # BOD-292 additive schema-1 fields. Old readers ignore them; new readers
    # accept their absence (both default to ``None``).
    # ``last_success_at`` keeps the most recent validated healthy time even
    # after a later failure overwrites ``checked_at``. It is never invented
    # from inventory or a lower-trust hint.
    last_success_at: datetime | None = None
    # Retained across recovery so a pre-failure proof cannot authorize later.
    last_failure_at: datetime | None = None
    # ``failure_scope`` records the canonical blast radius of a failure
    # ("route" | "provider" | "pool" | "account") so a sibling-row reader can
    # tell a route-local diagnostic failure from a provider-scoped blocker.
    failure_scope: str | None = None
    session_agentic_ok: bool | None = None
    session_agentic_at: datetime | None = None
    agentic_source: str | None = None
    agentic_child_id: str | None = None
    write_revision: int = 0  # allocated only under the shared writer lock
    # BOD-304: negative availability evidence from a real worker terminal.
    # Missing turns stay explicit unknown; provenance contains only an opaque digest.
    feedback_source: str | None = None
    feedback_category: str | None = None
    feedback_turn_count: int | None = None
    feedback_turns_source: str | None = None
    feedback_provenance: str | None = None
    # Passive evidence (OmniRoute traffic or webhook) instead of a Verdict
    # probe; ``None`` for probe and feedback entries.
    evidence_source: str | None = None
    # #1466 agentic recovery. A failed agentic probe unlists a FREE/UNKNOWN route
    # until ``AGENTIC_RECOVERY_PASSES`` later probe passes. In memory the flag is a
    # plain bool; "absent" exists only in a stored file (see ``from_dict``).
    agentic_recovering: bool = False
    agentic_pass_streak: int = 0
    agentic_failure_at: datetime | None = None
    agentic_failure_source: str | None = None
    # Keys a newer writer stored that this version does not know, kept so a
    # round trip does not drop them. A tuple of key and value pairs (hashable).
    extra_fields: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.route_id, str) or not self.route_id.strip():
            raise HealthCacheError("route_id must be non-empty")
        if self.consecutive_failures < 0:
            raise HealthCacheError("consecutive_failures must be >= 0")
        _aware(self.checked_at, "checked_at")
        _aware(self.until, "until")
        if self.agentic_checked_at is not None:
            _aware(self.agentic_checked_at, "agentic_checked_at")
        if self.last_success_at is not None:
            _aware(self.last_success_at, "last_success_at")
        if self.last_failure_at is not None:
            _aware(self.last_failure_at, "last_failure_at")
        if self.agentic_failure_at is not None:
            _aware(self.agentic_failure_at, "agentic_failure_at")

    def state_at(self, now: datetime) -> str:
        return classify_state(
            healthy=self.healthy, checked_at=self.checked_at, until=self.until, now=now
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "route_id": self.route_id,
            "write_revision": self.write_revision,
            "category": self.category,
            "checked_at": format_datetime(self.checked_at),
            "until": format_datetime(self.until),
            "consecutive_failures": self.consecutive_failures,
            "chat_ok": self.chat_ok,
            "tool_ok": self.tool_ok,
            "healthy": self.healthy,
        }
        if self.latency_ms is not None:
            payload["latency_ms"] = self.latency_ms
        if self.pool is not None:
            payload["pool"] = self.pool
        if self.capacity_evidence is not None:
            payload["capacity_evidence"] = self.capacity_evidence
        if self.http_status is not None:
            payload["http_status"] = self.http_status
        if self.identity:
            payload["identity"] = self.identity
        payload["probe_class"] = self.probe_class
        payload["agentic_ok"] = self.agentic_ok
        if self.session_agentic_at is not None:
            payload["session_agentic_at"] = format_datetime(self.session_agentic_at)
            payload["session_agentic_ok"] = self.session_agentic_ok
        if self.agentic_source is not None:
            payload["agentic_source"] = self.agentic_source
        if self.agentic_child_id is not None:
            payload["agentic_child_id"] = self.agentic_child_id
        if self.agentic_checked_at is not None:
            payload["agentic_checked_at"] = format_datetime(self.agentic_checked_at)
        if self.last_success_at is not None:
            payload["last_success_at"] = format_datetime(self.last_success_at)
        if self.last_failure_at is not None:
            payload["last_failure_at"] = format_datetime(self.last_failure_at)
        if self.failure_scope is not None:
            payload["failure_scope"] = self.failure_scope
        if self.feedback_source is not None:
            payload["feedback_source"] = self.feedback_source
            payload["feedback_category"] = self.feedback_category
            payload["feedback_turn_count"] = self.feedback_turn_count
            payload["feedback_turns_source"] = self.feedback_turns_source or "unknown"
            payload["feedback_provenance"] = self.feedback_provenance
        if self.evidence_source is not None:
            payload["evidence_source"] = self.evidence_source
        payload["agentic_recovering"] = self.agentic_recovering
        payload["agentic_pass_streak"] = self.agentic_pass_streak
        if self.agentic_failure_at is not None:
            payload["agentic_failure_at"] = format_datetime(self.agentic_failure_at)
        if self.agentic_failure_source is not None:
            payload["agentic_failure_source"] = self.agentic_failure_source
        for key, value in self.extra_fields:
            payload.setdefault(key, _thaw(value))
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> HealthEntry:
        if not isinstance(value, Mapping):
            raise HealthCacheError("health entry must be a mapping")
        route_id = value.get("route_id")
        if not isinstance(route_id, str):
            raise HealthCacheError("route_id is required")
        http_status = value.get("http_status")
        latency = value.get("latency_ms")
        agentic_ok = value.get("agentic_ok") is True
        agentic_checked_at = (
            parse_datetime(value["agentic_checked_at"], "agentic_checked_at")
            if value.get("agentic_checked_at")
            else None
        )
        recovery = _stored_recovery(value, agentic_checked_at) or _classify_legacy_recovery(
            agentic_ok=agentic_ok,
            agentic_checked_at=agentic_checked_at,
            category=str(value.get("category") or ""),
        )
        extra = tuple(
            (str(key), _freeze(item))
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if key not in _HEALTH_ENTRY_KEYS
        )
        return cls(
            route_id=route_id,
            write_revision=int(value.get("write_revision") or 0),
            category=str(value.get("category") or ""),
            checked_at=parse_datetime(value.get("checked_at"), "checked_at"),
            until=parse_datetime(value.get("until"), "until"),
            consecutive_failures=int(value.get("consecutive_failures") or 0),
            chat_ok=value.get("chat_ok") is True,
            tool_ok=value.get("tool_ok") is True,
            latency_ms=float(latency) if isinstance(latency, (int, float)) else None,
            pool=value.get("pool") if isinstance(value.get("pool"), str) else None,
            capacity_evidence=(
                value.get("capacity_evidence")
                if isinstance(value.get("capacity_evidence"), str)
                else None
            ),
            http_status=int(http_status) if isinstance(http_status, int) else None,
            healthy=value.get("healthy") is True,
            identity=str(value.get("identity") or ""),
            probe_class=str(value.get("probe_class") or "single_call"),
            agentic_ok=agentic_ok,
            session_agentic_ok=value.get("session_agentic_ok"),
            session_agentic_at=(
                parse_datetime(value["session_agentic_at"], "session_agentic_at")
                if value.get("session_agentic_at")
                else None
            ),
            agentic_source=value.get("agentic_source"),
            agentic_child_id=value.get("agentic_child_id"),
            agentic_checked_at=agentic_checked_at,
            last_success_at=(
                parse_datetime(value["last_success_at"], "last_success_at")
                if value.get("last_success_at")
                else None
            ),
            last_failure_at=(
                parse_datetime(value["last_failure_at"], "last_failure_at")
                if value.get("last_failure_at")
                else None
            ),
            failure_scope=(
                str(value["failure_scope"])
                if isinstance(value.get("failure_scope"), str) and value["failure_scope"].strip()
                else None
            ),
            feedback_source=value.get("feedback_source"),
            feedback_category=value.get("feedback_category"),
            feedback_turn_count=value.get("feedback_turn_count"),
            feedback_turns_source=value.get("feedback_turns_source"),
            feedback_provenance=value.get("feedback_provenance"),
            evidence_source=(
                value["evidence_source"] if isinstance(value.get("evidence_source"), str) else None
            ),
            agentic_recovering=recovery[0],
            agentic_pass_streak=recovery[1],
            agentic_failure_at=recovery[2],
            agentic_failure_source=recovery[3],
            extra_fields=extra,
        )


def agentic_recovery_applies(
    entry: HealthEntry | None, capacity_class: CapacityClass | str
) -> bool:
    """True when ``entry`` is recovering and the route is FREE or UNKNOWN (D4).

    The single decision every reader uses. Recovery is stored data; the agentic
    gate's own scope (FREE and UNKNOWN) decides whether it acts, so a recovering
    SUBSCRIPTION or METERED route never changes because of it. Accepts the enum
    or its string value; an unrecognised string raises ``ValueError`` rather than
    being read as some class.
    """
    capacity = CapacityClass(capacity_class)
    if entry is None or not entry.agentic_recovering:
        return False
    return capacity in {CapacityClass.FREE, CapacityClass.UNKNOWN}


def agentic_capability(
    entry: HealthEntry | None, now: datetime, capacity_class: CapacityClass | str
) -> dict[str, Any]:
    """Capability is longer-lived session proof or the legacy short probe proof.

    ``capacity_class`` is required (D1): a recovering FREE or UNKNOWN entry is not
    qualified and carries its recovery progress; every other route keeps today's
    keys and ``qualified``. A caller with no capacity class passes UNKNOWN.
    """
    recovering = agentic_recovery_applies(entry, capacity_class)
    session = entry is not None and entry.session_agentic_at is not None
    checked = (entry.session_agentic_at if session else entry.agentic_checked_at) if entry else None
    ttl = AGENTIC_PROBE_TTL_SECONDS
    if session:
        try:
            ttl = float(os.getenv("VERDICT_AGENTIC_CAPABILITY_TTL_S", str(7 * 86400)))
        except ValueError:
            ttl = 0.0
        if not math.isfinite(ttl) or ttl <= 0:
            ttl = 0.0
    passed = (entry.session_agentic_ok if session else entry.agentic_ok) if entry else False
    qualified = bool(
        not recovering
        and passed
        and checked is not None
        and 0 <= (now - checked).total_seconds() <= ttl
    )
    capability: dict[str, Any] = {
        "source": "session_evidence" if session else "agentic_probe",
        "child_id": entry.agentic_child_id if session and entry is not None else None,
        "checked_at": format_datetime(checked) if checked else None,
        "qualified": qualified,
        "ttl_seconds": ttl,
        "ledger": entry.agentic_source if session and entry is not None else None,
    }
    if recovering and entry is not None:
        capability.update(
            recovering=True,
            pass_streak=entry.agentic_pass_streak,
            passes_needed=AGENTIC_RECOVERY_PASSES,
            failure_at=(
                format_datetime(entry.agentic_failure_at) if entry.agentic_failure_at else None
            ),
            failure_source=entry.agentic_failure_source,
        )
    return capability


@dataclass(frozen=True)
class Lookup:
    """``lookup`` result. ``entry`` is None when the route was never recorded."""

    route_id: str
    state: str
    entry: HealthEntry | None

    @property
    def healthy(self) -> bool:
        """True only for fresh or stale. Never true for negative or unprobed."""
        return self.state in {STATE_FRESH, STATE_STALE}


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of one two-step probe, as recorded by ``HealthCache.record``."""

    category: str
    chat_ok: bool
    tool_ok: bool
    latency_ms: float | None = None
    http_status: int | None = None
    retry_after_seconds: float | None = None
    pool: str | None = None
    capacity_evidence: str | None = None
    # Defect 5 fix: "not_reported" when the gateway echoed no model id;
    # "verified" when the reported id matched the requested route.
    identity: str = ""
    probe_class: str = "single_call"  # "agentic" | "single_call"
    agentic_ok: bool = False
    # BOD-292 additive: an explicitly supplied validated success time to carry
    # forward onto a failure entry, and the canonical failure scope.
    last_success_at: datetime | None = None
    failure_scope: str | None = None
    # Classified runtime cooldowns override probe backoff, bounded to 24 h.
    negative_ttl_seconds: float | None = None
    feedback_source: str | None = None
    feedback_category: str | None = None
    feedback_turn_count: int | None = None
    feedback_turns_source: str | None = None
    feedback_provenance: str | None = None

    @property
    def healthy(self) -> bool:
        """A coding-worker success: chat and the required tool call both OK."""
        return self.chat_ok and self.tool_ok and self.category == CATEGORY_OK


@dataclass(frozen=True)
class BucketReservation:
    """Opaque spend ownership. One release is allowed for this handle."""

    id: str
    bucket_key: str
    token_ids: tuple[str, ...]
    reserved_at: datetime


@dataclass
class TokenBucket:
    """Sliding-window counter. ``zeroed_until`` is set by a 429."""

    capacity: int
    window_seconds: float
    timestamps: list[datetime]
    zeroed_until: datetime | None = None
    token_ids: list[str] = field(default_factory=list)
    removed: dict[str, datetime] = field(default_factory=dict)
    released: dict[str, datetime] = field(default_factory=dict)
    ledger_at: datetime | None = None  # persisted high-water mark for pruning

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise HealthCacheError("bucket capacity must be >= 1")
        if self.window_seconds <= 0:
            raise HealthCacheError("bucket window must be positive")

    def _tokens(self) -> dict[str, datetime]:
        if len(self.token_ids) != len(self.timestamps):
            # Deterministic migration preserves multiplicity of legacy stamps.
            counts: dict[str, int] = {}
            ids: list[str] = []
            for stamp in self.timestamps:
                key = format_datetime(stamp)
                occurrence = counts.get(key, 0)
                counts[key] = occurrence + 1
                ids.append(hashlib.sha256(f"{key}:{occurrence}".encode()).hexdigest())
            self.token_ids = ids
        return dict(zip(self.token_ids, self.timestamps, strict=True))

    def _set_tokens(self, tokens: Mapping[str, datetime]) -> None:
        self.token_ids = list(tokens)
        self.timestamps = list(tokens.values())

    def remaining(self, now: datetime) -> int:
        current = _aware(now, "now")
        if self.zeroed_until is not None and current < _aware(self.zeroed_until, "zeroed_until"):
            return 0
        cutoff = current - timedelta(seconds=self.window_seconds)
        live = [stamp for stamp in self.timestamps if _aware(stamp, "timestamp") > cutoff]
        return max(0, self.capacity - len(live))

    def consume(self, now: datetime, amount: int = 1) -> bool:
        """Record ``amount`` requests. Returns False when the bucket is empty."""
        if amount < 1:
            raise HealthCacheError("consume amount must be >= 1")
        current = _aware(now, "now")
        if self.remaining(current) < amount:
            return False
        cutoff = current - timedelta(seconds=self.window_seconds)
        self.ledger_at = max(current, self.ledger_at or current)
        tokens = {key: stamp for key, stamp in self._tokens().items() if stamp > cutoff}
        tokens.update({uuid.uuid4().hex: current for _ in range(amount)})
        self._set_tokens(tokens)
        self.removed = {key: stamp for key, stamp in self.removed.items() if stamp > cutoff}
        self.released = {key: stamp for key, stamp in self.released.items() if stamp > cutoff}
        return True

    def available_at(self, now: datetime, amount: int = 1) -> datetime | None:
        """When ``amount`` tokens are free; ``None`` when the capacity never allows it."""
        current = _aware(now, "now")
        if amount > self.capacity:
            return None
        start = current
        if self.zeroed_until is not None:
            start = max(start, _aware(self.zeroed_until, "zeroed_until"))
        cutoff = start - timedelta(seconds=self.window_seconds)
        live = sorted(_aware(stamp, "timestamp") for stamp in self.timestamps)
        live = [stamp for stamp in live if stamp > cutoff]
        excess = len(live) - (self.capacity - amount)
        if excess <= 0:
            return start
        return max(start, live[excess - 1] + timedelta(seconds=self.window_seconds))

    def zero(self, until: datetime) -> None:
        """A 429 empties the bucket until ``until``."""
        self.zeroed_until = _aware(until, "until")
        self.removed.update(self._tokens())
        self._set_tokens({})

    def merge_from(self, other: TokenBucket) -> None:
        """Conservative owned-token merge, also used for legacy pool migration."""
        self.capacity = min(self.capacity, other.capacity)
        self.window_seconds = max(self.window_seconds, other.window_seconds)
        tokens = other._tokens() | self._tokens()
        removed = dict(self.removed)
        released = dict(self.released)
        for target, source in ((removed, other.removed), (released, other.released)):
            for key, stamp in source.items():
                target[key] = max(stamp, target.get(key, stamp))
        stamps = [*tokens.values(), *removed.values(), *released.values()]
        stamps.extend(stamp for stamp in (self.ledger_at, other.ledger_at) if stamp is not None)
        self.ledger_at = max(stamps) if stamps else None
        cutoff = self.ledger_at - timedelta(seconds=self.window_seconds) if self.ledger_at else None
        self._set_tokens(
            {
                key: stamp
                for key, stamp in tokens.items()
                if key not in removed and (cutoff is None or stamp > cutoff)
            }
        )
        self.removed = {
            key: stamp for key, stamp in removed.items() if cutoff is None or stamp > cutoff
        }
        self.released = {
            key: stamp for key, stamp in released.items() if cutoff is None or stamp > cutoff
        }
        if other.zeroed_until is not None:
            self.zeroed_until = max(other.zeroed_until, self.zeroed_until or other.zeroed_until)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "capacity": self.capacity,
            "window_seconds": self.window_seconds,
            "timestamps": [format_datetime(stamp) for stamp in self.timestamps],
            "token_ids": list(self._tokens()),
            "removed": {key: format_datetime(stamp) for key, stamp in self.removed.items()},
            "released": {key: format_datetime(stamp) for key, stamp in self.released.items()},
            "ledger_at": format_datetime(self.ledger_at) if self.ledger_at else None,
        }
        if self.zeroed_until is not None:
            payload["zeroed_until"] = format_datetime(self.zeroed_until)
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> TokenBucket:
        if not isinstance(value, Mapping):
            raise HealthCacheError("bucket must be a mapping")
        raw_times = value.get("timestamps") or []
        if not isinstance(raw_times, list):
            raise HealthCacheError("bucket timestamps must be a list")
        zeroed = value.get("zeroed_until")
        return cls(
            capacity=int(value.get("capacity") or DEFAULT_BUCKET_CAPACITY),
            window_seconds=float(value.get("window_seconds") or DEFAULT_BUCKET_WINDOW_SECONDS),
            timestamps=[parse_datetime(item, "timestamp") for item in raw_times],
            token_ids=[str(item) for item in value.get("token_ids", [])],
            ledger_at=parse_datetime(value["ledger_at"], "ledger_at")
            if value.get("ledger_at")
            else None,
            removed={
                str(key): parse_datetime(stamp, "removed")
                for key, stamp in value.get("removed", {}).items()
            },
            released={
                str(key): parse_datetime(stamp, "released")
                for key, stamp in value.get("released", {}).items()
            },
            zeroed_until=parse_datetime(zeroed, "zeroed_until")
            if isinstance(zeroed, str)
            else None,
        )


@dataclass(frozen=True)
class ScopedCooldown:
    """An availability blocker scoped above a single route (BOD-292, additive).

    Stored under the optional top-level ``cooldowns`` envelope key. The key is
    a scope-bound string such as ``provider:<name>``, ``pool:<provider>/<pool>``
    or ``account:<id>``. ``category`` is the cache category; ``canonical_category``
    is the runtime classifier category (they differ by contract). Old readers
    ignore this key; new readers accept its absence.
    """

    key: str
    category: str
    checked_at: datetime
    until: datetime
    canonical_category: str | None = None
    provider_id: str | None = None
    pool: str | None = None
    account_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise HealthCacheError("cooldown key must be non-empty")
        _aware(self.checked_at, "checked_at")
        _aware(self.until, "until")

    def active_at(self, now: datetime) -> bool:
        """True while the blocker is still in force (half-open at equality)."""
        return _aware(now, "now") < _aware(self.until, "until")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "category": self.category,
            "checked_at": format_datetime(self.checked_at),
            "until": format_datetime(self.until),
        }
        if self.canonical_category is not None:
            payload["canonical_category"] = self.canonical_category
        if self.provider_id is not None:
            payload["provider_id"] = self.provider_id
        if self.pool is not None:
            payload["pool"] = self.pool
        if self.account_id is not None:
            payload["account_id"] = self.account_id
        return payload

    @classmethod
    def from_dict(cls, key: str, value: Mapping[str, Any]) -> ScopedCooldown:
        if not isinstance(value, Mapping):
            raise HealthCacheError("cooldown entry must be a mapping")
        return cls(
            key=str(value.get("key") or key),
            category=str(value.get("category") or ""),
            checked_at=parse_datetime(value.get("checked_at"), "checked_at"),
            until=parse_datetime(value.get("until"), "until"),
            canonical_category=(
                str(value["canonical_category"])
                if isinstance(value.get("canonical_category"), str)
                and value["canonical_category"].strip()
                else None
            ),
            provider_id=(
                str(value["provider_id"]) if isinstance(value.get("provider_id"), str) else None
            ),
            pool=str(value["pool"]) if isinstance(value.get("pool"), str) else None,
            account_id=(
                str(value["account_id"]) if isinstance(value.get("account_id"), str) else None
            ),
        )


@dataclass(frozen=True)
class DispatchScope:
    """Immutable identity of the authorization a dispatch is bound to (BOD-433).

    ``gateway_origin`` is the configured gateway base URL, ``config_generation``
    the stable configuration generation, ``profile_digest`` the selected task
    profile digest and ``binding_id`` the credential binding in force. Two
    dispatches under different scopes never share revocation epochs or permits.
    """

    gateway_origin: str
    config_generation: str
    profile_digest: str
    binding_id: str

    def __post_init__(self) -> None:
        for name in ("gateway_origin", "config_generation", "profile_digest", "binding_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise HealthCacheError(f"dispatch scope {name} must be a non-empty string")

    def to_key(self) -> str:
        """Stable key for the persisted per-scope revocation record."""
        return json.dumps(
            [self.gateway_origin, self.config_generation, self.profile_digest, self.binding_id],
            separators=(",", ":"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gateway_origin": self.gateway_origin,
            "config_generation": self.config_generation,
            "profile_digest": self.profile_digest,
            "binding_id": self.binding_id,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DispatchScope:
        if not isinstance(value, Mapping):
            raise HealthCacheError("dispatch scope must be a mapping")
        return cls(
            gateway_origin=str(value.get("gateway_origin") or ""),
            config_generation=str(value.get("config_generation") or ""),
            profile_digest=str(value.get("profile_digest") or ""),
            binding_id=str(value.get("binding_id") or ""),
        )


@dataclass(frozen=True)
class DispatchPermit:
    """One authorized dispatch, minted only by ``HealthCache.commit_dispatch``."""

    permit_id: str
    attempt_id: str
    route_id: str
    scope: DispatchScope
    epoch: int
    not_after: datetime

    def __post_init__(self) -> None:
        for name in ("permit_id", "attempt_id", "route_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise HealthCacheError(f"dispatch permit {name} must be a non-empty string")
        if not isinstance(self.scope, DispatchScope):
            raise HealthCacheError("dispatch permit scope must be a DispatchScope")
        if isinstance(self.epoch, bool) or not isinstance(self.epoch, int) or self.epoch < 0:
            raise HealthCacheError("dispatch permit epoch must be a non-negative integer")
        _aware(self.not_after, "not_after")

    def to_dict(self) -> dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "attempt_id": self.attempt_id,
            "route_id": self.route_id,
            "scope": self.scope.to_dict(),
            "epoch": self.epoch,
            "not_after": format_datetime(self.not_after),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DispatchPermit:
        if not isinstance(value, Mapping):
            raise HealthCacheError("dispatch permit must be a mapping")
        return cls(
            permit_id=str(value.get("permit_id") or ""),
            attempt_id=str(value.get("attempt_id") or ""),
            route_id=str(value.get("route_id") or ""),
            scope=DispatchScope.from_dict(value.get("scope") or {}),
            epoch=int(value.get("epoch") or 0),
            not_after=parse_datetime(value.get("not_after"), "not_after"),
        )


@dataclass(frozen=True)
class _RevocationEvent:
    """One accepted scoped negative, deduplicated by ``event_id``."""

    route_id: str
    source_revision: str | None
    observed_at: datetime
    sequence: int

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "route_id": self.route_id,
            "observed_at": format_datetime(self.observed_at),
            "sequence": self.sequence,
        }
        if self.source_revision is not None:
            payload["source_revision"] = self.source_revision
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> _RevocationEvent:
        if not isinstance(value, Mapping):
            raise HealthCacheError("revocation event must be a mapping")
        source_revision = value.get("source_revision")
        if source_revision is not None and not isinstance(source_revision, str):
            raise HealthCacheError("revocation source_revision must be a string or None")
        return cls(
            route_id=str(value.get("route_id") or ""),
            source_revision=source_revision,
            observed_at=parse_datetime(value.get("observed_at"), "observed_at"),
            sequence=int(value.get("sequence") or 0),
        )


@dataclass
class _DispatchScopeState:
    """Persisted per-scope revocation epoch and negative ledger."""

    epoch: int = 0
    sequence: int = 0
    revocations: dict[str, _RevocationEvent] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "sequence": self.sequence,
            "revocations": {
                key: event.to_dict() for key, event in sorted(self.revocations.items())
            },
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> _DispatchScopeState:
        if not isinstance(value, Mapping):
            raise HealthCacheError("dispatch scope record must be a mapping")
        epoch = value.get("epoch", 0)
        sequence = value.get("sequence", 0)
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            raise HealthCacheError("dispatch scope epoch must be a non-negative integer")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise HealthCacheError("dispatch scope sequence must be a non-negative integer")
        revocations_raw = value.get("revocations") or {}
        if not isinstance(revocations_raw, Mapping):
            raise HealthCacheError("dispatch scope revocations must be an object")
        return cls(
            epoch=epoch,
            sequence=sequence,
            revocations={
                str(key): _RevocationEvent.from_dict(event)
                for key, event in revocations_raw.items()
            },
        )


@dataclass
class _DispatchAttempt:
    """A consumed attempt: exactly one permit, durably MAYBE_SENT."""

    permit: DispatchPermit
    state: str
    committed_at: datetime
    authorization_digest: str

    def __post_init__(self) -> None:
        if self.state != PERMIT_STATE_MAYBE_SENT:
            raise HealthCacheError("dispatch attempt state must be maybe_sent")
        _aware(self.committed_at, "committed_at")

    def to_dict(self) -> dict[str, Any]:
        return {
            "permit": self.permit.to_dict(),
            "state": self.state,
            "committed_at": format_datetime(self.committed_at),
            "authorization_digest": self.authorization_digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> _DispatchAttempt:
        if not isinstance(value, Mapping):
            raise HealthCacheError("dispatch attempt must be a mapping")
        state = value.get("state")
        if state != PERMIT_STATE_MAYBE_SENT:
            raise HealthCacheError("dispatch attempt state must be maybe_sent")
        digest = value.get("authorization_digest")
        if not isinstance(digest, str):
            raise HealthCacheError("dispatch attempt authorization_digest must be a string")
        return cls(
            permit=DispatchPermit.from_dict(value.get("permit") or {}),
            state=state,
            committed_at=parse_datetime(value.get("committed_at"), "committed_at"),
            authorization_digest=digest,
        )


def _merge_dispatch_records(
    mine_scopes: Mapping[str, _DispatchScopeState],
    disk_scopes: Mapping[str, _DispatchScopeState],
    mine_attempts: Mapping[str, _DispatchAttempt],
    disk_attempts: Mapping[str, _DispatchAttempt],
) -> tuple[dict[str, _DispatchScopeState], dict[str, _DispatchAttempt]]:
    """Union two dispatch views: disk wins key conflicts, epochs take the max.

    Permits and revocations are only ever written under the cache lock, so a
    plain ``save()`` from a stale in-memory view must neither drop another
    writer's permit (the A10 late-fenced-writer race) nor lower an epoch.
    """
    scopes: dict[str, _DispatchScopeState] = dict(disk_scopes)
    for key, mine in mine_scopes.items():
        current = scopes.get(key)
        if current is None:
            scopes[key] = mine
            continue
        merged = _DispatchScopeState(
            epoch=max(current.epoch, mine.epoch),
            sequence=max(current.sequence, mine.sequence),
            revocations=dict(current.revocations),
        )
        for event_id, event in mine.revocations.items():
            merged.revocations.setdefault(event_id, event)
        scopes[key] = merged
    attempts: dict[str, _DispatchAttempt] = dict(disk_attempts)
    for attempt_key, mine_attempt in mine_attempts.items():
        attempts.setdefault(attempt_key, mine_attempt)
    return scopes, attempts


def bucket_key(provider: str, pool: str | None = None) -> str:
    """Canonical pool key when named, otherwise the provider key.

    Pools supplied by ``credential_pools.pool_of`` already identify the shared
    credential; adding an alias provider would split its request budget.
    """
    if not isinstance(provider, str) or not provider.strip():
        raise HealthCacheError("provider must be non-empty")
    return pool or provider


def _legacy_pool_key(key: str) -> str:
    """Recognize only exact provider/known-pool pairs, never model/user pools."""
    from verdict.orchestration.credential_pools import ALIAS_FAMILIES, pool_of
    from verdict.orchestration.provider_catalog import backend_pool

    provider, sep, pool = key.partition("/")
    if not sep or not pool or "/" in pool:
        return key
    regular = pool_of(f"{provider}/_bucket_identity_")
    free = backend_pool(f"{provider}/_bucket_identity_:free")
    if pool == regular and (regular != provider or provider in ALIAS_FAMILIES):
        return pool
    if pool == free and free != provider:
        return pool
    return key


def _canonicalize_buckets(buckets: Mapping[str, TokenBucket]) -> dict[str, TokenBucket]:
    """Fold recognized legacy keys using the same owned-token/tombstone merge."""
    canonical: dict[str, TokenBucket] = {}
    migrating = {_legacy_pool_key(key) for key in buckets if _legacy_pool_key(key) != key}
    for key, bucket in buckets.items():
        target = _legacy_pool_key(key)
        if target != key and not bucket.token_ids and bucket.timestamps:
            # Old ID-less records had no cross-bucket identity. Namespace each
            # timestamp occurrence by its source key; preserve existing IDs.
            if bucket.removed or bucket.released:
                raise HealthCacheError("ID-less legacy bucket with tombstones is ambiguous")
            bucket._tokens()
            bucket.token_ids = [
                hashlib.sha256(f"{key}:{token}".encode()).hexdigest() for token in bucket.token_ids
            ]
        if (target != key or key in migrating) and (
            len(bucket.token_ids) not in (0, len(bucket.timestamps))
            or len(set(bucket.token_ids)) != len(bucket.token_ids)
        ):
            raise HealthCacheError("partial or duplicate bucket token identity is ambiguous")
        if target in canonical:
            canonical[target].merge_from(bucket)
        else:
            canonical[target] = bucket
    return canonical


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _private_cache_mode(path: Path) -> int:
    """New caches are private; replacements never widen owner permissions."""
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return 0o600
    except OSError as exc:
        raise HealthCacheError(f"cannot read health cache: {exc}") from exc
    if not stat.S_ISREG(existing.st_mode):
        raise HealthCacheError("health cache must be a regular file")
    return stat.S_IMODE(existing.st_mode) & 0o600


def _private_atomic_write(path: Path, body: str) -> None:
    """Publish UTF-8 from a private same-directory file; caller holds the lock."""
    mode = _private_cache_mode(path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    temporary: Path | None = None
    fd: int | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
            handle.write(body)
            handle.flush()
            os.fsync(fd)
        os.close(fd)
        fd = None
        # Fail closed if a non-cooperating writer changed the destination.
        _private_cache_mode(path)
        os.replace(temporary, path)
        os.fsync(directory_fd)
    finally:
        if fd is not None:
            os.close(fd)
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        os.close(directory_fd)


RESCREEN_HINT_TTL = timedelta(hours=24)
# A stamp this far ahead of the clock is skew, not a hint to keep forever.
_RESCREEN_HINT_FUTURE_SKEW = timedelta(hours=1)


def _live_rescreen_hints(hints: Mapping[str, str], now: datetime) -> dict[str, str]:
    """Keep hints younger than the TTL; drop old, unreadable and far-future stamps."""
    current = _aware(now, "now")
    live: dict[str, str] = {}
    for route, stamp in hints.items():
        try:
            age = current - parse_datetime(stamp, "rescreen hint")
        except HealthCacheError:
            continue
        if -_RESCREEN_HINT_FUTURE_SKEW <= age < RESCREEN_HINT_TTL:
            live[route] = stamp
    return live


class HealthCache:
    """JSON file store. One ``fcntl`` lock, then an atomic replace."""

    def __init__(
        self,
        path: Path,
        *,
        bucket_capacity: int = DEFAULT_BUCKET_CAPACITY,
        bucket_window_seconds: float = DEFAULT_BUCKET_WINDOW_SECONDS,
        bucket_overrides: Mapping[str, int] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        """Validate default bucket bounds and load persisted health and scheduling state.

        ``clock`` only drives rescreen-hint expiry (#1476). Lookups, ``healthy_routes``
        and the writers still take an explicit ``now``; this clock never decides health.
        """
        self.path = Path(path).expanduser()
        self._clock = clock
        if bucket_capacity < 1 or bucket_window_seconds <= 0:
            raise HealthCacheError("default bucket bounds are invalid")
        self.bucket_capacity = bucket_capacity
        self.bucket_window_seconds = bucket_window_seconds
        self.bucket_overrides = dict(bucket_overrides or {})
        self._routes: dict[str, HealthEntry] = {}
        self._rescreen_requests: dict[str, str] = {}
        self._buckets: dict[str, TokenBucket] = {}
        self._cursor: dict[str, Any] = {}
        # BOD-292: optional scoped-availability blockers, keyed by scope string.
        self._cooldowns: dict[str, ScopedCooldown] = {}
        # BOD-433: durable per-scope revocation epochs and consumed attempts.
        self._dispatch_scopes: dict[str, _DispatchScopeState] = {}
        self._dispatch_attempts: dict[str, _DispatchAttempt] = {}
        # What disk held at the last load/save; differs from _snapshot() when unsaved.
        self._disk_snapshot: dict[str, Any] = {}
        self._load()

    # -- persistence -------------------------------------------------------

    def reload(self) -> None:
        """Read-only refresh from disk (another HealthCache object may have written it).

        Unsaved in-memory mutations are kept: they are folded over the newer disk
        state with the same newest-wins rules ``save()`` applies, so a probe this
        object recorded but has not saved yet is never silently dropped. Nothing
        is written; the object stays unsaved until ``save()``.
        """
        if self._snapshot() == self._disk_snapshot:
            self._load()
            return
        # Keep only what this object changed since it last matched disk; records it
        # merely read from disk must not be replayed over a newer disk state.
        loaded = self._disk_snapshot
        changed_routes = {
            key: entry
            for key, entry in self._routes.items()
            if entry.to_dict() != loaded.get("routes", {}).get(key)
        }
        changed_cooldowns = {
            key: cooldown
            for key, cooldown in self._cooldowns.items()
            if cooldown.to_dict() != loaded.get("cooldowns", {}).get(key)
        }
        changed_buckets = {
            key: bucket
            for key, bucket in self._buckets.items()
            if bucket.to_dict() != loaded.get("buckets", {}).get(key)
        }
        cursor_changed = self._cursor != loaded.get("cursor", {})
        cursor = dict(self._cursor)
        mine_dispatch_scopes = dict(self._dispatch_scopes)
        mine_dispatch_attempts = dict(self._dispatch_attempts)
        self._load()
        for key, entry in changed_routes.items():
            disk = self._routes.get(key)
            if disk is None or entry.checked_at > disk.checked_at:
                self._routes[key] = entry
        for cooldown in changed_cooldowns.values():
            self.record_cooldown(cooldown)
        for key, bucket in changed_buckets.items():
            if key in self._buckets:
                self._buckets[key].merge_from(bucket)
            else:
                self._buckets[key] = bucket
        if cursor_changed:
            self._cursor = cursor
        self._dispatch_scopes, self._dispatch_attempts = _merge_dispatch_records(
            mine_dispatch_scopes,
            self._dispatch_scopes,
            mine_dispatch_attempts,
            self._dispatch_attempts,
        )

    def _load(self) -> None:
        """Load validated cache state or initialize empty state when the file is absent."""
        # Reject links/FIFOs before any read can dereference or block.
        _private_cache_mode(self.path)
        if not self.path.exists():
            self._routes = {}
            self._rescreen_requests = {}
            self._buckets = {}
            self._cursor = {}
            self._cooldowns = {}
            self._dispatch_scopes = {}
            self._dispatch_attempts = {}
            self._disk_snapshot = self._snapshot()
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HealthCacheError(f"cannot read health cache: {exc}") from exc
        if not isinstance(payload, Mapping):
            raise HealthCacheError("health cache must be a JSON object")
        routes = payload.get("routes") or {}
        buckets = payload.get("buckets") or {}
        if not isinstance(routes, Mapping) or not isinstance(buckets, Mapping):
            raise HealthCacheError("routes and buckets must be objects")
        self._routes = {key: HealthEntry.from_dict(value) for key, value in routes.items()}
        requests = payload.get("rescreen_requests", {})
        # #1476: a hint older than RESCREEN_HINT_TTL is dropped here, so every
        # reader and every writer (which reloads under the lock) sheds the
        # backlog; the next save then removes it from disk.
        self._rescreen_requests = (
            _live_rescreen_hints(
                {
                    route: at
                    for route, at in requests.items()
                    if isinstance(route, str) and isinstance(at, str)
                },
                self._clock(),
            )
            if isinstance(requests, Mapping)
            else {}
        )
        migrating = {_legacy_pool_key(key) for key in buckets if _legacy_pool_key(key) != key}
        for key, value in buckets.items():
            if not isinstance(value, Mapping):
                raise HealthCacheError("bucket must be a mapping")
            if _legacy_pool_key(key) != key or key in migrating:
                # Never let permissive legacy defaults silently reset a named
                # quota to 10/window when its explicit bounds are invalid.
                capacity = value.get("capacity")
                window = value.get("window_seconds")
                if (
                    not isinstance(capacity, int)
                    or isinstance(capacity, bool)
                    or capacity < 1
                    or not isinstance(window, (int, float))
                    or isinstance(window, bool)
                    or not math.isfinite(window)
                    or window <= 0
                ):
                    raise HealthCacheError("legacy bucket bounds are missing or invalid")
        self._buckets = _canonicalize_buckets(
            {key: TokenBucket.from_dict(value) for key, value in buckets.items()}
        )
        cursor = payload.get("cursor") or {}
        self._cursor = dict(cursor) if isinstance(cursor, Mapping) else {}
        cooldowns = payload.get("cooldowns") or {}
        if not isinstance(cooldowns, Mapping):
            raise HealthCacheError("cooldowns must be an object")
        self._cooldowns = {
            key: ScopedCooldown.from_dict(key, value)
            for key, value in cooldowns.items()
            if isinstance(value, Mapping)
        }
        dispatch = payload.get("dispatch") or {}
        if not isinstance(dispatch, Mapping):
            raise HealthCacheError("dispatch must be an object")
        scopes_raw = dispatch.get("scopes") or {}
        attempts_raw = dispatch.get("attempts") or {}
        if not isinstance(scopes_raw, Mapping) or not isinstance(attempts_raw, Mapping):
            raise HealthCacheError("dispatch scopes and attempts must be objects")
        self._dispatch_scopes = {
            str(key): _DispatchScopeState.from_dict(value) for key, value in scopes_raw.items()
        }
        self._dispatch_attempts = {
            str(key): _DispatchAttempt.from_dict(value) for key, value in attempts_raw.items()
        }
        self._disk_snapshot = self._snapshot()

    def _snapshot(self) -> dict[str, Any]:
        """Serialize cache state, omitting empty optional sections for compatibility."""
        snapshot: dict[str, Any] = {
            "schema_version": HEALTH_CACHE_SCHEMA_VERSION,
            "routes": {key: entry.to_dict() for key, entry in sorted(self._routes.items())},
            "buckets": {key: bucket.to_dict() for key, bucket in sorted(self._buckets.items())},
            "cursor": self._cursor,
        }
        if self._rescreen_requests:
            snapshot["rescreen_requests"] = dict(self._rescreen_requests)
        # Additive: only emit ``cooldowns`` when non-empty so existing readers
        # and byte-for-byte goldens for cooldown-free caches stay unchanged.
        if self._cooldowns:
            snapshot["cooldowns"] = {
                key: cooldown.to_dict() for key, cooldown in sorted(self._cooldowns.items())
            }
        # Additive: only emit ``dispatch`` when non-empty so permit-free caches
        # keep their byte-for-byte goldens.
        if self._dispatch_scopes or self._dispatch_attempts:
            snapshot["dispatch"] = {
                "scopes": {
                    key: record.to_dict() for key, record in sorted(self._dispatch_scopes.items())
                },
                "attempts": {
                    key: record.to_dict() for key, record in sorted(self._dispatch_attempts.items())
                },
            }
        return snapshot

    def save(
        self,
        *,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Serialized read-merge-write: never clobber a newer concurrent write.

        BOD-292 review finding 4: a bare ``save()`` that wrote only this
        object's snapshot destroyed route health another writer (the refresh
        coordinator's ``merge_and_save``, or a second daemon) had just added.
        Every writer -- the daemon included -- now takes the same exclusive
        lock, reloads the authoritative on-disk state, merges this object's
        in-memory state onto it (newest wins), then atomically replaces the
        file. A route present only on disk is preserved; a route present in
        both requires a current write revision and a strictly newer
        ``checked_at`` (disk wins ties). Scoped cooldowns keep the later
        deadline. Buckets union owned token ids minus release tombstones,
        pruned only against the persisted ledger high-water mark.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with lock_path.open("a+", encoding="utf-8") as handle:
            _acquire_cache_lock(
                handle.fileno(), deadline=deadline, monotonic=monotonic, sleep=sleep
            )
            try:
                self._merge_in_memory_over_disk()
                snapshot = self._snapshot()
                body = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
                _private_atomic_write(self.path, body)
                self._disk_snapshot = snapshot
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _merge_in_memory_over_disk(self) -> None:
        """Reload disk and fold this object's in-memory state over it.

        Must run while the exclusive lock is held. Keeps every disk-only entry
        and, for keys present in both, revision-current strictly newer proof,
        later cooldown, and owned-token union. The in-memory cursor wins (it is the
        saver's own partial-progress intent).
        """
        mine_routes = dict(self._routes)
        mine_buckets = _canonicalize_buckets(self._buckets)
        mine_cooldowns = dict(self._cooldowns)
        mine_cursor = dict(self._cursor)
        mine_dispatch_scopes = dict(self._dispatch_scopes)
        mine_dispatch_attempts = dict(self._dispatch_attempts)
        # Overwrite self with the authoritative on-disk view, then merge mine in.
        self._load()
        for route_id, entry in mine_routes.items():
            disk = self._routes.get(route_id)
            if disk is None or (
                entry.write_revision >= disk.write_revision and entry.checked_at > disk.checked_at
            ):
                self._routes[route_id] = replace(
                    entry, write_revision=(disk.write_revision if disk else 0) + 1
                )
        for cooldown in mine_cooldowns.values():
            self.record_cooldown(cooldown)
        for key, bucket in mine_buckets.items():
            disk_bucket = self._buckets.get(key)
            if disk_bucket is None:
                self._buckets[key] = bucket
                continue
            disk_bucket.merge_from(bucket)
        self._cursor = mine_cursor
        self._dispatch_scopes, self._dispatch_attempts = _merge_dispatch_records(
            mine_dispatch_scopes,
            self._dispatch_scopes,
            mine_dispatch_attempts,
            self._dispatch_attempts,
        )

    def merge_and_save(
        self,
        mutate: Callable[[HealthCache], None],
        *,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Serialized read-modify-write under the existing exclusive lock.

        The coordinator's single writer calls this so a concurrent prober or a
        joined worker cannot clobber each other: take the lock, reload the file
        from disk into this instance (discarding only the on-disk view, not
        pending in-memory reservations held elsewhere), apply ``mutate`` to
        merge the new probe outcome/cooldown, then atomically replace the file.

        ``mutate`` runs while the lock is held and must only touch this cache.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with lock_path.open("a+", encoding="utf-8") as handle:
            _acquire_cache_lock(
                handle.fileno(), deadline=deadline, monotonic=monotonic, sleep=sleep
            )
            try:
                # Reload the authoritative on-disk state so a probe written by
                # another process since we last saved is not lost.
                self._load()
                previous = dict(self._routes)
                mutate(self)
                for route_id, entry in self._routes.items():
                    prior = previous.get(route_id)
                    if entry != prior:
                        self._routes[route_id] = replace(
                            entry, write_revision=(prior.write_revision if prior else 0) + 1
                        )
                snapshot = self._snapshot()
                body = json.dumps(snapshot, indent=2, sort_keys=True) + "\n"
                _private_atomic_write(self.path, body)
                self._disk_snapshot = snapshot
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # -- read API ----------------------------------------------------------

    def lookup(self, route: str, now: datetime) -> Lookup:
        """State and evidence for one route at ``now``.

        Missing routes and expired negatives are ``unprobed``. ``unprobed``
        is never reported as healthy.
        """
        current = _aware(now, "now")
        entry = self._routes.get(route)
        if entry is None:
            return Lookup(route_id=route, state=STATE_UNPROBED, entry=None)
        return Lookup(route_id=route, state=entry.state_at(current), entry=entry)

    def healthy_routes(
        self, now: datetime, predicate: Callable[[HealthEntry], bool] | None = None
    ) -> tuple[HealthEntry, ...]:
        """Fresh or stale entries that pass ``predicate``, oldest check last.

        Negatives and unprobed routes are excluded. Story 3's ladder is the
        intended caller.
        """
        current = _aware(now, "now")
        found: list[HealthEntry] = []
        for entry in self._routes.values():
            if entry.state_at(current) not in {STATE_FRESH, STATE_STALE}:
                continue
            if predicate is not None and not predicate(entry):
                continue
            found.append(entry)
        found.sort(key=lambda item: item.checked_at, reverse=True)
        return tuple(found)

    def entry(self, route: str) -> HealthEntry | None:
        return self._routes.get(route)

    def routes(self) -> Mapping[str, HealthEntry]:
        return dict(self._routes)

    # -- write API ---------------------------------------------------------

    def rescreen_requests(self) -> set[str]:
        """Scheduling hints only; never health, proof or dispatch permission.

        A hint expires ``RESCREEN_HINT_TTL`` after it was queued, whether or not
        the screen ever reaches that route (#1476).
        """
        return set(_live_rescreen_hints(self._rescreen_requests, self._clock()))

    def request_rescreen(self, routes: Sequence[str], *, now: datetime) -> None:
        """Queue exact free identities for the already-consented screen job."""
        if not routes:
            return
        stamp = format_datetime(now)

        def mutate(cache: HealthCache) -> None:
            """Merge timestamped hints into the freshly loaded cache under its lock."""
            cache._rescreen_requests.update({route: stamp for route in routes})
            # A caller-supplied old ``now`` must not write an already-expired hint.
            cache._rescreen_requests = _live_rescreen_hints(
                cache._rescreen_requests, cache._clock()
            )

        self.merge_and_save(mutate)

    def complete_rescreen(self, route: str) -> None:
        """Consume a hint only after the existing screen actually sent a turn."""

        def mutate(cache: HealthCache) -> None:
            """Remove the completed route's hint from the freshly loaded cache."""
            cache._rescreen_requests.pop(route, None)

        self.merge_and_save(mutate)

    def record_agentic_failure(
        self, routes: Iterable[str], *, at: datetime, source: str
    ) -> list[str]:
        """Start or restart agentic recovery on each route; return those recorded (D6).

        Sets recovering, streak 0, ``agentic_failure_at = at`` and
        ``agentic_failure_source = source``. It touches no proof (``agentic_ok``,
        ``agentic_checked_at``, session fields), no ``last_failure_at`` and no
        health state, so it does not arm the fresh-failure block the way a failed
        probe does. A route whose last failure or agentic probe is strictly newer
        than ``at`` is left alone and not returned; an equal time is recorded.
        A route with no entry gets a minimal one: category ``ok``, unprobed, with
        ``checked_at`` at the epoch so it cannot supersede an in-flight probe.

        Saves through ``merge_and_save`` (like the other writers, a concurrent
        probe write is kept), so call it on its own, never from inside a
        ``merge_and_save`` callback.
        """
        failed_at = _aware(at, "agentic_failure_at")
        wanted = list(dict.fromkeys(routes))
        for route in wanted:
            if not isinstance(route, str) or not route.strip():
                raise HealthCacheError("route must be non-empty")
        if not wanted:
            return []
        recorded: list[str] = []

        def mutate(cache: HealthCache) -> None:
            """Record on the freshly loaded cache; the list is rebuilt per attempt."""
            recorded.clear()
            for route in wanted:
                previous = cache._routes.get(route)
                newest = max(
                    (
                        stamp
                        for stamp in (
                            previous.agentic_failure_at if previous else None,
                            previous.agentic_checked_at if previous else None,
                        )
                        if stamp is not None
                    ),
                    default=None,
                )
                if newest is not None and failed_at < newest:
                    continue
                base = previous or HealthEntry(
                    route_id=route,
                    category=CATEGORY_OK,
                    checked_at=_EPOCH,
                    until=_EPOCH,
                    consecutive_failures=0,
                    chat_ok=False,
                    tool_ok=False,
                )
                cache._routes[route] = replace(
                    base,
                    agentic_recovering=True,
                    agentic_pass_streak=0,
                    agentic_failure_at=failed_at,
                    # The latest failure's source wins; on an equal time the stored one stays.
                    agentic_failure_source=(
                        base.agentic_failure_source
                        if previous is not None and base.agentic_failure_at == failed_at
                        else source
                    ),
                )
                recorded.append(route)

        self.merge_and_save(mutate)
        return list(recorded)

    def record_agentic_evidence(
        self, route: str, *, passed: bool, at: datetime, source: str, child_id: str | None = None
    ) -> bool:
        """Update exact-route qualification, never invent or refresh liveness.

        Called under ``merge_and_save``. Older evidence cannot replace newer
        agentic results; a failure wins conflicting evidence at the same time.
        """
        current = _aware(at, "agentic_checked_at")
        previous = self._routes.get(route)
        prior_at = (
            (previous.session_agentic_at or previous.agentic_checked_at) if previous else None
        )
        prior_ok = (
            (previous.session_agentic_ok if previous.session_agentic_at else previous.agentic_ok)
            if previous
            else None
        )
        if prior_at is not None:
            if current < prior_at:
                return False
            if current == prior_at and (passed or not prior_ok):
                return False
        base = previous or HealthEntry(
            route_id=route,
            category="session_evidence",
            checked_at=current,
            until=current,
            consecutive_failures=0,
            chat_ok=False,
            tool_ok=False,
        )
        self._routes[route] = replace(
            base,
            probe_class="agentic",
            agentic_ok=passed,
            agentic_checked_at=current,
            agentic_source=source,
            agentic_child_id=child_id,
            session_agentic_ok=passed,
            session_agentic_at=current,
        )
        return True

    def record(
        self,
        route: str,
        result: ProbeResult,
        now: datetime,
        *,
        keep_agentic: bool = False,
        keep_tool_ok: bool = False,
        recovery_only_when_older: bool = False,
    ) -> HealthEntry:
        """Record one probe and return the stored entry. Does not save.

        ``recovery_only_when_older`` is for a result observed before the stored entry's own
        ``checked_at`` (a probe that started before a newer write landed on disk): the stored
        entry is kept whole and only its four recovery fields take the probe's effect, so a
        pass that started after the failure still counts toward recovery (#1466).

        ``keep_agentic`` and ``keep_tool_ok`` are for a chat-liveness observation that must
        neither grant nor clear proof: the previous agentic fields, and ``tool_ok`` on a failed
        entry, are carried over unchanged. The entry stays unhealthy. Neither widens the set of
        categories that preserve proof on their own.
        """
        if not isinstance(route, str) or not route.strip():
            raise HealthCacheError("route must be non-empty")
        current = _aware(now, "now")
        previous = self._routes.get(route)
        if recovery_only_when_older and previous is not None and previous.checked_at > current:
            kept = replace(previous, **_recovery_after_probe(previous, result, current))
            self._routes[route] = kept
            return kept
        previous_failure_at = (
            previous.last_failure_at or (previous.checked_at if not previous.healthy else None)
            if previous is not None
            else None
        )
        # Preserve the best probe_class: an existing agentic pass is kept even
        # when a subsequent single_call probe runs (agentic is rarer).
        probe_class = result.probe_class
        agentic_ok = result.agentic_ok
        # Track agentic timestamp independently from checked_at so that
        # repeated single-call PASSes cannot keep an old agentic PASS fresh.
        agentic_checked_at: datetime | None = None
        if result.probe_class == "agentic":
            # This *is* a fresh agentic attempt, pass or fail. Recording the
            # time on failures too keeps a failing route to one retry per
            # interval.
            agentic_checked_at = current
        if previous is not None and previous.agentic_ok and probe_class == "single_call":
            agentic_ok = True
            probe_class = "agentic"
            # Carry forward the *original* agentic timestamp, NOT the
            # current single-call timestamp.
            agentic_checked_at = previous.agentic_checked_at
        preserve_agentic = (
            previous is not None
            and previous.agentic_ok
            and previous.agentic_checked_at is not None
            and previous.agentic_checked_at < current
            and not result.chat_ok
            and not result.tool_ok
            and result.category
            in {
                CATEGORY_TIMEOUT,
                CATEGORY_UPSTREAM,
                CATEGORY_RATE_LIMITED,
                CATEGORY_AUTH,
                CATEGORY_PAYMENT,
                CATEGORY_PERMISSION,
            }
        )
        if keep_agentic and previous is not None:
            preserve_agentic = True
        # A route-scoped billing refusal is an answer about this route, not a missing
        # answer: the route no longer does what its proof says. Drop the proof and its
        # timestamp so the next agentic cycle probes the route again.
        revoke_agentic = (
            not keep_agentic
            and result.category == CATEGORY_PAYMENT
            and result.failure_scope == "route"
            and result.capacity_evidence == "billing_402_metered"
        )
        if revoke_agentic:
            preserve_agentic = False
            if result.probe_class != "agentic":
                probe_class = result.probe_class
                agentic_checked_at = None
        if preserve_agentic and previous is not None:
            # No answer does not revoke an older proof; conflicting same-time
            # evidence still fails closed, as in the cache's merge policy.
            probe_class = previous.probe_class
            agentic_ok = previous.agentic_ok
            agentic_checked_at = previous.agentic_checked_at
        if result.healthy:
            entry = HealthEntry(
                route_id=route,
                category=CATEGORY_OK,
                checked_at=current,
                until=usable_until(current),
                consecutive_failures=0,
                chat_ok=True,
                tool_ok=True,
                latency_ms=result.latency_ms,
                pool=result.pool,
                capacity_evidence=result.capacity_evidence,
                http_status=result.http_status,
                healthy=True,
                identity=result.identity,
                probe_class=probe_class,
                agentic_ok=agentic_ok,
                agentic_checked_at=agentic_checked_at,
                # A fresh success is itself the latest validated success time.
                last_success_at=current,
                failure_scope=None,
            )
        else:
            prior = previous.consecutive_failures if previous is not None else 0
            failures = prior + 1
            if result.negative_ttl_seconds is not None:
                seconds = result.negative_ttl_seconds
                if not math.isfinite(seconds) or seconds <= 0:
                    raise HealthCacheError("negative_ttl_seconds must be finite and positive")
                seconds = min(seconds, LONG_CAP_SECONDS)
            else:
                seconds = negative_seconds(
                    result.category,
                    http_status=result.http_status,
                    retry_after_seconds=result.retry_after_seconds,
                    consecutive_failures=failures,
                )
            if (
                previous is not None
                and not previous.healthy
                and previous.state_at(current) == STATE_UNPROBED
                and result.chat_ok
                and not result.tool_ok
            ):
                # A half-open probe that only half-succeeds still counts as a
                # failure; backoff above already doubled.
                pass
            entry = HealthEntry(
                route_id=route,
                category=result.category,
                checked_at=current,
                until=current + timedelta(seconds=seconds),
                consecutive_failures=failures,
                chat_ok=result.chat_ok,
                tool_ok=(
                    previous.tool_ok if keep_tool_ok and previous is not None else result.tool_ok
                ),
                latency_ms=result.latency_ms,
                pool=result.pool
                if result.pool is not None
                else (previous.pool if previous is not None else None),
                capacity_evidence=result.capacity_evidence,
                http_status=result.http_status,
                healthy=False,
                identity=result.identity,
                probe_class=probe_class,
                agentic_ok=agentic_ok if preserve_agentic else False,
                agentic_checked_at=(
                    agentic_checked_at
                    if agentic_checked_at is not None or revoke_agentic
                    else (previous.agentic_checked_at if previous is not None else None)
                ),
                # Preserve the earlier valid success time (never invent one).
                last_success_at=(
                    result.last_success_at
                    if result.last_success_at is not None
                    else (previous.last_success_at if previous is not None else None)
                ),
                failure_scope=result.failure_scope,
                feedback_source=result.feedback_source,
                feedback_category=result.feedback_category,
                feedback_turn_count=result.feedback_turn_count,
                feedback_turns_source=result.feedback_turns_source,
                feedback_provenance=result.feedback_provenance,
            )
        entry = replace(
            entry,
            last_failure_at=(max(current, previous_failure_at) if previous_failure_at else current)
            if not result.healthy
            else previous_failure_at,
            write_revision=previous.write_revision if previous else 0,
            agentic_source=previous.agentic_source if previous else None,
            agentic_child_id=previous.agentic_child_id if previous else None,
            session_agentic_ok=previous.session_agentic_ok if previous else None,
            session_agentic_at=previous.session_agentic_at if previous else None,
        )
        if (
            result.probe_class == "agentic"
            and result.chat_ok
            and not result.agentic_ok
            and entry.session_agentic_at is not None
            and entry.session_agentic_at <= current
        ):
            # The route answered but failed a newer exact-route agentic probe:
            # durably revoke older session proof. Later single-call or
            # liveness probes must not resurrect it. Quota/transport failures
            # (chat_ok False) say nothing about capability and do not revoke.
            entry = replace(
                entry,
                session_agentic_ok=False,
                session_agentic_at=current,
                agentic_source="agentic_probe",
                agentic_child_id=None,
            )
        entry = replace(
            entry,
            **_recovery_after_probe(previous, result, current),
            extra_fields=previous.extra_fields if previous else (),
        )
        self._routes[route] = entry
        return entry

    def record_liveness(
        self,
        route: str,
        *,
        latency_ms: float | None,
        pool: str | None,
        capacity_evidence: str | None,
        now: datetime,
        identity: str = "",
    ) -> HealthEntry:
        """Chat-only success for a non-FREE route.

        The entry is healthy (fresh, then stale) so the prober does not
        re-check it immediately, but ``tool_ok`` is false: it is not a coding
        worker. ``healthy_routes`` with a tool predicate excludes it.
        """
        if not isinstance(route, str) or not route.strip():
            raise HealthCacheError("route must be non-empty")
        current = _aware(now, "now")
        previous = self._routes.get(route)
        entry = HealthEntry(
            route_id=route,
            category=CATEGORY_OK,
            last_failure_at=(
                previous.last_failure_at or (previous.checked_at if not previous.healthy else None)
                if previous is not None
                else None
            ),
            checked_at=current,
            until=usable_until(current),
            consecutive_failures=0,
            chat_ok=True,
            tool_ok=False,
            latency_ms=latency_ms,
            pool=pool,
            capacity_evidence=capacity_evidence,
            http_status=200,
            healthy=True,
            identity=identity,
            last_success_at=current,
            session_agentic_ok=(
                self._routes[route].session_agentic_ok if route in self._routes else None
            ),
            session_agentic_at=(
                self._routes[route].session_agentic_at if route in self._routes else None
            ),
            probe_class=(
                self._routes[route].probe_class if route in self._routes else "single_call"
            ),
            agentic_ok=(self._routes[route].agentic_ok if route in self._routes else False),
            agentic_checked_at=(
                self._routes[route].agentic_checked_at if route in self._routes else None
            ),
            agentic_source=(self._routes[route].agentic_source if route in self._routes else None),
            agentic_child_id=(
                self._routes[route].agentic_child_id if route in self._routes else None
            ),
            write_revision=(self._routes[route].write_revision if route in self._routes else 0),
            **_recovery_after_probe(self._routes.get(route), None, current),
            extra_fields=(self._routes[route].extra_fields if route in self._routes else ()),
        )
        self._routes[route] = entry
        return entry

    def record_passive_traffic(
        self,
        route: str,
        *,
        observed_at: datetime,
        now: datetime,
        source: str,
        latency_ms: float | None = None,
        pool: str | None = None,
        capacity_evidence: str | None = None,
    ) -> str:
        """Fold one observed real-traffic success in as chat-only liveness.

        ``checked_at`` is the gateway's observation time, so evidence ages
        honestly. Newer or equal evidence, an unexpired negative and usable
        tool proof all win; this never grants or extends tool or agentic
        proof. Returns ``"recorded"`` or a ``"skipped_*"`` reason. Does not save.
        """
        observed = _aware(observed_at, "observed_at")
        current = _aware(now, "now")
        if observed > current + timedelta(seconds=PASSIVE_CLOCK_SKEW_SECONDS):
            return "skipped_future"
        if current - observed >= timedelta(seconds=USABLE_SECONDS):
            return "skipped_too_old"
        previous = self._routes.get(route)
        if previous is not None:
            if previous.checked_at >= observed:
                return "skipped_newer_or_equal"
            state = previous.state_at(current)
            if state == STATE_NEGATIVE:
                return "skipped_active_negative"
            if not previous.healthy and previous.category == CATEGORY_PAYMENT:
                # Traffic status cannot tell a credit refusal sent as HTTP 200
                # from an answer. Only a probe, which reads the reply, clears
                # a billing negative, even after its backoff has ended.
                return "skipped_billing_negative"
            if previous.healthy and previous.tool_ok and state in {STATE_FRESH, STATE_STALE}:
                return "skipped_tool_proof_usable"
        entry = self.record_liveness(
            route,
            latency_ms=latency_ms,
            pool=pool if pool is not None else (previous.pool if previous else None),
            capacity_evidence=capacity_evidence,
            now=observed,
        )
        self._routes[route] = replace(entry, evidence_source=source)
        return "recorded"

    def record_passive_failure(
        self,
        route: str,
        *,
        observed_at: datetime,
        now: datetime,
        http_status: int | None,
        category: str,
        source: str,
    ) -> str:
        """Fold one observed real-traffic availability failure in as a route negative.

        Same ordering rule as probes: only strictly newer evidence replaces an
        entry. A negative whose backoff already ended at ``now`` is not written.
        Returns ``"recorded"`` or a ``"skipped_*"`` reason. Does not save.
        """
        observed = _aware(observed_at, "observed_at")
        current = _aware(now, "now")
        if observed > current + timedelta(seconds=PASSIVE_CLOCK_SKEW_SECONDS):
            return "skipped_future"
        previous = self._routes.get(route)
        if previous is not None and previous.checked_at >= observed:
            return "skipped_newer_or_equal"
        entry = self.record(
            route,
            ProbeResult(
                category=category,
                chat_ok=False,
                tool_ok=False,
                http_status=http_status,
                failure_scope="route",
            ),
            observed,
        )
        if entry.state_at(current) != STATE_NEGATIVE:
            if previous is None:
                del self._routes[route]
            else:
                self._routes[route] = previous
            return "skipped_expired"
        self._routes[route] = replace(entry, evidence_source=source)
        return "recorded"

    def record_half_open_success(self, route: str, now: datetime) -> float:
        """Halve the negative backoff after a half-open probe succeeds.

        Returns the new backoff in seconds. Used when a probe of an expired
        negative succeeds but the caller wants the shrunk backoff recorded as
        ``capacity_evidence`` context. The stored entry is still healthy.
        """
        previous = self._routes.get(route)
        if previous is None or previous.healthy:
            return 0.0
        span = (previous.until - previous.checked_at).total_seconds()
        return next_backoff_seconds(span)

    # -- buckets -----------------------------------------------------------

    def _bucket_capacity_for(self, key: str) -> int:
        if key in self.bucket_overrides:
            return self.bucket_overrides[key]
        provider = key.split("/", 1)[0]
        return self.bucket_overrides.get(provider, self.bucket_capacity)

    def bucket_for(self, provider: str, pool: str | None = None) -> TokenBucket:
        """Return the bucket, creating it from the default or the override."""
        key = bucket_key(provider, pool)
        found = self._buckets.get(key)
        if found is None:
            found = TokenBucket(
                capacity=self._bucket_capacity_for(key),
                window_seconds=self.bucket_window_seconds,
                timestamps=[],
            )
            self._buckets[key] = found
        return found

    def consume(
        self, provider: str, now: datetime, *, pool: str | None = None, amount: int = 1
    ) -> bool:
        """Decrement the provider/pool bucket. False when it is empty."""
        bucket = self.bucket_for(provider, pool)
        return bucket.consume(now, amount)

    def zero_bucket(self, provider: str, until: datetime, *, pool: str | None = None) -> None:
        """A 429 empties the provider/pool bucket until ``until``."""
        self.bucket_for(provider, pool).zero(until)

    def bucket_remaining(self, provider: str, now: datetime, *, pool: str | None = None) -> int:
        return self.bucket_for(provider, pool).remaining(now)

    def bucket_available_at(
        self, provider: str, now: datetime, *, pool: str | None = None, amount: int = 1
    ) -> datetime | None:
        return self.bucket_for(provider, pool).available_at(now, amount)

    def reserve_bucket(
        self,
        provider: str,
        now: datetime,
        *,
        pool: str | None = None,
        amount: int = 1,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> BucketReservation | None:
        """Persist owned tokens before dispatch. None means no spend allowed."""
        reservation: BucketReservation | None = None

        def _mutate(cache: HealthCache) -> None:
            nonlocal reservation
            bucket = cache.bucket_for(provider, pool)
            before = set(bucket._tokens())
            if bucket.consume(now, amount):
                ids = tuple(key for key in bucket.token_ids if key not in before)
                reservation = BucketReservation(
                    uuid.uuid4().hex, bucket_key(provider, pool), ids, now
                )

        self.merge_and_save(_mutate, deadline=deadline, monotonic=monotonic, sleep=sleep)
        return reservation

    def release_bucket(
        self,
        handle: BucketReservation,
        unused_n: int,
        *,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Release only this handle's unused tokens; repeat release is a no-op."""
        if not isinstance(handle, BucketReservation):
            raise HealthCacheError("release requires a reservation handle")
        if unused_n < 0 or unused_n > len(handle.token_ids):
            raise HealthCacheError("unused_n exceeds the owned reservation")

        def _mutate(cache: HealthCache) -> None:
            bucket = cache._buckets.get(handle.bucket_key)
            if bucket is None or handle.id in bucket.released:
                return
            tokens = bucket._tokens()
            bucket.released[handle.id] = handle.reserved_at
            for token in handle.token_ids[:unused_n]:
                stamp = tokens.pop(token, None)
                if stamp is not None:
                    bucket.removed[token] = stamp
            bucket._set_tokens(tokens)

        self.merge_and_save(_mutate, deadline=deadline, monotonic=monotonic, sleep=sleep)

    # -- cycle cursor (partial progress) -----------------------------------

    @property
    def cursor(self) -> dict[str, Any]:
        return dict(self._cursor)

    def set_cursor(self, cursor: Mapping[str, Any]) -> None:
        self._cursor = dict(cursor)

    def clear_cursor(self) -> None:
        self._cursor = {}

    # -- scoped cooldowns (BOD-292, additive) ------------------------------

    def cooldowns(self) -> Mapping[str, ScopedCooldown]:
        """Every stored scoped cooldown (active or expired)."""
        return dict(self._cooldowns)

    def active_cooldowns(self, now: datetime) -> tuple[ScopedCooldown, ...]:
        """Scoped cooldowns still in force at ``now``."""
        return tuple(c for c in self._cooldowns.values() if c.active_at(now))

    def cooldown_for(self, key: str, now: datetime) -> ScopedCooldown | None:
        """The active cooldown under ``key``, or None when absent/expired."""
        found = self._cooldowns.get(key)
        if found is None or not found.active_at(now):
            return None
        return found

    def record_cooldown(self, cooldown: ScopedCooldown) -> None:
        """Store a scoped blocker, keeping the later deadline on conflict.

        A sibling route's success never deletes a provider/pool/account
        cooldown; only a later deadline for the same key replaces it. Does not
        save; the caller serializes the write.
        """
        existing = self._cooldowns.get(cooldown.key)
        if existing is not None and existing.until >= cooldown.until:
            return
        self._cooldowns[cooldown.key] = cooldown

    def clear_cooldown(self, key: str) -> None:
        """Explicitly drop a scoped blocker after a deliberate scope recovery."""
        self._cooldowns.pop(key, None)

    # -- dispatch permits (BOD-433, additive) ------------------------------

    def revocation_epoch(self, scope: DispatchScope) -> int:
        """Current per-scope revocation epoch; capture it when a proof starts.

        Read-only. ``commit_dispatch`` re-validates the epoch under the state
        lock, so a value captured here can never smuggle a stale proof through
        a revocation that lands in between.
        """
        if not isinstance(scope, DispatchScope):
            raise HealthCacheError("revocation epoch requires a DispatchScope")
        found = self._dispatch_scopes.get(scope.to_key())
        return found.epoch if found is not None else 0

    def latest_revocation_at(self, scope: DispatchScope) -> datetime | None:
        """Latest persisted revocation observation for the scope, or None.

        Read-only, same path as ``revocation_epoch``: the maximum
        ``observed_at`` among the scope's recorded revocations. Admission
        compares a passport's ``qualified_at`` against it, so a passport
        qualified at or before the latest revocation never re-authorizes
        dispatch even while still fresh.
        """
        if not isinstance(scope, DispatchScope):
            raise HealthCacheError("revocation lookup requires a DispatchScope")
        found = self._dispatch_scopes.get(scope.to_key())
        if found is None:
            return None
        return max((event.observed_at for event in found.revocations.values()), default=None)

    def permit_for_attempt(self, attempt_id: str) -> DispatchPermit | None:
        """The permit a consumed attempt minted, or None when absent."""
        found = self._dispatch_attempts.get(attempt_id)
        return found.permit if found is not None else None

    def dispatch_attempt_state(self, attempt_id: str) -> str | None:
        """Lifecycle state of a dispatch attempt; ``maybe_sent`` in phase 1."""
        found = self._dispatch_attempts.get(attempt_id)
        return found.state if found is not None else None

    def record_revocation(
        self,
        scope: DispatchScope,
        *,
        route_id: str,
        event_id: str,
        source_revision: str | None,
        observed_at: datetime,
    ) -> int:
        """Durably record one scoped negative; returns the scope epoch.

        Idempotent per ``(scope, event_id)``: replaying an event, including
        delayed replay after a restart, never raises the epoch again. Each
        accepted new negative increments the persisted per-scope epoch, so
        proofs captured earlier can no longer authorize dispatch. Skewed or
        future ``observed_at`` values are still negatives: the blocker stays
        in force rather than being dropped over a clock complaint.
        """
        if not isinstance(scope, DispatchScope):
            raise HealthCacheError("revocation requires a DispatchScope")
        if not isinstance(route_id, str) or not route_id.strip():
            raise HealthCacheError("revocation route_id must be non-empty")
        if not isinstance(event_id, str) or not event_id.strip():
            raise HealthCacheError("revocation event_id must be non-empty")
        if source_revision is not None and not isinstance(source_revision, str):
            raise HealthCacheError("revocation source_revision must be a string or None")
        observed = _aware(observed_at, "observed_at")
        epoch: int = 0

        def _mutate(cache: HealthCache) -> None:
            nonlocal epoch
            key = scope.to_key()
            record = cache._dispatch_scopes.get(key) or _DispatchScopeState()
            if event_id in record.revocations:
                epoch = record.epoch  # replayed negative: already in force
                return
            record.revocations[event_id] = _RevocationEvent(
                route_id=route_id,
                source_revision=source_revision,
                observed_at=observed,
                sequence=record.sequence + 1,
            )
            record.sequence += 1
            record.epoch += 1
            cache._dispatch_scopes[key] = record
            epoch = record.epoch

        self.merge_and_save(_mutate)
        return epoch

    def commit_dispatch(
        self,
        scope: DispatchScope,
        *,
        route_id: str,
        attempt_id: str,
        authorization_digest: str,
        expected_epoch: int,
        proof_deadline: datetime,
        qualified_at: datetime,
        now: datetime,
        deadline: float | None = None,
    ) -> DispatchPermit | None:
        """Linearize authorization at one durable commit (A04/A10).

        Under the state lock this re-reads the persisted revocation epochs and
        consumed attempts, then either denies (returns ``None``; nothing was
        sent, so phase-2 callers make zero transport/spawn calls) or atomically
        consumes the unique ``attempt_id`` and records its permit as MAYBE_SENT.
        Denies when the proof's captured epoch is no longer current (replayed
        older or fabricated evidence), when the attempt was already used
        (duplicates and late fenced writers), and when the proof is expired or
        stamped beyond the maximum proof validity (future observation
        timestamps never authorize). Active exact-route negatives and proofs
        qualified at or before the last route failure deny under the same lock,
        including after recovery. Positive-only observations do not revoke.
        A minted permit is the only authorization
        to dispatch; retries need a new attempt id and a new permit.
        """
        if not isinstance(scope, DispatchScope):
            raise HealthCacheError("dispatch commit requires a DispatchScope")
        if not isinstance(route_id, str) or not route_id.strip():
            raise HealthCacheError("dispatch route_id must be non-empty")
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise HealthCacheError("dispatch attempt_id must be non-empty")
        if not isinstance(authorization_digest, str):
            raise HealthCacheError("authorization_digest must be a string")
        if (
            isinstance(expected_epoch, bool)
            or not isinstance(expected_epoch, int)
            or expected_epoch < 0
        ):
            raise HealthCacheError("expected_epoch must be a non-negative integer")
        current = _aware(now, "now")
        due = _aware(proof_deadline, "proof_deadline")
        qualified = _aware(qualified_at, "qualified_at")
        if qualified > current or qualified >= due:
            return None
        if current >= due:
            return None  # basic proof expires at its deadline, equality included
        if due > current + timedelta(seconds=PERMIT_PROOF_MAX_VALIDITY_SECONDS):
            return None  # implied observation timestamp lies in the future
        permit: DispatchPermit | None = None

        def _mutate(cache: HealthCache) -> None:
            nonlocal permit
            entry = cache.entry(route_id)
            if entry is not None:
                last_failure = entry.last_failure_at or (
                    entry.checked_at if not entry.healthy else None
                )
                if not entry.healthy and entry.until > current:
                    return  # active exact-route negative, regardless of proof timestamp
                if last_failure is not None and qualified <= last_failure:
                    return  # recovery never resurrects proof captured before the failure
            record = cache._dispatch_scopes.get(scope.to_key()) or _DispatchScopeState()
            if expected_epoch != record.epoch:
                return  # superseded or fabricated epoch: stale/future proof
            if attempt_id in cache._dispatch_attempts:
                return  # consumed attempt: no second permit, no retry
            minted = DispatchPermit(
                permit_id=uuid.uuid4().hex,
                attempt_id=attempt_id,
                route_id=route_id,
                scope=scope,
                epoch=expected_epoch,
                not_after=due,
            )
            cache._dispatch_attempts[attempt_id] = _DispatchAttempt(
                permit=minted,
                state=PERMIT_STATE_MAYBE_SENT,
                committed_at=current,
                authorization_digest=authorization_digest,
            )
            permit = minted

        self.merge_and_save(_mutate, deadline=deadline)
        return permit


__all__ = [
    "AGENTIC_PROBE_TTL_SECONDS",
    "CATEGORY_AUTH",
    "CATEGORY_CATALOG_STALE",
    "CATEGORY_GONE",
    "CATEGORY_NOT_FOUND",
    "CATEGORY_OK",
    "CATEGORY_PAYMENT",
    "CATEGORY_PERMISSION",
    "CATEGORY_RATE_LIMITED",
    "CATEGORY_TIMEOUT",
    "CATEGORY_UPSTREAM",
    "DEFAULT_BUCKET_CAPACITY",
    "DEFAULT_BUCKET_WINDOW_SECONDS",
    "DEFAULT_EVIDENCE_FRESH_SECONDS",
    "ENV_CACHE_PATH",
    "EVIDENCE_FRESH_SECONDS",
    "FRESH_SECONDS",
    "HEALTH_CACHE_SCHEMA_VERSION",
    "LONG_BASE_SECONDS",
    "LONG_CAP_SECONDS",
    "MAX_EVIDENCE_FRESH_SECONDS",
    "MIN_EVIDENCE_FRESH_SECONDS",
    "PERMIT_PROOF_MAX_VALIDITY_SECONDS",
    "PERMIT_STATE_MAYBE_SENT",
    "RATE_LIMIT_SECONDS",
    "STATE_FRESH",
    "STATE_NEGATIVE",
    "STATE_STALE",
    "STATE_UNPROBED",
    "TRANSIENT_BASE_SECONDS",
    "TRANSIENT_CAP_SECONDS",
    "USABLE_SECONDS",
    "USABLE_STALE_GRACE_SECONDS",
    "DispatchPermit",
    "DispatchScope",
    "HealthCache",
    "HealthCacheError",
    "HealthEntry",
    "Lookup",
    "ProbeResult",
    "ScopedCooldown",
    "TokenBucket",
    "bucket_key",
    "classify_state",
    "default_cache_path",
    "format_datetime",
    "is_long_negative",
    "negative_seconds",
    "next_backoff_seconds",
    "parse_datetime",
    "usable_until",
]
