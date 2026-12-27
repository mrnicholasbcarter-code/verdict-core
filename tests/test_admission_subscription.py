"""Canonical admission tests for subscription capacity evidence."""

from datetime import datetime, timedelta, timezone

import pytest

from verdict.admission import (
    AdmissionBypassError,
    AdmissionStage,
    RuntimeEvidence,
    RuntimeObservation,
    admit,
)
from verdict.capacity_models import (
    CapacityFailureClass,
    CapacityObservationError,
    CapacityPool,
    CapacitySnapshot,
    ConnectionIdentity,
    EvidenceAuthority,
)
from verdict.orchestration.run import sanitize_connections
from verdict.subscription_headroom import DEFAULT_SUBSCRIPTION_FRESHNESS_TTL_SECONDS

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _snapshot(
    *pools: CapacityPool,
    errors: tuple[CapacityObservationError, ...] = (),
    observed_at: datetime = NOW,
    fresh_until: datetime | None = None,
    account_id: str = "acct-123",
) -> CapacitySnapshot:
    return CapacitySnapshot(
        identity=ConnectionIdentity(provider_id="openai", account_id=account_id, adapter_id="test"),
        source_kind="direct_provider",
        authority=EvidenceAuthority.PROVIDER_API,
        observed_at=observed_at,
        fresh_until=fresh_until,
        pools=pools,
        errors=errors,
    )


def _inventory() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    return (
        [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}],
        [{"provider": "openai", "account_id": "acct-123", "isActive": True, "testStatus": "ok"}],
    )


def test_explicit_subscription_exhaustion_hard_drop() -> None:
    inventory = [
        {"id": "openai/acct-123/subscription/gpt-4", "owned_by": "openai/acct-123/subscription"}
    ]
    connections = [
        {"provider": "openai", "account_id": "acct-123", "isActive": True, "testStatus": "ok"}
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[_snapshot(CapacityPool("subscription", status="exhausted"))],
    )
    record = result.record_for("openai/acct-123/subscription/gpt-4")
    assert record is not None and not record.admitted
    assert record.first_failed_stage == AdmissionStage.AVAILABLE
    assert record.reason == "subscription_exhaustion"


def test_snapshot_exhaustion_is_canonical_hard_drop() -> None:
    inventory, connections = _inventory()
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[_snapshot(CapacityPool("rolling", status="exhausted"))],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None and not record.admitted
    assert record.first_failed_stage == AdmissionStage.AVAILABLE
    assert record.reason == "subscription_exhaustion"


def test_stale_snapshot_does_not_overwrite_fresh_route_evidence() -> None:
    inventory, connections = _inventory()
    stale_time = NOW.replace(year=2025, month=12, day=1)
    stale = _snapshot(
        CapacityPool("rolling", status="exhausted"), observed_at=stale_time, fresh_until=stale_time
    )
    runtime = RuntimeEvidence(
        (RuntimeObservation("route:openai/gpt-4", "healthy", "probe", "probe", NOW.isoformat()),),
        ("probe",),
    )
    result = admit(inventory, connections, runtime, now=NOW, subscription_snapshots=[stale])
    record = result.record_for("openai/gpt-4")
    assert record is not None and record.admitted and record.health == "healthy"


def test_distinct_pool_windows_keep_identity_and_reset_metadata() -> None:
    from verdict.subscription_headroom import subscription_observations

    reset_a, reset_b = NOW.replace(hour=2), NOW.replace(hour=3)
    observations, _ = subscription_observations(
        [
            _snapshot(
                CapacityPool("daily", status="constrained", reset_at=reset_a),
                CapacityPool("monthly", status="available", reset_at=reset_b),
            )
        ],
        now=NOW,
    )
    assert [row["pool_id"] for row in observations] == ["daily", "monthly"]
    assert [row["reset_at"] for row in observations] == [reset_a.isoformat(), reset_b.isoformat()]


def test_subscription_snapshot_lockout_precedes_availability() -> None:
    inventory, connections = _inventory()
    snapshot = _snapshot(
        CapacityPool("daily", status="available"),
        errors=(CapacityObservationError(CapacityFailureClass.PERMISSION_DENIED, "denied"),),
    )
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[snapshot],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None and not record.admitted
    assert record.first_failed_stage == AdmissionStage.ENTITLED
    assert record.reason == "lockout"


def test_exhausted_account_does_not_drop_route_for_active_sibling_account() -> None:
    """F1 / M1: acct-a exhausted, acct-b available and both active -> acct-b stays admitted."""
    inventory = [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {"provider": "openai", "account_id": "acct-b", "isActive": True, "testStatus": "ok"},
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(CapacityPool("s", status="exhausted"), account_id="acct-a"),
            _snapshot(CapacityPool("s", status="available"), account_id="acct-b"),
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert record.admitted, record.to_dict()


def test_connection_without_account_id_rejects_foreign_account_evidence() -> None:
    """F1 / M1: a connection without account_id must not inherit foreign-account evidence."""
    inventory, _ = _inventory()
    connections = [{"provider": "openai", "isActive": True, "testStatus": "ok"}]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(CapacityPool("s", status="exhausted"), account_id="acct-a")
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert record.admitted, record.to_dict()


def test_workspace_scope_isolates_foreign_workspace_exhaustion() -> None:
    """M2: exhausted evidence for a foreign workspace must not drop the active workspace."""
    inventory = [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}]
    connections = [
        {
            "provider": "openai",
            "account_id": "acct-123",
            "workspace_id": "ws-active",
            "isActive": True,
            "testStatus": "ok",
        }
    ]

    def _ws_snapshot(status: str, workspace_id: str) -> CapacitySnapshot:
        return CapacitySnapshot(
            identity=ConnectionIdentity(
                provider_id="openai",
                account_id="acct-123",
                adapter_id="test",
                workspace_id=workspace_id,
            ),
            source_kind="direct_provider",
            authority=EvidenceAuthority.PROVIDER_API,
            observed_at=NOW,
            fresh_until=NOW + timedelta(minutes=5),
            pools=(CapacityPool("shared", status=status),),
        )

    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _ws_snapshot("exhausted", "ws-foreign"),
            _ws_snapshot("available", "ws-active"),
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert record.admitted, record.to_dict()


def test_default_freshness_ttl_rejects_snapshot_without_fresh_until() -> None:
    """M3: a snapshot with no fresh_until must expire after the default TTL, not forever."""
    inventory, connections = _inventory()
    stale = _snapshot(
        CapacityPool("rolling", status="exhausted"),
        observed_at=NOW - timedelta(seconds=DEFAULT_SUBSCRIPTION_FRESHNESS_TTL_SECONDS + 1),
        fresh_until=None,
    )
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[stale],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert record.admitted, record.to_dict()
    assert record.reason == "admitted_unverified"


def test_default_freshness_ttl_still_applies_snapshot_within_window() -> None:
    """M3 (direction check): a snapshot inside the default TTL must still apply."""
    inventory, connections = _inventory()
    fresh_enough = _snapshot(
        CapacityPool("rolling", status="exhausted"),
        observed_at=NOW - timedelta(seconds=60),
        fresh_until=None,
    )
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[fresh_enough],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None and not record.admitted
    assert record.reason == "subscription_exhaustion"


def test_unknown_headroom_admitted_but_not_launchable_without_confirmation() -> None:
    """M4: an unknown-headroom snapshot must be gated even with a separate healthy route probe."""
    inventory, connections = _inventory()
    runtime = RuntimeEvidence(
        (RuntimeObservation("route:openai/gpt-4", "healthy", "probe", "probe", NOW.isoformat()),),
        ("probe",),
    )
    result = admit(
        inventory,
        connections,
        runtime,
        now=NOW,
        subscription_snapshots=[_snapshot(CapacityPool("s", status="unknown"))],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert record.admitted
    assert record.reason == "subscription_unknown"
    assert record.health == "unknown"
    assert not result.launchable("openai/gpt-4")
    with pytest.raises(AdmissionBypassError):
        result.require_launchable("openai/gpt-4", surface="test")


def test_launchable_blocks_unknown_headroom_until_confirmed() -> None:
    """M5: launchable() must reject subscription_unknown before, and allow it after, confirm."""
    inventory, connections = _inventory()
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[_snapshot(CapacityPool("s", status="unknown"))],
    )
    assert not result.launchable("openai/gpt-4")
    confirmed = result.record_confirmation(
        "openai/gpt-4", healthy=True, source="bounded-confirm", observed_at=NOW.isoformat()
    )
    assert confirmed.launchable("openai/gpt-4")
    assert confirmed.require_launchable("openai/gpt-4", surface="test").route_id == "openai/gpt-4"


def test_reset_at_is_preserved_in_admission_record_dict() -> None:
    """M6: reset_at must survive into the canonical AdmissionRecord.to_dict()."""
    inventory, connections = _inventory()
    reset_at = NOW + timedelta(hours=1)
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(
                CapacityPool("s", status="cooldown", reset_at=reset_at, retry_after_seconds=60)
            )
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    as_dict = record.to_dict()
    assert as_dict["reset_at"] == reset_at.isoformat(), as_dict


@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        (CapacityFailureClass.CONCURRENCY_LIMIT, "concurrency_limit"),
        (CapacityFailureClass.PROVIDER_OVERLOAD, "provider_overload"),
    ],
)
def test_distinct_capacity_failure_classes_hard_drop(
    failure: CapacityFailureClass, expected_reason: str
) -> None:
    """M7 / M8: concurrency and overload errors must classify and hard-drop distinctly."""
    inventory, connections = _inventory()
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(errors=(CapacityObservationError(failure, failure.value),))
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None and not record.admitted
    assert record.first_failed_stage == AdmissionStage.AVAILABLE
    assert record.reason == expected_reason


def test_launchable_guard_blocks_unknown_reason_even_if_health_marked_healthy() -> None:
    """M5: launchable() must not fall through to the health=="healthy" check for
    subscription_unknown/constrained reasons, even if health is (incorrectly)
    healthy. This guards derived states -- narrow()/record_confirmation() reuse
    the same _derive() path -- from ever bypassing the unknown-headroom gate.
    """
    from dataclasses import replace

    inventory, connections = _inventory()
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[_snapshot(CapacityPool("s", status="unknown"))],
    )
    forced_records = tuple(
        replace(r, health="healthy") if r.route_id == "openai/gpt-4" else r for r in result.records
    )
    forced = result._derive(forced_records, "TEST:force-healthy-unknown")
    forced_record = forced.record_for("openai/gpt-4")
    assert forced_record is not None
    assert forced_record.reason == "subscription_unknown"
    assert forced_record.health == "healthy"
    assert not forced.launchable("openai/gpt-4")


def test_pool_pinned_route_keeps_own_account_exhaustion_despite_viable_sibling() -> None:
    """F4: a route pinned to acct-a by pool marker must keep acct-a's exhaustion.

    A viable sibling account cannot serve a route that a subscription_pool_id
    binds to the exhausted account, so the sibling must not suppress the
    evidence. Asserts the restrictive direction.
    """
    inventory = [
        {
            "id": "openai/gpt-4",
            "owned_by": "openai",
            "capabilities": {},
            "subscription_pool_id": "openai/acct-a/subscription",
        }
    ]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {"provider": "openai", "account_id": "acct-b", "isActive": True, "testStatus": "ok"},
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(
                CapacityPool("openai/acct-a/subscription", status="exhausted"), account_id="acct-a"
            )
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert not record.admitted, record.to_dict()
    assert record.first_failed_stage == AdmissionStage.AVAILABLE
    assert record.reason == "subscription_exhaustion"
    assert not result.launchable("openai/gpt-4")


def test_encoded_account_route_keeps_lockout_despite_viable_sibling() -> None:
    """F4: an ENTITLED-stage lockout on the route's own account is never cleared.

    The route id encodes acct-a, so acct-a's expired credentials bind to it. A
    viable acct-b sibling must not clear an auth failure. Restrictive direction.
    """
    inventory = [{"id": "openai/acct-a/gpt-4", "owned_by": "openai/acct-a", "capabilities": {}}]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {"provider": "openai", "account_id": "acct-b", "isActive": True, "testStatus": "ok"},
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(
                errors=(CapacityObservationError(CapacityFailureClass.AUTH_EXPIRED, "expired"),),
                account_id="acct-a",
            )
        ],
    )
    record = result.record_for("openai/acct-a/gpt-4")
    assert record is not None
    assert not record.admitted, record.to_dict()
    assert record.first_failed_stage == AdmissionStage.ENTITLED
    assert record.reason == "lockout"
    assert not result.launchable("openai/acct-a/gpt-4")


def test_agnostic_route_keeps_lockout_despite_viable_sibling() -> None:
    """F4: lockout is not suppressible even for an account-agnostic route.

    Auth, payment and permission failures are hard ENTITLED-stage floors. Only
    exhausted/cooldown evidence is ever suppressible by a sibling account.
    """
    inventory = [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {"provider": "openai", "account_id": "acct-b", "isActive": True, "testStatus": "ok"},
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(
                errors=(
                    CapacityObservationError(CapacityFailureClass.PERMISSION_DENIED, "denied"),
                ),
                account_id="acct-a",
            )
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert not record.admitted, record.to_dict()
    assert record.first_failed_stage == AdmissionStage.ENTITLED
    assert record.reason == "lockout"


def test_sibling_with_bad_test_status_does_not_confer_viability() -> None:
    """F4: a sibling must be positively viable to suppress exhaustion evidence.

    acct-b's connection reports testStatus=error, so it cannot serve the route.
    Absence of bad subscription evidence for acct-b is not viability, and
    acct-a's exhaustion must stand. Restrictive direction.
    """
    inventory = [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {"provider": "openai", "account_id": "acct-b", "isActive": True, "testStatus": "error"},
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(CapacityPool("s", status="exhausted"), account_id="acct-a")
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert not record.admitted, record.to_dict()
    assert record.first_failed_stage == AdmissionStage.AVAILABLE
    assert record.reason == "subscription_exhaustion"
    assert not result.launchable("openai/gpt-4")


def test_rate_limited_sibling_does_not_confer_viability() -> None:
    """F4 (direction check): a sibling under a live rate-limit window is not viable.

    acct-b carries a future rate_limited_until window for the route, so it
    cannot stand in for exhausted acct-a.
    """
    inventory = [{"id": "openai/gpt-4", "owned_by": "openai", "capabilities": {}}]
    connections = [
        {"provider": "openai", "account_id": "acct-a", "isActive": True, "testStatus": "ok"},
        {
            "provider": "openai",
            "account_id": "acct-b",
            "isActive": True,
            "testStatus": "ok",
            "rate_limited_until": {"openai/gpt-4": (NOW + timedelta(hours=1)).isoformat()},
        },
    ]
    result = admit(
        inventory,
        connections,
        RuntimeEvidence(),
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[
            _snapshot(CapacityPool("s", status="exhausted"), account_id="acct-a")
        ],
    )
    record = result.record_for("openai/gpt-4")
    assert record is not None
    assert not record.admitted, record.to_dict()
    assert not result.launchable("openai/gpt-4")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("binding", "sibling", "allowed"),
    [
        ({}, {}, True),
        ({"account_id": "a"}, {}, False),
        ({"account_id": "b"}, {}, True),
        ({"account_id": "missing"}, {}, False),
        ({"pool_id": "one"}, {}, False),
        ({"subscription_pool_id": "two"}, {}, True),
        ({"workspace_id": "other"}, {}, True),
        ({"workspace_id": "here"}, {}, False),
        ({"account_id": "b", "pool_id": "one"}, {}, False),
        ({}, {"id": None}, False),
        ({}, {"id": "a"}, False),
        ({}, {"isActive": False}, False),
        ({}, {"testStatus": "deactivated"}, False),
        ({}, {"testStatus": "credits_exhausted"}, False),
        ({}, {"authType": "apikey"}, False),
        ({}, {"provider": "cx"}, False),
        ({}, {"quota_percent": 0}, False),
        ({"account_id": "b"}, {"testStatus": "deactivated"}, False),
        ({"account_id": "b"}, {"testStatus": "credits_exhausted"}, False),
    ],
)
def test_codex_scope_and_binding(
    reverse: bool, binding: dict[str, str], sibling: dict[str, object], allowed: bool
) -> None:
    route = "cx/gpt-5.5"
    row = {"id": route, "owned_by": "codex", **binding}
    base = {"provider": "codex", "isActive": True, "authType": "oauth", "testStatus": "ok"}
    windows = {"codex": (NOW + timedelta(minutes=5)).isoformat()}
    connections = sanitize_connections(
        [
            dict(
                base,
                id="a",
                pool_id="one",
                workspace_id="here",
                providerSpecificData={"codexScopeRateLimitedUntil": windows},
            ),
            {**base, "id": "b", "pool_id": "two", "workspace_id": "other", **sibling},
        ]
    )
    if reverse:
        connections.reverse()
    admitted = admit([row], connections, None, now=NOW, require_runtime=False)
    assert (route in admitted) is allowed


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("category", ["payment", "permission", "lockout", "authentication"])
def test_codex_exhaustion_does_not_erase_hard_denial(reverse: bool, category: str) -> None:
    route = "codex/gpt-5.5"
    connections = sanitize_connections(
        [{"provider": "codex", "isActive": True, "id": name} for name in ("a", "b")]
    )
    if reverse:
        connections.reverse()
    runtime = RuntimeEvidence(
        (
            RuntimeObservation(
                "provider:codex", "exhausted", "quota_exhausted", "test", account_id="a"
            ),
            RuntimeObservation("provider:codex", "unauthorized", category, "test", account_id="a"),
        )
    )
    admitted = admit([{"id": route}], connections, runtime, now=NOW, require_runtime=False)
    assert route not in admitted
    assert admitted.first_failure(route).reason == category


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("scope", ["provider", "pool", "model", "unknown"])
def test_codex_wider_limit_survives_binding(reverse: bool, scope: str) -> None:
    route = "cx/gpt-5.5"
    row = {"id": route, "owned_by": "codex-app-server", "account_id": "b"}
    base = {"provider": "codex", "isActive": True, "pool_id": "shared"}
    connections = sanitize_connections(
        [
            dict(
                base,
                id="a",
                scope_type=scope,
                model=route,
                rateLimitedUntil=(NOW + timedelta(minutes=3)).isoformat(),
            ),
            dict(base, id="b"),
        ]
    )
    if reverse:
        connections.reverse()
    assert route not in admit([row], connections, None, now=NOW, require_runtime=False)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("key", "allowed"),
    [("account:b", False), ("pool:shared", False), ("pool:other", True), ("provider:codex", False)],
)
def test_codex_scoped_runtime_blockers(reverse: bool, key: str, allowed: bool) -> None:
    route = "cx/gpt-5.5"
    row = {"id": route, "owned_by": "codex-app-server"}
    base = {"provider": "codex", "isActive": True, "pool_id": "shared"}
    until = (NOW + timedelta(minutes=5)).isoformat()
    connections = sanitize_connections(
        [dict(base, id="a", rateLimitedUntil=until), dict(base, id="b")]
    )
    if reverse:
        connections.reverse()
    runtime = RuntimeEvidence(
        (RuntimeObservation(key, "cooldown", "rate_limit", "test", until=until),)
    )
    admitted = admit([row], connections, runtime, now=NOW, require_runtime=False)
    assert (route in admitted) is allowed


@pytest.mark.parametrize("reverse", [False, True])
def test_codex_encoded_account_uses_only_its_own_window(reverse: bool) -> None:
    route = "codex/a/gpt-5.5"
    row = {"id": route, "owned_by": "codex/a"}
    base = {"provider": "codex", "isActive": True}
    until = (NOW + timedelta(minutes=5)).isoformat()
    connections = sanitize_connections(
        [dict(base, id="a"), dict(base, id="b", rateLimitedUntil=until)]
    )
    if reverse:
        connections.reverse()
    assert route in admit([row], connections, None, now=NOW, require_runtime=False)


def test_non_codex_legacy_pool_without_connection_marker_keeps_subscription() -> None:
    inventory, connections = _inventory()
    inventory[0]["subscription_pool_id"] = "daily"
    admitted = admit(
        inventory,
        connections,
        None,
        now=NOW,
        require_runtime=False,
        subscription_snapshots=[_snapshot(CapacityPool("daily", status="available"))],
    )
    assert "openai/gpt-4" in admitted


@pytest.mark.parametrize("provider", ["codex", "openai"])
def test_blocked_account_health_does_not_authorize_an_unproven_sibling(provider: str) -> None:
    route = f"{provider}/gpt-5.5"
    connections = sanitize_connections(
        [{"provider": provider, "isActive": True, "id": name} for name in ("a", "b")]
    )
    runtime = RuntimeEvidence(
        (
            RuntimeObservation(
                f"provider:{provider}", "exhausted", "quota_exhausted", "test", account_id="a"
            ),
            RuntimeObservation(
                f"provider:{provider}", "healthy", "credits", "test", account_id="a"
            ),
        )
    )
    result = admit(
        [{"id": route, "owned_by": provider}], connections, runtime, now=NOW, require_runtime=False
    )
    assert route in result
    assert not result.launchable(route)


def test_canonical_codex_pool_cooldown_is_wide() -> None:
    route = "cx/gpt-5.5"
    connections = sanitize_connections(
        [{"provider": "codex", "isActive": True, "id": name} for name in ("a", "b")]
    )
    until = (NOW + timedelta(minutes=5)).isoformat()
    runtime = RuntimeEvidence(
        (RuntimeObservation("pool:codex", "cooldown", "payment", "test", until=until),)
    )
    result = admit(
        [{"id": route, "owned_by": "codex"}], connections, runtime, now=NOW, require_runtime=False
    )
    assert route not in result
    assert result.first_failure(route).reason == "payment"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("binding", [{}, {"account_id": "b"}])
def test_pool_scope_remains_wide_when_observation_names_an_account(
    reverse: bool, binding: dict[str, str]
) -> None:
    route = "cx/gpt-5.5"
    connections = sanitize_connections(
        [
            {"provider": "codex", "isActive": True, "id": name, "pool_id": "shared"}
            for name in ("a", "b")
        ]
    )
    until = (NOW + timedelta(minutes=5)).isoformat()
    runtime = RuntimeEvidence(
        (
            RuntimeObservation(
                "pool:shared", "cooldown", "rate_limit", "test", until=until, account_id="a"
            ),
        )
    )
    if reverse:
        connections.reverse()
    row = {"id": route, "owned_by": "codex", **binding}
    result = admit([row], connections, runtime, now=NOW, require_runtime=False)
    assert route not in result
    assert result.first_failure(route).until == until


def test_pool_scope_does_not_transfer_account_health_to_bound_sibling() -> None:
    route = "codex/x"
    connections = sanitize_connections(
        [{"provider": "codex", "isActive": True, "id": "b", "pool_id": "shared"}]
    )
    runtime = RuntimeEvidence(
        (RuntimeObservation("pool:shared", "healthy", "credits", "test", account_id="a"),)
    )
    result = admit(
        [{"id": route, "account_id": "b"}], connections, runtime, now=NOW, require_runtime=False
    )
    assert route in result
    assert not result.launchable(route)


def test_quota_scope_id_overrides_containing_connection_account() -> None:
    route = "cx/gpt-5.5"
    until = (NOW + timedelta(minutes=5)).isoformat()
    connections = sanitize_connections(
        [
            {
                "provider": "codex",
                "isActive": True,
                "id": "a",
                "scope_type": "account",
                "scope_id": "b",
                "rateLimitedUntil": until,
            },
            {"provider": "codex", "isActive": True, "id": "b"},
        ]
    )
    result = admit(
        [{"id": route, "owned_by": "codex", "account_id": "b"}],
        connections,
        None,
        now=NOW,
        require_runtime=False,
    )
    assert route not in result
    assert result.first_failure(route).until == until


@pytest.mark.parametrize("scope", ["account:a", "pool:codex", "provider:codex"])
def test_encoded_codex_account_applies_account_runtime_blocker(scope: str) -> None:
    route = "codex/a/gpt-5.5"
    connections = sanitize_connections(
        [{"provider": "codex", "isActive": True, "id": name} for name in ("a", "b")]
    )
    runtime = RuntimeEvidence(
        (RuntimeObservation(scope, "unauthorized", "authentication", "test"),)
    )
    result = admit(
        [{"id": route, "owned_by": "codex/a"}], connections, runtime, now=NOW, require_runtime=False
    )
    assert route not in result
    assert result.first_failure(route).reason == "authentication"


def test_workspace_binding_survives_connection_sanitization() -> None:
    route = "cx/gpt-5.5"
    connections = sanitize_connections(
        [
            {"provider": "codex", "isActive": True, "id": "a", "workspace_id": "here"},
            {"provider": "codex", "isActive": True, "id": "b", "workspace_id": "other"},
        ]
    )
    assert route in admit(
        [{"id": route, "owned_by": "codex", "workspace_id": "here"}],
        connections,
        None,
        now=NOW,
        require_runtime=False,
    )


def test_other_model_quota_cooldown_does_not_sink_rescue_connection() -> None:
    route = "codex/x"
    until = (NOW + timedelta(minutes=5)).isoformat()
    connections = sanitize_connections(
        [
            {
                "provider": "codex",
                "isActive": True,
                "id": "a",
                "providerSpecificData": {"codexScopeRateLimitedUntil": {"codex": until}},
            },
            {
                "provider": "codex",
                "isActive": True,
                "id": "b",
                "scope_type": "model",
                "model": "codex/y",
                "rateLimitedUntil": until,
            },
        ]
    )
    assert route in admit(
        [{"id": route, "owned_by": "codex"}], connections, None, now=NOW, require_runtime=False
    )
