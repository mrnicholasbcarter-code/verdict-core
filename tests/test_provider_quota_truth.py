"""Recorded, redacted gateway evidence. No live requests or home writes."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verdict.admission import RuntimeEvidence, RuntimeObservation, admit
from verdict.orchestration.run import sanitize_connections
from verdict.orchestration.verified_models import EvidenceSnapshots, project_verified_models

NOW = datetime(2026, 10, 9, 3, 45, tzinfo=timezone.utc)
ROW = {"id": "cc/sonnet", "owned_by": "claude"}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("route", "key", "allowed"),
    [
        ("cx/gpt-5.5", "spark", True),
        ("codex/gpt-5.3-codex-spark", "codex", True),
        ("codex/Bengalfox", "codex", True),
        ("codex/Bengalfox", "spark", False),
        ("codex/gpt-5.5", "omniroute/codex/gpt-5.5", False),
        ("codex/gpt-5.5", "codex/gpt-5.5-mini", True),
        ("codex/gpt-5.5", "unrecognized", False),
        ("codex/gpt-5.5", "unsafe scope", False),
        ("cc/sonnet", "spark", False),
    ],
)
def test_codex_bucket_scope(reverse: bool, route: str, key: str, allowed: bool) -> None:
    provider = "claude" if route == "cc/sonnet" else "codex"
    window = {key: (NOW + timedelta(minutes=2)).isoformat()}
    connections = sanitize_connections(
        [
            {
                "provider": provider,
                "id": name,
                "isActive": True,
                "providerSpecificData": {"codexScopeRateLimitedUntil": window},
            }
            for name in ("a", "b")
        ]
    )
    if reverse:
        connections.reverse()
    admitted = admit(
        [{"id": route, "owned_by": provider}], connections, None, now=NOW, require_runtime=False
    )
    assert (route in admitted) is allowed


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("extra", "wide", "minutes"),
    [
        (5, None, 3),
        (0, None, 2),
        (-1, None, 2),
        (None, None, 3),
        (5, "provider:codex", 7),
        (5, "route:cx/gpt-5.5", 7),
    ],
)
def test_codex_limit_recovery(
    reverse: bool, extra: int | None, wide: str | None, minutes: int
) -> None:
    def stamp(n: int) -> str:
        return (NOW + timedelta(minutes=n)).isoformat()

    route = "cx/gpt-5.5"
    windows = [
        {"codex": stamp(2), route: stamp(extra) if extra is not None else "malformed"},
        {"spark": stamp(10), "codex": stamp(3)},
    ]
    connections = sanitize_connections(
        [
            {
                "provider": "codex",
                "id": str(index),
                "isActive": True,
                "providerSpecificData": {"codexScopeRateLimitedUntil": window},
            }
            for index, window in enumerate(windows)
        ]
    )
    if reverse:
        connections.reverse()
    runtime = (
        RuntimeEvidence(
            (RuntimeObservation(wide, "cooldown", "rate_limit", "test", until=stamp(7)),)
        )
        if wide
        else None
    )
    admitted = admit(
        [{"id": route, "owned_by": "codex"}], connections, runtime, now=NOW, require_runtime=False
    )
    assert route not in admitted
    assert admitted.first_failure(route).until == stamp(minutes)


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_missing_model_scope_blocks_live_gateway_restriction(provider: str) -> None:
    route = f"{provider}/x"
    until = (NOW + timedelta(minutes=5)).isoformat()
    base = {"provider": provider, "isActive": True}
    connections = sanitize_connections(
        [dict(base, id="a", scope_type="model", rateLimitedUntil=until), dict(base, id="b")]
    )
    result = admit(
        [{"id": route, "account_id": "b"}], connections, None, now=NOW, require_runtime=False
    )
    assert route not in result
    assert result.first_failure(route).until == until


@pytest.mark.parametrize("scope", [{}, {"scope_type": "unrecognized"}])
@pytest.mark.parametrize("expiry", [None, 0, -1])
def test_codex_scope_metadata_is_not_a_current_restriction(
    scope: dict[str, str], expiry: int | None
) -> None:
    route = "codex/x"
    raw = {"provider": "codex", "id": "a", "isActive": True, "scope_id": "a", **scope}
    if expiry is not None:
        raw["rateLimitedUntil"] = (NOW + timedelta(minutes=expiry)).isoformat()
    result = admit(
        [{"id": route}], sanitize_connections([raw]), None, now=NOW, require_runtime=False
    )
    assert route in result
    assert not result.launchable(route)


def connection():
    return json.loads(Path("tests/fixtures/provider_quota_truth.json").read_text())


def projected(conn, now=NOW):
    return project_verified_models([ROW], [conn], EvidenceSnapshots(), now=now).rows[0]


def test_sanitizer_keeps_evidence_not_error_text():
    raw = connection()
    raw["lastError"] += " someone@example.com Bearer private-secret"
    safe = sanitize_connections([raw])[0]
    assert safe["rateLimitedUntil"] == raw["rateLimitedUntil"]
    assert safe["lastError"] == "rate_limited"
    assert safe["updatedAt"] == raw["updatedAt"]
    assert safe["lastTested"] == raw["lastTested"]
    assert "someone" not in json.dumps(safe)


def test_current_cooldown_wins_over_full_quota_and_blocks_refresh():
    conn = connection() | {"quota_percent": 100.0}
    row = projected(conn)
    assert row.status.value == "UNAVAILABLE"
    assert row.refreshable is False
    assert row.cooldown_until.isoformat() == "2026-10-09T04:07:32.416000+00:00"
    evidence = row.to_dict()["availability_evidence"][0]
    assert evidence["quota_percent"] == 100.0
    assert evidence["availability"] == "COOLDOWN"
    assert evidence["source"] == "omniroute:/api/providers"
    assert evidence["age_seconds"] == 60
    assert admit([ROW], [conn], None, now=NOW, require_runtime=False).ids == frozenset()


def test_unknown_quota_never_uses_policy_thresholds():
    evidence = projected(connection()).to_dict()["availability_evidence"][0]
    assert evidence["quota_percent"] is None
    assert evidence["quota_display"] == "UNKNOWN"
    assert evidence["quota_window"] is None


def test_expired_cooldown_is_historical_not_current():
    later = datetime(2026, 10, 9, 4, 10, tzinfo=timezone.utc)
    conn = connection()
    row = projected(conn, later)
    ev = row.to_dict()["availability_evidence"][0]
    assert ev["observed_cooldown_until"] is not None
    assert ev["availability"] != "COOLDOWN"
    assert ev["age_seconds"] == 1560


def test_expired_provider_evidence_does_not_block_admission():
    later = datetime(2026, 10, 9, 4, 10, tzinfo=timezone.utc)
    result = admit([ROW], [connection()], None, now=later, require_runtime=False)
    assert result.ids == frozenset({"cc/sonnet"})
    assert result.records[0].health == "unknown"


def test_scoped_sibling_cooldown_does_not_sink_usable_account():
    blocked = connection() | {"account_id": "acct-a"}
    usable = {"provider": "claude", "account_id": "acct-b", "isActive": True}
    view = project_verified_models([ROW], [blocked, usable], EvidenceSnapshots(), now=NOW)
    assert view.rows[0].status.value != "UNAVAILABLE"
    assert len(view.rows[0].to_dict()["availability_evidence"]) == 2
    result = admit([ROW], [blocked, usable], None, now=NOW, require_runtime=False)
    assert result.ids == frozenset({"cc/sonnet"})


def test_recent_429_loses_to_newer_success_and_unbounded_old_error_is_unknown():
    from datetime import timedelta

    from verdict.availability import QuotaEvidence

    conn = connection()
    conn.pop("rateLimitedUntil")
    conn["updatedAt"] = (NOW - timedelta(seconds=10)).isoformat()
    evidence = QuotaEvidence.from_connection(conn)
    assert evidence.current_429(NOW)
    assert not evidence.current_429(NOW, NOW)
    assert not evidence.current_429(NOW + timedelta(seconds=60))


def test_pool_provider_model_records_remain_distinct():
    from verdict.availability import QuotaEvidence

    for scope in ("pool", "provider", "model", "account"):
        ev = QuotaEvidence.from_connection(
            connection() | {"scope_type": scope, "scope_id": "scope-one"}
        )
        assert ev.scope == scope
        assert ev.quota_percent is None


def test_verified_newer_success_beats_recent_429():
    from datetime import timedelta

    from verdict.orchestration.verified_models import snapshots_from_documents

    conn = connection()
    conn.pop("rateLimitedUntil")
    conn["updatedAt"] = (NOW - timedelta(seconds=10)).isoformat()
    snapshots = snapshots_from_documents(
        health_cache_doc={
            "schema_version": "1",
            "routes": {
                "cc/sonnet": {
                    "route_id": "cc/sonnet",
                    "healthy": True,
                    "category": "ok",
                    "checked_at": NOW.isoformat(),
                    "until": NOW.isoformat(),
                    "chat_ok": True,
                    "tool_ok": True,
                    "identity": "verified",
                    "consecutive_failures": 0,
                }
            },
        },
        now=NOW,
    )
    row = project_verified_models([ROW], [conn], snapshots, now=NOW).rows[0]
    assert row.status.value == "VERIFIED"
    assert row.to_dict()["availability_evidence"][0]["availability"] == "UNKNOWN"


def test_model_scoped_cooldown_does_not_block_another_model():
    conn = connection() | {"scope_type": "model", "scope_id": "cc/other"}
    row = projected(conn)
    assert row.status.value != "UNAVAILABLE"
    assert admit([ROW], [conn], None, now=NOW, require_runtime=False).ids == frozenset(
        {"cc/sonnet"}
    )


def test_account_binding_does_not_use_a_healthy_sibling():
    row = ROW | {"account_id": "acct-a"}
    blocked = connection() | {"account_id": "acct-a"}
    sibling = {"provider": "claude", "isActive": True, "account_id": "acct-b"}
    view = project_verified_models([row], [blocked, sibling], EvidenceSnapshots(), now=NOW)
    assert view.rows[0].status.value == "UNAVAILABLE"
    assert not admit([row], [blocked, sibling], None, now=NOW, require_runtime=False).ids


def test_snapshot_success_hint_supersedes_429_without_authorizing_launch():
    from datetime import timedelta

    from verdict.admission import RuntimeEvidence, RuntimeObservation

    conn = connection()
    conn.pop("rateLimitedUntil")
    conn["updatedAt"] = (NOW - timedelta(seconds=10)).isoformat()
    runtime = RuntimeEvidence(
        (
            RuntimeObservation(
                "route:cc/sonnet", "success_hint", "ok", "health_cache", observed_at=NOW.isoformat()
            ),
        ),
        ("health_cache",),
    )
    result = admit([ROW], [conn], runtime, now=NOW)
    assert result.ids == frozenset({"cc/sonnet"})
    assert result.records[0].health == "unknown"
    assert not result.launchable("cc/sonnet")


def test_sanitizer_drops_raw_ids_and_free_text_but_keeps_scoping_tokens() -> None:
    """Review F1: no raw connection/account ids, emails or names leave the sanitizer."""
    from verdict.orchestration.run import opaque_connection_token, sanitize_connections

    raw = {
        "connections": [
            {
                "id": "4f3c-raw-connection-id",
                "provider": "claude",
                "isActive": True,
                "email": "person@example.com",
                "name": "Personal Max",
                "displayName": "Person",
                "lastError": "429 account rate limit for person@example.com Bearer sk-secret",
                "lastErrorAt": "2026-10-01T00:00:00Z",
                "rateLimitedUntil": "2026-10-10T09:00:00Z",
            }
        ]
    }
    [item] = sanitize_connections(raw)
    dumped = repr(item)
    for secret in ("4f3c-raw-connection-id", "person@example.com", "Personal Max", "sk-secret"):
        assert secret not in dumped
    token = opaque_connection_token("4f3c-raw-connection-id")
    assert item["id"] == token and item["account_id"] == token
    assert item["lastError"] == "rate_limited"
    assert item["lastErrorAt"] == "2026-10-01T00:00:00Z"


def test_old_429_uses_its_own_error_time_not_the_refresh_time() -> None:
    """Review F3: a refreshed updatedAt must not make an old 429 current."""
    from datetime import datetime, timezone

    from verdict.availability import QuotaEvidence

    now = datetime(2026, 10, 10, 9, tzinfo=timezone.utc)
    evidence = QuotaEvidence.from_connection(
        {
            "provider": "claude",
            "isActive": True,
            "lastError": "rate_limited",
            "lastErrorAt": "2026-10-01T00:00:00Z",
            "updatedAt": "2026-10-10T08:59:30Z",
        }
    )
    assert evidence.current_429(now) is False


def test_admission_record_time_is_now_even_after_an_older_success_hint() -> None:
    """A success hint older than now must not leak into other records' observed_at.

    Regression: a walrus inside a generator bound ``stamp`` in admit's scope
    (PEP 572), replacing the ``_iso(now)`` default with the hint's datetime.
    """
    from datetime import timedelta

    from verdict.admission import RuntimeEvidence, RuntimeObservation, _iso

    conn = connection()
    conn.pop("rateLimitedUntil", None)
    conn.pop("lastError", None)
    earlier = (NOW - timedelta(hours=1)).isoformat()
    runtime = RuntimeEvidence(
        (
            RuntimeObservation(
                "route:cc/sonnet", "success_hint", "ok", "health_cache", observed_at=earlier
            ),
        ),
        ("health_cache",),
    )
    result = admit([ROW], [conn], runtime, now=NOW)
    observed = result.records[0].observed_at
    assert isinstance(observed, str)
    assert observed == _iso(NOW)


def test_account_binding_holds_after_sanitizing_connections() -> None:
    """Re-review R1: raw inventory account ids must match sanitized connection tokens."""
    from verdict.orchestration.run import sanitize_connections

    row = ROW | {"account_id": "Acct-A"}
    blocked = connection() | {"id": "Acct-A"}
    sibling = {"provider": "claude", "isActive": True, "id": "acct-b"}
    conns = sanitize_connections({"connections": [blocked, sibling]})
    view = project_verified_models([row], conns, EvidenceSnapshots(), now=NOW)
    assert view.rows[0].status.value == "UNAVAILABLE"
    assert not admit([row], conns, None, now=NOW, require_runtime=False).ids
