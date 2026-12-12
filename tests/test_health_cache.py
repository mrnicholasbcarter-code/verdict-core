"""Health-cache TTL math, buckets, and the prove-at-rest prober.

No network. Probe outcomes are replayed from an injected transport. The large
cycle uses a trimmed eligibility snapshot: route id, provider, and capacity
only, with host paths removed.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict.capacity import capacity_of
from verdict.orchestration.contracts import CapacityClass
from verdict.orchestration.health_cache import (
    AGENTIC_FAILURE_SOURCE_ACCEPTANCE,
    AGENTIC_FAILURE_SOURCE_LEGACY,
    AGENTIC_FAILURE_SOURCE_PROBE,
    AGENTIC_RECOVERY_IGNORED_CATEGORIES,
    AGENTIC_RECOVERY_PASSES,
    CATEGORY_AUTH,
    CATEGORY_CATALOG_STALE,
    CATEGORY_GONE,
    CATEGORY_MODEL_MISMATCH,
    CATEGORY_NOT_FOUND,
    CATEGORY_OK,
    CATEGORY_PAYMENT,
    CATEGORY_PERMISSION,
    CATEGORY_RATE_LIMITED,
    CATEGORY_TIMEOUT,
    CATEGORY_UPSTREAM,
    EVIDENCE_FRESH_SECONDS,
    LONG_BASE_SECONDS,
    LONG_CAP_SECONDS,
    STATE_FRESH,
    STATE_NEGATIVE,
    STATE_STALE,
    STATE_UNPROBED,
    TRANSIENT_BASE_SECONDS,
    TRANSIENT_CAP_SECONDS,
    USABLE_SECONDS,
    HealthCache,
    HealthEntry,
    ProbeResult,
    agentic_capability,
    agentic_recovery_applies,
    classify_state,
    format_datetime,
    negative_seconds,
    next_backoff_seconds,
)
from verdict.prove_at_rest import AdmittedRoute, ProbeExchange, Prober, order_cycle, status_report

NOW = datetime(2026, 9, 29, 5, 0, tzinfo=timezone.utc)


def _at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# TTL math
# ---------------------------------------------------------------------------


def test_healthy_windows() -> None:
    assert EVIDENCE_FRESH_SECONDS == 6 * 60 * 60
    assert USABLE_SECONDS == EVIDENCE_FRESH_SECONDS + 1200
    assert (
        classify_state(
            healthy=True, checked_at=NOW, until=_at(USABLE_SECONDS), now=_at(2 * 60 * 60)
        )
        == STATE_FRESH
    )
    assert (
        classify_state(
            healthy=True, checked_at=NOW, until=_at(USABLE_SECONDS), now=_at(EVIDENCE_FRESH_SECONDS)
        )
        == STATE_STALE
    )


@pytest.mark.parametrize("after_fresh, expected", [(1199, STATE_STALE), (1200, STATE_UNPROBED)])
def test_healthy_evidence_retains_only_twenty_minutes_of_stale_grace(
    tmp_path: Path, after_fresh: int, expected: str
) -> None:
    cache = HealthCache(tmp_path / "health.json")
    cache.record("p/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)

    assert cache.lookup("p/m", _at(EVIDENCE_FRESH_SECONDS + after_fresh)).state == expected


def test_evidence_freshness_override_is_honoured_and_bounded(monkeypatch) -> None:
    from verdict.orchestration import health_cache

    for value, expected in (("7200", 7200), ("1", 60), ("1728000", 172800)):
        monkeypatch.setenv("VERDICT_EVIDENCE_FRESH_SECONDS", value)
        assert health_cache._evidence_fresh_seconds() == expected

    for value in ("not-a-number", "nan", "inf"):
        monkeypatch.setenv("VERDICT_EVIDENCE_FRESH_SECONDS", value)
        assert health_cache._evidence_fresh_seconds() == 6 * 60 * 60

    for value in ("-10", "1"):
        monkeypatch.setenv("VERDICT_EVIDENCE_FRESH_SECONDS", value)
        assert health_cache._evidence_fresh_seconds() == 60

    monkeypatch.delenv("VERDICT_EVIDENCE_FRESH_SECONDS", raising=False)
    assert health_cache._evidence_fresh_seconds() == 6 * 60 * 60


def test_two_hour_old_healthy_entry_remains_fresh_and_new_failure_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VERDICT_EVIDENCE_FRESH_SECONDS", raising=False)
    cache = HealthCache(tmp_path / "health.json")
    cache.record(
        "p/m",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True),
        NOW - timedelta(hours=2),
    )
    assert cache.lookup("p/m", NOW).state == STATE_FRESH

    cache.record("p/m", ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False), NOW)
    assert cache.lookup("p/m", NOW).state == STATE_NEGATIVE
    assert cache.lookup("p/m", NOW).healthy is False


def test_rate_limit_uses_retry_after_or_sixty_seconds() -> None:
    assert negative_seconds(CATEGORY_RATE_LIMITED, http_status=429) == 60
    assert negative_seconds(CATEGORY_RATE_LIMITED, http_status=429, retry_after_seconds=15) == 15
    assert negative_seconds("other", http_status=429, retry_after_seconds=0) == 60


def test_transient_backoff_doubles_and_caps_at_fifteen_minutes() -> None:
    assert negative_seconds(CATEGORY_TIMEOUT, consecutive_failures=1) == TRANSIENT_BASE_SECONDS
    assert negative_seconds(CATEGORY_UPSTREAM, http_status=503, consecutive_failures=2) == 120
    assert negative_seconds(CATEGORY_TIMEOUT, consecutive_failures=3) == 240
    assert (
        negative_seconds(CATEGORY_UPSTREAM, http_status=500, consecutive_failures=20)
        == TRANSIENT_CAP_SECONDS
    )
    assert TRANSIENT_CAP_SECONDS == 900


@pytest.mark.parametrize(
    ("category", "status"),
    [
        (CATEGORY_AUTH, 401),
        (CATEGORY_PAYMENT, 402),
        (CATEGORY_PERMISSION, 403),
        (CATEGORY_NOT_FOUND, 404),
        (CATEGORY_GONE, 410),
        (CATEGORY_CATALOG_STALE, None),
    ],
)
def test_long_negatives_span_six_to_twenty_four_hours(category: str, status: int | None) -> None:
    assert (
        negative_seconds(category, http_status=status, consecutive_failures=1) == LONG_BASE_SECONDS
    )
    assert LONG_BASE_SECONDS == 6 * 3600
    assert (
        negative_seconds(category, http_status=status, consecutive_failures=3) == LONG_CAP_SECONDS
    )


def test_half_open_success_halves_backoff() -> None:
    assert next_backoff_seconds(240) == 120
    assert next_backoff_seconds(80) == 60  # floor at the transient base
    assert next_backoff_seconds(0) == 60


def test_negative_is_unprobed_once_until_passes() -> None:
    assert (
        classify_state(healthy=False, checked_at=NOW, until=_at(60), now=_at(59)) == STATE_NEGATIVE
    )
    assert (
        classify_state(healthy=False, checked_at=NOW, until=_at(60), now=_at(60)) == STATE_UNPROBED
    )


def test_record_resets_failures_on_success_and_doubles_on_failure(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    cache.record("a/m", ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False), NOW)
    first = cache.entry("a/m")
    assert first is not None
    assert first.consecutive_failures == 1
    assert first.until == _at(60)
    cache.record(
        "a/m",
        ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False, http_status=503),
        _at(120),
    )
    second = cache.entry("a/m")
    assert second is not None and second.consecutive_failures == 2
    assert second.until == _at(120 + 120)
    cache.record(
        "a/m",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True, http_status=200),
        _at(300),
    )
    done = cache.entry("a/m")
    assert done is not None and done.healthy and done.consecutive_failures == 0
    assert done.tool_ok is True


def test_unprobed_is_not_healthy(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    assert cache.lookup("missing", NOW).state == STATE_UNPROBED
    assert cache.lookup("missing", NOW).healthy is False
    assert cache.healthy_routes(NOW) == ()


def test_half_open_recovery_reports_halved_backoff(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    cache.record(
        "a/m",
        ProbeResult(category=CATEGORY_UPSTREAM, chat_ok=False, tool_ok=False, http_status=502),
        NOW,
    )
    cache.record(
        "a/m",
        ProbeResult(category=CATEGORY_UPSTREAM, chat_ok=False, tool_ok=False, http_status=502),
        _at(120),
    )
    previous = cache.entry("a/m")
    assert previous is not None
    span = (previous.until - previous.checked_at).total_seconds()
    assert cache.record_half_open_success("a/m", _at(10_000)) == next_backoff_seconds(span)


# ---------------------------------------------------------------------------
# Buckets
# ---------------------------------------------------------------------------


def test_bucket_sliding_window_and_override(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=3, bucket_overrides={"nvidia": 1})
    assert cache.consume("openrouter", NOW) is True
    assert cache.consume("openrouter", _at(1)) is True
    assert cache.consume("openrouter", _at(2)) is True
    assert cache.consume("openrouter", _at(3)) is False
    assert cache.consume("openrouter", _at(61)) is True  # first token aged out
    assert cache.consume("nvidia", NOW) is True
    assert cache.consume("nvidia", _at(1)) is False


def test_rate_limit_zeroes_bucket_until_retry_after(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=5)
    assert cache.consume("bai", NOW) is True
    cache.zero_bucket("bai", _at(30))
    assert cache.bucket_remaining("bai", _at(10)) == 0
    assert cache.consume("bai", _at(10)) is False
    assert cache.consume("bai", _at(30)) is True


def test_pool_bucket_is_separate_from_provider(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=1)
    assert cache.consume("agy", NOW, pool="antigravity") is True
    assert cache.consume("agy", NOW) is True
    assert cache.consume("agy", NOW, pool="antigravity") is False


def test_cache_round_trip_uses_a_lock_file(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    cache = HealthCache(path)
    cache.record("p/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    cache.consume("p", NOW)
    cache.save()
    assert path.exists()
    assert path.with_suffix(".json.lock").exists()
    again = HealthCache(path)
    assert again.lookup("p/m", _at(10)).state == STATE_FRESH
    assert again.bucket_remaining("p", _at(10)) == 9


# ---------------------------------------------------------------------------
# Ordering and caps
# ---------------------------------------------------------------------------


def _route(route_id: str, capacity: str, pool: str | None = None) -> AdmittedRoute:
    provider = route_id.split("/", 1)[0]
    return AdmittedRoute(
        route_id=route_id,
        provider=provider,
        capacity=capacity,
        pool=pool,
        capacity_evidence=capacity,
    )


def test_order_is_half_open_then_stale_then_free_then_others(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    cache.record(
        "sub/old",
        ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False),
        NOW - timedelta(seconds=120),
    )
    cache.record(
        "free/stale",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True),
        NOW - timedelta(seconds=EVIDENCE_FRESH_SECONDS + 100),
    )
    cache.record(
        "free/fresh",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True),
        NOW - timedelta(seconds=30),
    )
    routes = [
        _route("free/fresh", "free"),
        _route("free/new-b", "free"),
        _route("free/new-a", "free"),
        _route("free/stale", "free"),
        _route("sub/old", "subscription"),
        _route("sub/new", "subscription"),
        _route("meter/new", "metered"),
    ]
    ordered = order_cycle(routes, cache, NOW, epsilon=0)
    ids = [route.route_id for route, _kind in ordered]
    assert ids[0] == "sub/old"  # half-open negative
    assert ids[1] == "free/stale"
    assert "free/fresh" not in ids  # still fresh: not probed
    free_new = [route_id for route_id in ids if route_id.startswith("free/new")]
    assert free_new == ["free/new-b", "free/new-a"]  # round-robin, input order of providers
    assert ids[-2:] == ["sub/new", "meter/new"]
    kinds = {route.route_id: kind for route, kind in ordered}
    assert kinds["free/new-a"] == "full"
    assert kinds["sub/new"] == "liveness"


def test_free_round_robin_alternates_providers_for_real(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    routes = [
        _route("a/1", "free"),
        _route("a/2", "free"),
        _route("b/1", "free", pool="p"),
        _route("c/1", "free"),
    ]
    ordered = [route.route_id for route, _kind in order_cycle(routes, cache, NOW, epsilon=0)]
    assert ordered == ["a/1", "b/1", "c/1", "a/2"]


def test_epsilon_adds_one_route_per_cold_provider(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    cache.record("warm/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    routes = [
        _route("warm/m", "free"),
        _route("warm/other", "free"),
        _route("cold/a", "subscription"),
        _route("colder/a", "metered"),
    ]
    # warm/other is never-probed FREE, so it is already ordered. cold and
    # colder are in the liveness pass. Epsilon must not duplicate them.
    ordered = order_cycle(routes, cache, NOW, epsilon=2)
    ids = [route.route_id for route, _kind in ordered]
    assert ids.count("cold/a") == 1
    assert "warm/m" not in ids


class _Script:
    """Transport that replays scripted exchanges and then refuses to continue."""

    def __init__(self, script: dict[tuple[str, str], ProbeExchange]) -> None:
        self.script = script
        self.calls: list[tuple[str, str]] = []

    def __call__(self, route_id: str, phase: str, timeout: float) -> ProbeExchange:
        self.calls.append((route_id, phase))
        found = self.script.get((route_id, phase))
        if found is None:
            raise AssertionError(f"unscripted probe {route_id} {phase}")
        return found


def _ok(tool: bool = False) -> ProbeExchange:
    return ProbeExchange(
        http_status=200, ok=True, chat_exact=not tool, tool_called=tool, latency_ms=10
    )


def _large_routes(n: int = 3100) -> list[AdmittedRoute]:
    """Generate *n* synthetic routes over 10 providers (no disk I/O)."""
    providers = [
        "openrouter",
        "kilocode",
        "agy",
        "cx",
        "gc",
        "kr",
        "cc",
        "cu",
        "opencode",
        "deepseek",
    ]
    capacities = ["free", "metered", "subscription"]
    return [
        AdmittedRoute(
            route_id=f"{providers[i % len(providers)]}/model-{i:04d}",
            provider=providers[i % len(providers)],
            capacity=capacities[i % len(capacities)],
            capacity_evidence=capacities[i % len(capacities)],
        )
        for i in range(n)
    ]


def test_cycle_never_exceeds_request_cap_on_large_inventory(tmp_path: Path) -> None:
    routes = _large_routes(3100)
    assert len(routes) > 3000

    def transport(route_id: str, phase: str, timeout: float) -> ProbeExchange:
        return _ok(tool=(phase == "tool"))

    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=100000)
    clock = {"now": NOW}

    def tick() -> datetime:
        clock["now"] = clock["now"] + timedelta(seconds=1)
        return clock["now"]

    prober = Prober(
        cache=cache,
        routes_loader=lambda: routes,
        transport=transport,
        max_requests=300,
        max_wall_seconds=10_000,
        concurrency=4,
        clock=tick,
        monotonic=lambda: 0.0,
        sleep=lambda _s: None,
    )
    stats = prober.run_once()
    assert stats.requests <= 300
    # BOD-297/S05-B (decision 14, item 1, same pattern as test_dead_pools_do_not_stop_healthy_pools):
    # with 2-request full probes, max_routes = max_requests // 2 = 150
    # binds at the SAME point as the old request cap (both landing at 100
    # routes x 2 requests after HARD_MAX_ROUTES=50 bounds max_routes), so
    # the coordinator labels the cap "route_cap" instead of "request_cap".
    assert stats.stopped_reason == "route_cap"
    # Persisted entries cannot exceed the calls that were allowed.
    assert len(cache.routes()) <= 300


def test_crash_mid_cycle_keeps_partial_results(tmp_path: Path) -> None:
    path = tmp_path / "cache.json"
    routes = [_route(f"free/{index}", "free") for index in range(6)]

    class Boom:
        def __init__(self) -> None:
            self.calls = 0
            self.raised: set[str] = set()

        def __call__(self, route_id: str, phase: str, timeout: float) -> ProbeExchange:
            self.calls += 1
            if self.calls > 3:
                self.raised.add(route_id)
                raise RuntimeError("crash")
            return _ok(tool=(phase == "tool"))

    boom = Boom()
    prober = Prober(
        cache=HealthCache(path, bucket_capacity=100),
        routes_loader=lambda: routes,
        transport=boom,
        max_requests=100,
        concurrency=1,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
    )
    # BOD-297/S05-D: a probe error is per route; the cycle continues and finishes.
    prober.run_once()
    kept = HealthCache(path)
    assert len(kept.routes()) >= 1
    for entry in kept.routes().values():
        assert entry.chat_ok is True
    marker = json.loads((tmp_path / "verified-refresh.json").read_text())
    errored = {rid for rid, o in marker["outcomes"].items() if o["refresh_reason"] == "probe_error"}
    assert boom.raised and errored == boom.raised
    assert not boom.raised & set(kept.routes())


def test_two_step_probe_replays_recorded_outcomes(tmp_path: Path) -> None:
    """Replay the recorded free-probe outcomes through a fake transport.

    The fixture rows are the outcome fields only: route, status, category.
    A 200 chat with a later tool success is a coding worker. A 402 stays
    negative. Nothing in this test opens a socket.
    """
    recorded = [
        ("agy/codestral", 200, True),
        ("cerebras/gpt-oss-120b", 402, False),
        ("nvidia/openai/gpt-oss-120b", 410, False),
    ]
    script: dict[tuple[str, str], ProbeExchange] = {}
    routes: list[AdmittedRoute] = []
    for route_id, status, ok in recorded:
        routes.append(_route(route_id, "free"))
        if ok:
            script[(route_id, "chat")] = ProbeExchange(
                http_status=200, ok=True, chat_exact=True, latency_ms=12
            )
            script[(route_id, "tool")] = ProbeExchange(
                http_status=200, ok=True, tool_called=True, latency_ms=20
            )
        else:
            category = "payment_required" if status == 402 else "http_410"
            script[(route_id, "chat")] = ProbeExchange(
                http_status=status, ok=False, error_category=category, latency_ms=5
            )
    transport = _Script(script)
    cache = HealthCache(tmp_path / "cache.json")
    prober = Prober(
        cache=cache,
        routes_loader=lambda: routes,
        transport=transport,
        max_requests=20,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
    )
    prober.run_once()
    worker = cache.lookup("agy/codestral", _at(10))
    # A full probe whose gateway never echoes the served model id records
    # chat liveness only: fresh, chat_ok, but no tool-capability proof.
    assert worker.state == STATE_FRESH and worker.entry is not None
    assert worker.entry.chat_ok and not worker.entry.tool_ok
    assert worker.entry.identity == "not_reported"
    paid = cache.lookup("cerebras/gpt-oss-120b", _at(10))
    assert paid.state == STATE_NEGATIVE
    assert paid.entry is not None and paid.entry.category == CATEGORY_PAYMENT
    gone = cache.lookup("nvidia/openai/gpt-oss-120b", _at(10))
    assert gone.state == STATE_NEGATIVE
    assert gone.entry is not None and (gone.entry.until - NOW).total_seconds() == LONG_BASE_SECONDS
    # The tool step ran only after a chat OK.
    assert ("agy/codestral", "tool") in transport.calls
    assert ("cerebras/gpt-oss-120b", "tool") not in transport.calls


def test_subscription_gets_the_full_chat_and_tool_probe(tmp_path: Path) -> None:
    """BOD-297/S05-B (parent decision 2026-10-19, item 14.2): SUBSCRIPTION's
    old liveness-only (chat-only) contract was replaced by decision 2 -- it
    now gets the SAME full chat+tool probe as FREE, through the shared
    coordinator. Chat-only liveness survives only for the consented manual
    plan (METERED/UNKNOWN, see test_metered_unknown_never_probed_even_if_flagged
    / probe_liveness in tests/test_verified_model_refresh.py and
    tests/test_verified_refresh_consumers.py), which S05-B never touches.
    """
    transport = _Script({("sub/m", "chat"): _ok(), ("sub/m", "tool"): _ok(tool=True)})
    cache = HealthCache(tmp_path / "cache.json")
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [_route("sub/m", "subscription")],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
    )
    prober.run_once()
    assert transport.calls == [("sub/m", "chat"), ("sub/m", "tool")]
    entry = cache.entry("sub/m")
    # Full probe, no served-model echo: chat liveness only, no tool proof.
    assert entry is not None and entry.healthy and not entry.tool_ok
    assert entry.identity == "not_reported"
    workers = cache.healthy_routes(_at(1), predicate=lambda item: item.tool_ok)
    assert not workers


def test_bucket_stops_a_provider_mid_cycle(tmp_path: Path) -> None:
    # BOD-297/S05-B (parent decision 2026-10-19, item 14.3): the coordinator
    # reserves a whole probe's token cost (2, for FREE) upfront, never a
    # partial spend, so bucket_capacity must hold one full probe for the
    # first route to be probed at all. bucket_capacity=2 with 2 routes on
    # one provider: route 0 is fully probed (chat+tool, requests==2); route
    # 1 is bucket-stopped with no negative written.
    routes = [_route(f"bai/{index}", "free") for index in range(2)]
    transport = _Script(
        {(route.route_id, "chat"): _ok() for route in routes}
        | {(route.route_id, "tool"): _ok(tool=True) for route in routes}
    )
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=2)
    prober = Prober(
        cache=cache,
        routes_loader=lambda: routes,
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
    )
    stats = prober.run_once()
    assert stats.requests == 2
    assert stats.skipped_bucket == 1
    assert cache.entry("bai/0") is not None and cache.entry("bai/0").healthy
    assert cache.entry("bai/1") is None


def test_status_report_lists_workers_and_cold_providers(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "cache.json")
    cache.record(
        "agy/codestral",
        ProbeResult(
            category=CATEGORY_OK,
            chat_ok=True,
            tool_ok=True,
            latency_ms=40,
            capacity_evidence="free",
        ),
        NOW,
    )
    cache.record(
        "bai/paid",
        ProbeResult(category=CATEGORY_PAYMENT, chat_ok=False, tool_ok=False, http_status=402),
        NOW,
    )
    report = status_report(cache, now=_at(5))
    assert report["counts_by_state"]["fresh"] == 1
    assert report["counts_by_state"]["negative"] == 1
    assert report["top_healthy_coding_workers"][0]["route_id"] == "agy/codestral"
    assert "bai" in report["cold_providers"]
    assert "agy" not in report["cold_providers"]
    assert report["legacy_state"] == "ignored"


def test_capacity_class_matches_the_ladder() -> None:
    """The shared classifier and the ladder agree on connection and price facts."""
    from verdict.orchestration.eligibility import EligibilityLadder

    # A minimal ladder that needs no filesystem state for _capacity_class.
    ladder = EligibilityLadder.__new__(EligibilityLadder)

    shared_shapes: list[tuple[dict[str, object] | None, dict[str, object], CapacityClass]] = [
        (None, {}, CapacityClass.UNKNOWN),
        ({"provider": "claude", "authType": "oauth"}, {}, CapacityClass.SUBSCRIPTION),
        ({"authType": "oauth", "plan_label": "pro"}, {}, CapacityClass.UNKNOWN),
        ({"authType": "oauth", "plan_label": "free"}, {}, CapacityClass.UNKNOWN),
        (
            {"authType": "apikey", "import_free_only": True, "plan_label": ""},
            {},
            CapacityClass.FREE,
        ),
        (
            {"authType": "apikey", "plan_label": ""},
            {"pricing": {"prompt": 1.0}},
            CapacityClass.METERED,
        ),
        ({"authType": "apikey", "plan_label": ""}, {"pricing": {"prompt": 0}}, CapacityClass.FREE),
        ({"authType": "apikey", "plan_label": ""}, {}, CapacityClass.UNKNOWN),
        # Bool pricing values must NOT be treated as prices (True == 1 in Python).
        ({"authType": "apikey", "plan_label": ""}, {"pricing": {"p": True}}, CapacityClass.UNKNOWN),
    ]
    for conn, row, expected_class in shared_shapes:
        via_standalone = capacity_of(conn, row, route_id="", openrouter_free_set=None)
        # _capacity_class returns (CapacityClass, plan_label, rule); extract class.
        via_ladder_triple = ladder._capacity_class(conn, row)
        assert via_standalone[0] == via_ladder_triple[0], (
            f"standalone/ladder mismatch for conn={conn!r} row={row!r}: "
            f"{via_standalone[0]} vs {via_ladder_triple[0]}"
        )
        assert via_standalone[0] == expected_class, (
            f"expected {expected_class} for conn={conn!r} row={row!r}, got {via_standalone[0]}"
        )

    # The :free suffix cannot override a declared subscription fact.
    suffix_conn = {"provider": "claude", "authType": "oauth", "plan_label": "pro"}
    suffix_row: dict[str, object] = {}
    ladder_class, _, rule = ladder._capacity_class(
        suffix_conn, suffix_row, route_id="cc/model:free"
    )
    assert ladder_class == CapacityClass.SUBSCRIPTION, (
        f"ladder must NOT use :free suffix (name-based rule removed), got {rule}"
    )
    standalone_class, _ = capacity_of(
        suffix_conn, suffix_row, route_id="cc/model:free", openrouter_free_set=None
    )
    assert standalone_class == CapacityClass.SUBSCRIPTION


def test_legacy_cycle_file_is_not_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = tmp_path / "state.json"
    legacy.write_text('{"schema_version": "1", "keep": true}\n', encoding="utf-8")
    cache_path = tmp_path / "health.json"
    monkeypatch.setenv("VERDICT_PROVE_AT_REST_STATE", str(legacy))
    transport = _Script({("free/m", "chat"): _ok(), ("free/m", "tool"): _ok(tool=True)})
    prober = Prober(
        cache=HealthCache(cache_path),
        routes_loader=lambda: [_route("free/m", "free")],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
    )
    prober.run_once()
    assert json.loads(legacy.read_text(encoding="utf-8"))["keep"] is True
    assert cache_path.exists()


# ---------------------------------------------------------------------------
# Regression tests for reviewer defects (fix2)
# ---------------------------------------------------------------------------


def test_tool_skipped_no_bucket_does_not_record_negative(tmp_path: Path) -> None:
    """Defect 1 lives on as a bucket-denial guarantee: a bucket shortage
    never records a negative. BOD-297/S05-B (decision 14, item 14.3): the
    coordinator reserves a whole probe's token cost (2) upfront, so
    bucket_capacity=1 (less than one full probe) now makes ZERO calls, not
    a partial chat-only spend -- the route stays unprobed, never negative.
    """
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=1)
    route = _route("cx/model", "free")
    transport = _Script({})
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
    )
    stats = prober.run_once()
    assert stats.requests == 0
    assert stats.skipped_bucket == 1
    # The route must NOT be marked unhealthy or cooled down.
    entry = cache.entry("cx/model")
    assert entry is None or entry.category != CATEGORY_OK or not entry.healthy, (
        "route should be unprobed or negative-free, not healthy"
    )
    # Confirm it wasn't recorded as negative.
    if entry is not None:
        from verdict.orchestration.health_cache import STATE_NEGATIVE

        assert entry.state_at(NOW) != STATE_NEGATIVE, (
            "skipped-tool route must not be marked negative"
        )


def test_cursor_resumes_at_first_unprobed_route_after_cap(tmp_path: Path) -> None:
    """Defect 2: a request-cap hit mid-batch leaves the cursor at the first unprobed route.

    With concurrency=1 and cap=2 on 3 full-probe routes, the prober should:
    - Probe route 0 completely (chat + tool use the 2 allowed requests).
    - Stop: route 0 is in probed_ids, route 1 is not.
    - Second cycle: resume at route 1 (not route 2 or back to 0).
    """
    routes = [_route(f"cx/r{i}", "free") for i in range(3)]
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    transport = _Script(
        {(r.route_id, "chat"): _ok() for r in routes}
        | {(r.route_id, "tool"): _ok(tool=True) for r in routes}
    )
    prober = Prober(
        cache=cache,
        routes_loader=lambda: routes,
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        max_requests=2,
        epsilon=0,
        concurrency=1,
    )
    stats1 = prober.run_once()
    # BOD-297/S05-B (decision 14, item 1/4): with 2-request full probes,
    # max_routes = max_requests // 2 = 1 binds at the same point as the old
    # request cap -- the coordinator labels it "route_cap".
    assert stats1.stopped_reason == "route_cap"
    # Cursor must record the probed route ids so the next cycle resumes correctly.
    # (Defect 2 fix changed from next_index to probed_ids.)
    cursor = cache.cursor
    assert cursor.get("cycle_open") is True
    probed_ids = cursor.get("probed_ids") or []
    assert "cx/r0" in probed_ids, f"expected cx/r0 in probed_ids after cap, got {probed_ids!r}"
    assert "cx/r1" not in probed_ids, (
        f"cx/r1 must not be in probed_ids (was never probed), got {probed_ids!r}"
    )

    # Second cycle, after the fresh window: resume at r1 without repeating r0.
    transport.calls.clear()
    later = NOW + timedelta(seconds=EVIDENCE_FRESH_SECONDS + 1)
    prober2 = Prober(
        cache=cache,
        routes_loader=lambda: routes,
        transport=transport,
        clock=lambda: later,
        monotonic=lambda: 0.0,
        max_requests=2,
        epsilon=0,
        concurrency=1,
    )
    stats2 = prober2.run_once()
    assert stats2.stopped_reason == "route_cap"
    assert transport.calls == [("cx/r1", "chat"), ("cx/r1", "tool")], transport.calls
    assert set(cache.cursor.get("probed_ids") or []) == {"cx/r0", "cx/r1"}


def test_model_mismatch_is_not_recorded_healthy(tmp_path: Path) -> None:
    """Defect 3: a response reporting a different model must be recorded as model_mismatch."""
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    route = _route("cx/expected-model", "free")
    # Chat response echoes the wrong model.
    mismatched_chat = ProbeExchange(
        http_status=200,
        ok=True,
        chat_exact=True,
        tool_called=False,
        latency_ms=10,
        reported_model="cx/different-model",
    )
    transport = _Script({("cx/expected-model", "chat"): mismatched_chat})
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
        concurrency=1,
    )
    prober.run_once()
    entry = cache.entry("cx/expected-model")
    assert entry is not None
    assert entry.category == CATEGORY_MODEL_MISMATCH, (
        f"expected model_mismatch category, got {entry.category!r}"
    )
    assert not entry.healthy


def test_model_identity_match_is_healthy(tmp_path: Path) -> None:
    """Defect 3 (correct case): matching reported model → healthy."""
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    route = _route("cx/good-model", "free")
    # Chat reports the same model (without provider prefix — tolerated).
    matching_chat = ProbeExchange(
        http_status=200,
        ok=True,
        chat_exact=True,
        tool_called=False,
        latency_ms=10,
        reported_model="good-model",
    )
    matching_tool = ProbeExchange(
        http_status=200,
        ok=True,
        chat_exact=False,
        tool_called=True,
        latency_ms=10,
        reported_model="good-model",
    )
    transport = _Script(
        {("cx/good-model", "chat"): matching_chat, ("cx/good-model", "tool"): matching_tool}
    )
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
        concurrency=1,
    )
    prober.run_once()
    entry = cache.entry("cx/good-model")
    assert entry is not None
    assert entry.healthy, f"matching-model probe should be healthy; category={entry.category!r}"


def test_wall_cap_before_tool_call_does_not_record_negative(tmp_path: Path) -> None:
    """Defect 5: wall deadline hit between chat and tool → route stays unchanged."""
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    route = _route("cx/walltgt", "free")
    clock_val = [0.0]

    def monotonic() -> float:
        return clock_val[0]

    script = _Script({("cx/walltgt", "chat"): _ok()})

    def transport(route_id: str, phase: str, timeout: float) -> ProbeExchange:
        exchange = script(route_id, phase, timeout)
        if phase == "chat":
            clock_val[0] = 601.0  # deadline advances on dispatch, not on lock checks
        return exchange

    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=monotonic,
        max_wall_seconds=600.0,
        epsilon=0,
        concurrency=1,
    )
    stats = prober.run_once()
    assert stats.stopped_reason == "wall_cap"
    # Route must not be recorded as negative.
    entry = cache.entry("cx/walltgt")
    if entry is not None:
        from verdict.orchestration.health_cache import STATE_NEGATIVE

        assert entry.state_at(NOW) != STATE_NEGATIVE, (
            "wall-capped route between chat and tool must not be negative"
        )


def test_action_prove_once_forwards_max_wall_seconds() -> None:
    """Defect 4: max_wall_seconds from kwargs must reach build_live_daemon."""
    calls: list[dict[str, object]] = []

    from verdict.prove_at_rest import CycleStats

    def fake_build(**kw: object) -> object:
        calls.append(kw)

        class FakeDaemon:
            consented = True

            def run_once(self) -> CycleStats:
                return CycleStats()

        return FakeDaemon()

    # build_live_daemon is imported locally inside the action function under the
    # name 'verdict.prove_at_rest.build_live_daemon', so patch at the source.
    from unittest.mock import patch

    with patch("verdict.prove_at_rest.build_live_daemon", side_effect=fake_build):
        from verdict.actions.extra import _action_prove_at_rest_once

        _action_prove_at_rest_once(
            allow_live_probe=True, base_url="http://localhost:9999", max_wall_seconds=120.0
        )

    assert calls, "build_live_daemon was never called"
    assert calls[0].get("max_wall_seconds") == 120.0, f"max_wall_seconds not forwarded: {calls[0]}"


# ---------------------------------------------------------------------------
# Review round 3 — six regression tests
# ---------------------------------------------------------------------------


def test_request_cap_after_chat_does_not_record_negative(tmp_path: Path) -> None:
    """Issue 1 (request-cap path): chat succeeds, request cap reached → no negative.

    The max_requests cap fires BETWEEN the chat and the tool call.
    The route must be left unchanged (not recorded as a negative).
    """
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    route = _route("cx/rc-target", "free")
    # Only script the chat call; the tool must never be called.
    transport = _Script({("cx/rc-target", "chat"): _ok()})
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        # cap at exactly 1: chat call consumes it; tool would need cap > 1
        max_requests=1,
        epsilon=0,
        concurrency=1,
    )
    # Seed an existing healthy entry so "left unchanged" is observable.
    seeded = cache.record(
        "cx/rc-target",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True, latency_ms=7.0),
        NOW - timedelta(seconds=EVIDENCE_FRESH_SECONDS + 1),
    )
    cache.save()  # establish the persisted revision before testing no-write
    persisted = cache.entry(seeded.route_id)
    assert persisted is not None
    before = persisted.to_dict()
    stats = prober.run_once()
    assert stats.stopped_reason == "request_cap", (
        f"unexpected stopped_reason: {stats.stopped_reason!r}"
    )
    entry = cache.entry("cx/rc-target")
    assert entry is not None
    assert entry.to_dict() == before, "the seeded entry must be left exactly as it was"
    # Tool must never have been called.
    assert ("cx/rc-target", "tool") not in transport.calls, (
        "tool call must not be made when request cap reached after chat"
    )
    # The route was not completed, so the open cycle must still list it as pending.
    assert cache.cursor.get("cycle_open") is True
    assert "cx/rc-target" not in (cache.cursor.get("probed_ids") or []), (
        "an incompletely probed route must not be marked as probed in the cursor"
    )


def test_cursor_resume_survives_route_reorder_and_removal(tmp_path: Path) -> None:
    """Issue 2 (cursor by route_id): routes disappear/reorder -> no unprobed route skipped.

    Cycle 1: 4 free routes, cap=4 -> exactly r0 and r1 get full probes (2 requests
    each); the cycle stays open with probed_ids == {r0, r1}.
    Between cycles the clock passes the fresh window (so r0/r1 are due again),
    the list reorders, and r0 disappears.
    Cycle 2 must resume the open cycle: probe r3 and r2, and not re-probe r1.
    """
    r0, r1, r2, r3 = [_route(f"cx/rv{i}", "free") for i in range(4)]
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=100)
    transcript: list[tuple[str, str]] = []
    now = {"t": NOW}

    def transport(route_id: str, phase: str, timeout: float) -> ProbeExchange:
        transcript.append((route_id, phase))
        return _ok(tool=(phase == "tool"))

    prober1 = Prober(
        cache=cache,
        routes_loader=lambda: [r0, r1, r2, r3],
        transport=transport,
        clock=lambda: now["t"],
        monotonic=lambda: 0.0,
        max_requests=4,
        epsilon=0,
        concurrency=1,
    )
    stats1 = prober1.run_once()
    # BOD-297/S05-B (decision 14, item 1/4): with 2-request full probes,
    # max_routes = max_requests // 2 = 2 binds at the same point as the old
    # request cap -- the coordinator labels it "route_cap".
    assert stats1.stopped_reason == "route_cap"
    cycle1 = {rid for rid, _ in transcript}
    assert cycle1 == {r0.route_id, r1.route_id}, f"cycle 1 probed {sorted(cycle1)}"
    assert cache.cursor.get("cycle_open") is True
    assert set(cache.cursor.get("probed_ids") or []) == {r0.route_id, r1.route_id}

    transcript.clear()
    now["t"] = NOW + timedelta(seconds=EVIDENCE_FRESH_SECONDS + 1)
    prober2 = Prober(
        cache=cache,
        routes_loader=lambda: [r1, r3, r2],
        transport=transport,
        clock=lambda: now["t"],
        monotonic=lambda: 0.0,
        max_requests=1000,
        epsilon=0,
        concurrency=1,
    )
    prober2.run_once()
    cycle2 = [rid for rid, phase in transcript if phase == "chat"]
    assert r1.route_id not in cycle2, f"r1 was re-probed inside the open cycle: {cycle2}"
    assert r3.route_id in cycle2 and r2.route_id in cycle2, f"cycle 2 skipped work: {cycle2}"
    assert cycle2.index(r3.route_id) < cycle2.index(r2.route_id), "new order must be followed"
    for ri in (r2, r3):
        entry = cache.entry(ri.route_id)
        assert entry is not None and entry.healthy


def test_half_open_and_stale_paid_routes_get_liveness_kind(tmp_path: Path) -> None:
    """Issue 3: half-open and stale subscription/metered routes must use kind='liveness'.

    Only FREE routes get kind='full'.  Other capacity classes are documented
    as chat-only; forcing a tool call on them was a defect.
    """
    cache = HealthCache(tmp_path / "cache.json")
    long_ago = NOW - timedelta(seconds=3600 * 8)  # deep in the negative window
    # Record a negative for a subscription route (will become half-open/stale once it
    # elapses, but for ordering we just need it in the half-open bucket).
    cache.record(
        "sub/model", ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False), long_ago
    )
    # Record a stale healthy entry for a metered route.
    cache.record(
        "meter/model",
        ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True),
        NOW - timedelta(seconds=EVIDENCE_FRESH_SECONDS + 100),
    )
    routes = [
        _route("sub/model", "subscription"),
        _route("meter/model", "metered"),
        _route("free/model", "free"),
    ]
    ordered = order_cycle(routes, cache, NOW, epsilon=0)
    kinds = {route.route_id: kind for route, kind in ordered}

    # Half-open subscription → liveness.
    assert "sub/model" in kinds, "sub/model should be in ordered (half-open)"
    assert kinds["sub/model"] == "liveness", (
        f"subscription half-open must use kind='liveness', got {kinds['sub/model']!r}"
    )
    # Stale metered → liveness.
    assert "meter/model" in kinds, "meter/model should be in ordered (stale)"
    assert kinds["meter/model"] == "liveness", (
        f"metered stale must use kind='liveness', got {kinds['meter/model']!r}"
    )
    # Free → full (unchanged).
    if "free/model" in kinds:
        assert kinds["free/model"] == "full", "free route must keep kind='full'"


def test_model_identity_same_prefix_matches_different_prefix_does_not(tmp_path: Path) -> None:
    """Issue 4: provider prefix in reported model must be compared, not stripped.

    Cases:
    - Same provider prefix + same suffix → match (True).
    - No prefix in reported + same suffix → match (True).
    - Different provider prefix + same suffix → MISMATCH (False).
    """
    from verdict.prove_at_rest import Prober

    match_fn = Prober._model_identity_matches

    # Same provider: cc/model vs cc/model → match.
    assert match_fn("cc/claude-opus-4", "cc/claude-opus-4") is True, (
        "identical route_id+reported must match"
    )
    # No prefix in reported, same suffix → match (gateway stripped prefix).
    assert match_fn("cc/claude-opus-4", "claude-opus-4") is True, (
        "reported without prefix and matching suffix must match"
    )
    # Different provider prefix + same suffix → MISMATCH.
    assert match_fn("cc/claude-opus-4", "otherprov/claude-opus-4") is False, (
        "different provider prefix must be a mismatch even if suffix matches"
    )
    # Empty reported → match (not a mismatch).
    assert match_fn("cc/model", "") is True, "empty reported must not be a mismatch"
    # Nested model ids: an echo without only the gateway provider segment is
    # accepted (OmniRoute was observed echoing nvidia/moonshotai/kimi-k3 as
    # moonshotai/kimi-k3).
    assert match_fn("nvidia/moonshotai/kimi-k3", "moonshotai/kimi-k3") is True, (
        "a nested model id echoed without the gateway prefix must match"
    )
    assert match_fn("nvidia/moonshotai/kimi-k3", "nvidia/moonshotai/kimi-k3") is True
    assert match_fn("nvidia/moonshotai/kimi-k3", "other/moonshotai/kimi-k3") is False
    assert match_fn("nvidia/moonshotai/kimi-k3", "kimi-k3") is False, (
        "stripping more than the gateway segment is not the same identity"
    )


def test_empty_reported_model_stored_as_not_reported_identity(tmp_path: Path) -> None:
    """Issue 5: a probe where the gateway echoes no model must record identity='not_reported'.

    The route stays healthy (liveness is fine), but the identity field in the
    cache entry and the status report must say 'not_reported'.
    """
    cache_path = tmp_path / "cache.json"
    cache = HealthCache(cache_path, bucket_capacity=100)
    route = _route("cx/silent-model", "free")
    # Both chat and tool succeed but neither echoes a model id.
    chat_no_id = ProbeExchange(
        http_status=200,
        ok=True,
        chat_exact=True,
        tool_called=False,
        latency_ms=10,
        reported_model="",
    )
    tool_no_id = ProbeExchange(
        http_status=200,
        ok=True,
        chat_exact=False,
        tool_called=True,
        latency_ms=10,
        reported_model="",
    )
    transport = _Script(
        {("cx/silent-model", "chat"): chat_no_id, ("cx/silent-model", "tool"): tool_no_id}
    )
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [route],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
        concurrency=1,
    )
    prober.run_once()
    entry = cache.entry("cx/silent-model")
    assert entry is not None, "route should have been probed"
    # Route is healthy for liveness (still coding-worker-eligible if tool_ok).
    # Identity must be recorded as not_reported.
    assert entry.identity == "not_reported", (
        f"expected identity='not_reported', got {entry.identity!r}"
    )
    # No served identity => no tool-capability strength: liveness only.
    assert entry.chat_ok and not entry.tool_ok
    # Status report must not surface it as a coding worker (tool proof missing).
    report = status_report(cache, now=NOW)
    workers = report.get("top_healthy_coding_workers", [])
    assert not any(w["route_id"] == "cx/silent-model" for w in workers), workers


def test_identity_verified_only_after_a_successful_match(tmp_path: Path) -> None:
    """A matching echo is 'verified'; a non-matching echo is a mismatch, never verified."""
    cache = HealthCache(tmp_path / "cache.json", bucket_capacity=100)
    good = _route("nvidia/moonshotai/kimi-k3", "free")
    bad = _route("cx/expected", "free")

    def ex(tool: bool, reported: str) -> ProbeExchange:
        return ProbeExchange(
            http_status=200,
            ok=True,
            chat_exact=not tool,
            tool_called=tool,
            latency_ms=10,
            reported_model=reported,
        )

    transport = _Script(
        {
            (good.route_id, "chat"): ex(False, "moonshotai/kimi-k3"),
            (good.route_id, "tool"): ex(True, "moonshotai/kimi-k3"),
            (bad.route_id, "chat"): ex(False, "other/expected"),
        }
    )
    prober = Prober(
        cache=cache,
        routes_loader=lambda: [good, bad],
        transport=transport,
        clock=lambda: NOW,
        monotonic=lambda: 0.0,
        epsilon=0,
        concurrency=1,
    )
    prober.run_once()
    good_entry = cache.entry(good.route_id)
    bad_entry = cache.entry(bad.route_id)
    assert good_entry is not None and good_entry.identity == "verified"
    assert good_entry.healthy
    assert bad_entry is not None
    assert bad_entry.category == CATEGORY_MODEL_MISMATCH
    assert bad_entry.identity != "verified", f"mismatch recorded as verified: {bad_entry!r}"
    assert not bad_entry.healthy
    report = status_report(cache, now=NOW)
    shown = {w["route_id"]: w for w in report.get("top_healthy_coding_workers", [])}
    assert shown[good.route_id]["identity"] == "verified"
    assert bad.route_id not in shown, "a mismatched route must not be listed as a healthy worker"


def test_cli_once_forwards_max_wall_seconds(tmp_path: Path) -> None:
    """Issue 6: cmd_prove_at_rest('once', max_wall_seconds=N) must include it in params.

    Calls the CLI function directly (bypassing Click argument parsing) and
    patches run_action at the source imported by cli.py to capture params.
    """
    collected: list[dict[str, object]] = []

    from unittest.mock import MagicMock, patch

    fake_result = MagicMock()
    fake_result.ok = True
    fake_result.data = {"state_path": str(tmp_path / "cache.json"), "stopped_reason": "complete"}
    fake_result.exit_code = 0

    def fake_run_action(name: str, params: dict[str, object]) -> object:
        collected.append({"name": name, "params": dict(params)})
        return fake_result

    # The CLI imports run_action locally inside cmd_prove_at_rest, so we patch
    # it at the source module (verdict.actions.registry).
    with patch("verdict.actions.registry.run_action", side_effect=fake_run_action):
        from verdict.cli import cmd_prove_at_rest

        cmd_prove_at_rest("once", allow_live_probe=True, max_wall_seconds=123.0, max_requests=5)

    assert collected, "run_action was never called"
    params = collected[0]["params"]
    assert isinstance(params, dict)
    assert params.get("max_wall_seconds") == 123.0, (
        f"max_wall_seconds not forwarded to run_action params: {params!r}"
    )


# ---------------------------------------------------------------------------
# BOD-292 additive schema-1 fields: cooldowns, last_success_at, merge_and_save
# ---------------------------------------------------------------------------


def test_last_success_at_preserved_across_a_later_failure(tmp_path: Path) -> None:
    cache = HealthCache(tmp_path / "health-cache.json")
    cache.record("free/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    first = cache.entry("free/m")
    assert first is not None and first.last_success_at == NOW
    # A later failure overwrites checked_at but keeps the earlier success time.
    later = _at(60)
    cache.record(
        "free/m",
        ProbeResult(category=CATEGORY_UPSTREAM, chat_ok=False, tool_ok=False, http_status=500),
        later,
    )
    failed = cache.entry("free/m")
    assert failed is not None
    assert failed.healthy is False
    assert failed.checked_at == later
    assert failed.last_success_at == NOW  # earlier success history retained


def test_schema1_additive_fields_round_trip_and_old_readers_ignore(tmp_path: Path) -> None:
    from verdict.orchestration.health_cache import ScopedCooldown

    path = tmp_path / "health-cache.json"
    cache = HealthCache(path)
    cache.record("free/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    cache.record_cooldown(
        ScopedCooldown(
            key="provider:cc",
            category=CATEGORY_AUTH,
            checked_at=NOW,
            until=_at(3600),
            provider_id="cc",
        )
    )
    cache.save()
    raw = json.loads(path.read_text(encoding="utf-8"))
    # New top-level key present; route carries last_success_at.
    assert "cooldowns" in raw
    assert raw["routes"]["free/m"]["last_success_at"].endswith("Z")
    # A reader that ignores unknown keys still loads routes/buckets fine.
    reloaded = HealthCache(path)
    assert reloaded.lookup("free/m", _at(10)).state == STATE_FRESH
    assert reloaded.cooldown_for("provider:cc", _at(10)) is not None
    assert reloaded.cooldown_for("provider:cc", _at(4000)) is None  # expired


def test_cooldowns_absent_by_default_keeps_snapshot_lean(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    cache = HealthCache(path)
    cache.record("free/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    cache.save()
    raw = json.loads(path.read_text(encoding="utf-8"))
    # No cooldowns were recorded, so the key is omitted (old goldens stable).
    assert "cooldowns" not in raw


def test_record_cooldown_keeps_the_later_deadline(tmp_path: Path) -> None:
    from verdict.orchestration.health_cache import ScopedCooldown

    cache = HealthCache(tmp_path / "health-cache.json")
    cache.record_cooldown(
        ScopedCooldown(
            key="provider:cc", category=CATEGORY_RATE_LIMITED, checked_at=NOW, until=_at(60)
        )
    )
    cache.record_cooldown(
        ScopedCooldown(key="provider:cc", category=CATEGORY_AUTH, checked_at=NOW, until=_at(3600))
    )
    cd = cache.cooldown_for("provider:cc", _at(10))
    assert cd is not None and cd.until == _at(3600)
    # An earlier deadline does not shorten the active one.
    cache.record_cooldown(
        ScopedCooldown(
            key="provider:cc", category=CATEGORY_RATE_LIMITED, checked_at=NOW, until=_at(120)
        )
    )
    current = cache.cooldown_for("provider:cc", _at(10))
    assert current is not None and current.until == _at(3600)


def test_merge_and_save_serializes_a_read_modify_write(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    # Writer A records one route and saves.
    HealthCache(path).record(
        "free/a", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW
    )
    writer_a = HealthCache(path)
    writer_a.record("free/a", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)
    writer_a.save()
    # Writer B merges a different route; merge_and_save reloads A's state first.
    writer_b = HealthCache(path)

    def mutate(cache: HealthCache) -> None:
        cache.record("free/b", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), NOW)

    writer_b.merge_and_save(mutate)
    final = HealthCache(path)
    assert final.entry("free/a") is not None  # A's write was not clobbered
    assert final.entry("free/b") is not None  # B's merge landed


def test_default_cache_path_follows_verdict_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ladder must read the same file the refresh job writes in an isolated home."""
    from verdict.orchestration.health_cache import default_cache_path

    monkeypatch.delenv("VERDICT_HEALTH_CACHE", raising=False)
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    assert default_cache_path() == (tmp_path / "home" / "health-cache.json").resolve()
    monkeypatch.setenv("VERDICT_HEALTH_CACHE", str(tmp_path / "explicit.json"))
    assert default_cache_path() == (tmp_path / "explicit.json").resolve()
    monkeypatch.delenv("VERDICT_HEALTH_CACHE")
    monkeypatch.delenv("VERDICT_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    assert default_cache_path() == (tmp_path / "user" / ".verdict" / "health-cache.json").resolve()


def test_revocation_linearizes_at_dispatch_permit_and_survives_restart(tmp_path: Path) -> None:
    """BOD-433/S03 phase 1: permits linearize at the dispatch commit.

    The cache-level contract behind A04/A10: authorization either happens at
    ``commit_dispatch`` or not at all, so a denied commit is the point where
    phase-2 callers produce zero transport/spawn calls; a committed permit is
    durably MAYBE_SENT so a post-commit revocation can only cancel, never retry.
    """
    from verdict.orchestration.health_cache import (
        PERMIT_STATE_MAYBE_SENT,
        DispatchPermit,
        DispatchScope,
    )

    path = tmp_path / "dispatch.json"
    cache = HealthCache(path)
    scope = DispatchScope(
        gateway_origin="https://gateway.example",
        config_generation="config-1",
        profile_digest="profile-1",
        binding_id="binding-1",
    )
    route = "omni/route-a"

    # Deny before commit: a revocation ordered first prevents the send.
    epoch = cache.record_revocation(
        scope, route_id=route, event_id="neg-1", source_revision="snap-1", observed_at=NOW
    )
    assert epoch == 1
    assert cache.revocation_epoch(scope) == 1
    assert (
        cache.commit_dispatch(
            scope,
            route_id=route,
            attempt_id="attempt-1",
            authorization_digest="auth-digest",
            expected_epoch=0,
            qualified_at=NOW,
            proof_deadline=_at(60),
            now=NOW,
        )
        is None
    )

    # A genuine proof bound to the current epoch authorizes exactly one commit.
    permit = cache.commit_dispatch(
        scope,
        route_id=route,
        attempt_id="attempt-1",
        authorization_digest="auth-digest",
        expected_epoch=1,
        qualified_at=NOW,
        proof_deadline=_at(60),
        now=NOW,
    )
    assert isinstance(permit, DispatchPermit)
    assert permit.attempt_id == "attempt-1"
    assert permit.route_id == route
    assert permit.scope == scope
    assert permit.epoch == 1
    assert permit.not_after == _at(60)
    assert cache.permit_for_attempt("attempt-1") == permit
    assert cache.dispatch_attempt_state("attempt-1") == PERMIT_STATE_MAYBE_SENT
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["dispatch"]["attempts"]["attempt-1"]["state"] == PERMIT_STATE_MAYBE_SENT

    # Deny after commit: a later revocation keeps the permit MAYBE_SENT and the
    # same attempt can never retry into a second permit.
    later = _at(1)
    assert (
        cache.record_revocation(
            scope, route_id=route, event_id="neg-2", source_revision="snap-2", observed_at=later
        )
        == 2
    )
    assert (
        cache.commit_dispatch(
            scope,
            route_id=route,
            attempt_id="attempt-1",
            authorization_digest="auth-digest",
            expected_epoch=2,
            qualified_at=NOW,
            proof_deadline=_at(61),
            now=later,
        )
        is None
    )
    assert cache.permit_for_attempt("attempt-1") == permit

    # Restart: the revocation epoch and the MAYBE_SENT permit survive reload.
    reopened = HealthCache(path)
    assert reopened.revocation_epoch(scope) == 2
    assert reopened.permit_for_attempt("attempt-1") == permit
    assert reopened.dispatch_attempt_state("attempt-1") == PERMIT_STATE_MAYBE_SENT

    # Replayed older/conflicting positives (bound to a superseded epoch) cannot
    # lift the negative, even with fresh attempt ids after a restart.
    assert (
        reopened.commit_dispatch(
            scope,
            route_id=route,
            attempt_id="attempt-2",
            authorization_digest="auth-digest",
            expected_epoch=0,
            qualified_at=NOW,
            proof_deadline=_at(61),
            now=later,
        )
        is None
    )
    assert (
        reopened.commit_dispatch(
            scope,
            route_id=route,
            attempt_id="attempt-3",
            authorization_digest="auth-digest",
            expected_epoch=1,
            qualified_at=NOW,
            proof_deadline=_at(61),
            now=later,
        )
        is None
    )

    # Only a new genuine epoch-bound proof qualifies a new decision.
    fresh = reopened.commit_dispatch(
        scope,
        route_id=route,
        attempt_id="attempt-4",
        authorization_digest="auth-digest",
        expected_epoch=2,
        qualified_at=NOW,
        proof_deadline=_at(61),
        now=later,
    )
    assert fresh is not None and fresh.epoch == 2
    # ... and its attempt id is consumed immediately (duplicate replay denies).
    assert (
        reopened.commit_dispatch(
            scope,
            route_id=route,
            attempt_id="attempt-4",
            authorization_digest="auth-digest",
            expected_epoch=2,
            qualified_at=NOW,
            proof_deadline=_at(61),
            now=later,
        )
        is None
    )

    # Same route under another binding stays separate: the sibling scope keeps
    # its own epoch and authorizes its own attempt.
    sibling = DispatchScope(
        gateway_origin="https://gateway.example",
        config_generation="config-1",
        profile_digest="profile-1",
        binding_id="binding-2",
    )
    separate = reopened.commit_dispatch(
        sibling,
        route_id=route,
        attempt_id="attempt-5",
        authorization_digest="auth-digest",
        expected_epoch=0,
        qualified_at=NOW,
        proof_deadline=_at(61),
        now=later,
    )
    assert separate is not None and separate.epoch == 0

    # Future proof times never authorize: a deadline beyond the maximum proof
    # validity implies a future observation timestamp and is fabricated.
    assert (
        reopened.commit_dispatch(
            sibling,
            route_id=route,
            attempt_id="attempt-6",
            authorization_digest="auth-digest",
            expected_epoch=0,
            qualified_at=NOW,
            proof_deadline=later + timedelta(seconds=EVIDENCE_FRESH_SECONDS + 1),
            now=later,
        )
        is None
    )


def test_merge_availability_failure_preserves_capability_and_other_route(tmp_path: Path) -> None:
    from verdict.orchestration.health_cache import agentic_capability

    path = tmp_path / "health.json"
    cache = HealthCache(path)
    peer = HealthCache(path)
    passed = ProbeResult(CATEGORY_OK, True, True, probe_class="agentic", agentic_ok=True)
    cache.record("free/model", passed, NOW)
    cache.record("free/sibling", passed, NOW)
    cache.save()
    sibling = HealthCache(path).entry("free/sibling")
    # The peer predates both positives; merge must reload the authoritative proof.
    peer.merge_and_save(
        lambda current: current.record(
            "free/model", ProbeResult(CATEGORY_TIMEOUT, False, False), _at(10)
        )
    )
    reopened = HealthCache(path)
    entry = reopened.entry("free/model")
    assert entry is not None
    assert agentic_capability(entry, _at(10), CapacityClass.FREE)["qualified"]
    assert entry.agentic_checked_at == NOW
    assert not reopened.lookup("free/model", _at(10)).healthy
    assert entry.last_failure_at == _at(10)
    assert entry.until == _at(10 + TRANSIENT_BASE_SECONDS)
    assert entry.consecutive_failures == 1
    assert reopened.entry("free/sibling") == sibling


# ---------------------------------------------------------------------------
# #1466: agentic recovery state on the health entry (D1, D2, D3, D8)
# ---------------------------------------------------------------------------

_RECOVERY_KEYS = (
    "agentic_recovering",
    "agentic_pass_streak",
    "agentic_failure_at",
    "agentic_failure_source",
)
_IGNORED_CATEGORIES = (
    CATEGORY_RATE_LIMITED,
    CATEGORY_AUTH,
    CATEGORY_PAYMENT,
    CATEGORY_PERMISSION,
    CATEGORY_NOT_FOUND,
    CATEGORY_GONE,
    CATEGORY_CATALOG_STALE,
    CATEGORY_MODEL_MISMATCH,
)
_T0 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
_LATE = _T0 + timedelta(days=3)  # past the seeded entry's proof lifetime


def _t(minutes: float) -> datetime:
    return _T0 + timedelta(minutes=minutes)


def _agentic_pass() -> ProbeResult:
    return ProbeResult(
        category=CATEGORY_OK, chat_ok=True, tool_ok=True, probe_class="agentic", agentic_ok=True
    )


def _agentic_failure(category: str = "agentic_fail", *, chat_ok: bool = True) -> ProbeResult:
    return ProbeResult(
        category=category, chat_ok=chat_ok, tool_ok=False, probe_class="agentic", agentic_ok=False
    )


def _recovery(entry: HealthEntry | None) -> tuple[Any, ...]:
    assert entry is not None
    return (
        entry.agentic_recovering,
        entry.agentic_pass_streak,
        entry.agentic_failure_at,
        entry.agentic_failure_source,
    )


_NOT_RECOVERING = (False, 0, None, None)


def _cache(tmp_path: Path) -> HealthCache:
    return HealthCache(tmp_path / "health-cache.json")


def _recovering_cache(tmp_path: Path, *, failure_minute: float = 0, passes: int = 0) -> HealthCache:
    """A cache whose route ``free/m`` failed at ``failure_minute`` and has ``passes`` counted."""
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(failure_minute - 60))
    cache.record("free/m", _agentic_failure(), _t(failure_minute))
    for index in range(passes):
        cache.record("free/m", _agentic_pass(), _t(failure_minute + 10 * (index + 1)))
    return cache


def _write_stored_entry(path: Path, **overrides: Any) -> None:
    """Write a cache file whose single route has none of the four recovery keys."""
    seeded = HealthCache(path)
    seeded.record("free/m", _agentic_pass(), _t(-60))
    seeded.save()
    payload = json.loads(path.read_text(encoding="utf-8"))
    stored = payload["routes"]["free/m"]
    for key in _RECOVERY_KEYS:
        stored.pop(key, None)
    stored.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_recovery_constants_and_defaults() -> None:
    assert AGENTIC_RECOVERY_PASSES == 2
    assert isinstance(AGENTIC_RECOVERY_IGNORED_CATEGORIES, frozenset)
    assert frozenset(_IGNORED_CATEGORIES) == AGENTIC_RECOVERY_IGNORED_CATEGORIES
    assert AGENTIC_FAILURE_SOURCE_PROBE == "agentic_probe"
    assert AGENTIC_FAILURE_SOURCE_ACCEPTANCE == "acceptance_independent_check"
    assert AGENTIC_FAILURE_SOURCE_LEGACY == "legacy_agentic_failure"
    entry = HealthEntry(
        route_id="free/m",
        category=CATEGORY_OK,
        checked_at=_T0,
        until=_T0,
        consecutive_failures=0,
        chat_ok=True,
        tool_ok=True,
    )
    assert _recovery(entry) == _NOT_RECOVERING
    assert entry.to_dict()["agentic_recovering"] is False


def test_turn_one_timeout_after_a_pass_keeps_proof_and_starts_recovery(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    cache.record("free/m", _agentic_failure(CATEGORY_TIMEOUT, chat_ok=False), _t(30))
    entry = cache.entry("free/m")
    assert entry is not None
    assert entry.agentic_ok is True
    assert entry.agentic_checked_at == _t(0)
    assert _recovery(entry) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_PROBE)


def test_later_turn_timeout_revokes_the_proof_and_starts_recovery(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    cache.record("free/m", _agentic_failure(CATEGORY_TIMEOUT, chat_ok=True), _t(30))
    entry = cache.entry("free/m")
    assert entry is not None
    assert entry.agentic_ok is False
    assert _recovery(entry) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_PROBE)


@pytest.mark.parametrize(
    "category",
    [
        "agentic_fail",
        CATEGORY_OK,
        CATEGORY_UPSTREAM,
        "http_error",
        "malformed_response",
        "brand_new",
    ],
)
def test_every_counted_agentic_failure_starts_recovery(tmp_path: Path, category: str) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    cache.record("free/m", _agentic_failure(category), _t(30))
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_PROBE)


@pytest.mark.parametrize("category", _IGNORED_CATEGORIES)
def test_ignored_categories_neither_start_nor_reset_recovery(tmp_path: Path, category: str) -> None:
    healthy = _cache(tmp_path)
    healthy.record("free/m", _agentic_pass(), _t(0))
    healthy.record("free/m", _agentic_failure(category, chat_ok=False), _t(30))
    assert _recovery(healthy.entry("free/m")) == _NOT_RECOVERING

    recovering = _recovering_cache(tmp_path / "r", failure_minute=0, passes=1)
    before = _recovery(recovering.entry("free/m"))
    assert before == (True, 1, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)
    recovering.record("free/m", _agentic_failure(category, chat_ok=False), _t(60))
    assert _recovery(recovering.entry("free/m")) == before


def test_a_billing_revocation_neither_starts_nor_resets_recovery(tmp_path: Path) -> None:
    revocation = ProbeResult(
        category=CATEGORY_PAYMENT,
        chat_ok=False,
        tool_ok=False,
        failure_scope="route",
        capacity_evidence="billing_402_metered",
    )
    healthy = _cache(tmp_path)
    healthy.record("free/m", _agentic_pass(), _t(0))
    healthy.record("free/m", revocation, _t(30))
    assert _recovery(healthy.entry("free/m")) == _NOT_RECOVERING

    recovering = _recovering_cache(tmp_path / "r", passes=1)
    before = _recovery(recovering.entry("free/m"))
    recovering.record("free/m", revocation, _t(60))
    assert _recovery(recovering.entry("free/m")) == before


def test_two_passes_after_the_failure_end_recovery_and_clear_the_state(tmp_path: Path) -> None:
    cache = _recovering_cache(tmp_path, failure_minute=0)
    cache.record("free/m", _agentic_pass(), _t(10))
    assert _recovery(cache.entry("free/m")) == (True, 1, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)
    cache.record("free/m", _agentic_pass(), _t(20))
    assert _recovery(cache.entry("free/m")) == _NOT_RECOVERING
    stored = cache.entry("free/m")
    assert stored is not None and stored.to_dict()["agentic_recovering"] is False
    assert "agentic_failure_at" not in stored.to_dict()
    assert "agentic_failure_source" not in stored.to_dict()


def test_a_pass_that_started_at_or_before_the_failure_does_not_count(tmp_path: Path) -> None:
    # Ties go to the failure.
    tie = _recovering_cache(tmp_path / "tie", failure_minute=0)
    tie.record("free/m", _agentic_pass(), _t(0))
    assert _recovery(tie.entry("free/m")) == (True, 0, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)
    # A probe that started at 10:00 and finished at 10:05, with a failure at 10:03.
    overlap = _recovering_cache(tmp_path / "overlap", failure_minute=3)
    overlap.record("free/m", _agentic_pass(), _T0)
    assert _recovery(overlap.entry("free/m")) == (True, 0, _t(3), AGENTIC_FAILURE_SOURCE_PROBE)
    # One pass counts; a second one that started before the failure does not.
    partial = _recovering_cache(tmp_path / "partial", failure_minute=3, passes=1)
    partial.record("free/m", _agentic_pass(), _T0)
    assert _recovery(partial.entry("free/m")) == (True, 1, _t(3), AGENTIC_FAILURE_SOURCE_PROBE)


def test_a_counted_failure_after_one_pass_resets_the_streak(tmp_path: Path) -> None:
    cache = _recovering_cache(tmp_path, failure_minute=0, passes=1)
    cache.record("free/m", _agentic_failure("upstream", chat_ok=False), _t(40))
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(40), AGENTIC_FAILURE_SOURCE_PROBE)


def test_only_an_agentic_result_changes_the_recovery_state(tmp_path: Path) -> None:
    for passes in (0, 1):
        cache = _recovering_cache(tmp_path / f"p{passes}", failure_minute=0, passes=passes)
        before = _recovery(cache.entry("free/m"))
        later = _t(120)
        cache.record_liveness("free/m", latency_ms=5.0, pool="p", capacity_evidence=None, now=later)
        assert _recovery(cache.entry("free/m")) == before
        assert (
            cache.record_passive_traffic(
                "free/m", observed_at=_t(125), now=_t(125), source="omniroute_traffic"
            )
            == "recorded"
        )
        assert _recovery(cache.entry("free/m")) == before
        assert (
            cache.record_passive_failure(
                "free/m",
                observed_at=_t(130),
                now=_t(130),
                http_status=500,
                category=CATEGORY_UPSTREAM,
                source="omniroute_traffic",
            )
            == "recorded"
        )
        assert _recovery(cache.entry("free/m")) == before
        # A single-call pass never counts and never clears.
        cache.record(
            "free/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), _t(140)
        )
        assert _recovery(cache.entry("free/m")) == before
        # A single-call failure never sets or resets.
        cache.record(
            "free/m", ProbeResult(category="agentic_fail", chat_ok=True, tool_ok=False), _t(150)
        )
        assert _recovery(cache.entry("free/m")) == before
        cache.record_agentic_evidence(
            "free/m", passed=True, at=_t(160), source="review", child_id="c1"
        )
        assert _recovery(cache.entry("free/m")) == before
        cache.record_agentic_evidence(
            "free/m", passed=False, at=_t(170), source="review", child_id="c2"
        )
        assert _recovery(cache.entry("free/m")) == before


def test_single_call_and_session_writers_never_set_recovery(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    cache.record(
        "free/m", ProbeResult(category="agentic_fail", chat_ok=True, tool_ok=False), _t(10)
    )
    cache.record(
        "free/m", ProbeResult(category=CATEGORY_UPSTREAM, chat_ok=False, tool_ok=False), _t(20)
    )
    cache.record_agentic_evidence("free/m", passed=False, at=_t(30), source="review")
    assert _recovery(cache.entry("free/m")) == _NOT_RECOVERING


def test_the_recovery_fields_survive_save_reload_and_merge_and_save(tmp_path: Path) -> None:
    cache = _recovering_cache(tmp_path, failure_minute=0, passes=1)
    cache.save()
    reloaded = HealthCache(cache.path)
    assert _recovery(reloaded.entry("free/m")) == (True, 1, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)
    reloaded.merge_and_save(
        lambda locked: locked.record(
            "other/m", ProbeResult(category=CATEGORY_OK, chat_ok=True, tool_ok=True), _t(200)
        )
    )
    again = HealthCache(cache.path)
    assert _recovery(again.entry("free/m")) == (True, 1, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)
    stored = json.loads(cache.path.read_text(encoding="utf-8"))["routes"]["free/m"]
    assert stored["agentic_recovering"] is True
    assert stored["agentic_pass_streak"] == 1
    assert stored["agentic_failure_at"] == "2026-12-08T10:00:00Z"
    assert stored["agentic_failure_source"] == AGENTIC_FAILURE_SOURCE_PROBE


def test_a_later_failure_moves_failure_at_forward_only_and_keeps_ties(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(
        path,
        agentic_recovering=True,
        agentic_pass_streak=1,
        agentic_failure_at="2026-12-08T10:30:00Z",
        agentic_failure_source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE,
    )
    cache = HealthCache(path)
    # Earlier failure: time and source stay, the streak resets.
    cache.record("free/m", _agentic_failure(), _t(10))
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    # Equal time: the stored source is kept.
    cache.record("free/m", _agentic_failure(), _t(30))
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    # Later failure: the later failure's source wins.
    cache.record("free/m", _agentic_failure(), _t(45))
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(45), AGENTIC_FAILURE_SOURCE_PROBE)


def test_a_session_failure_on_a_route_with_no_entry_is_not_recovering(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record_agentic_evidence("new/m", passed=False, at=_t(0), source="review")
    cache.save()
    assert _recovery(HealthCache(cache.path).entry("new/m")) == _NOT_RECOVERING
    stored = json.loads(cache.path.read_text(encoding="utf-8"))["routes"]["new/m"]
    assert stored["agentic_recovering"] is False


def test_a_probe_pass_on_a_route_with_no_entry_stores_false(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record("new/m", _agentic_pass(), _t(0))
    cache.save()
    stored = json.loads(cache.path.read_text(encoding="utf-8"))["routes"]["new/m"]
    assert stored["agentic_recovering"] is False
    assert _recovery(HealthCache(cache.path).entry("new/m")) == _NOT_RECOVERING


# -- unknown keys (forward compatibility) ------------------------------------


def _stored_with_unknown_keys(path: Path) -> None:
    _write_stored_entry(
        path, future_scalar="x", future_list=[1, {"a": [2, 3]}], future_map={"k": {"n": None}}
    )


def _unknown_of(path: Path) -> dict[str, Any]:
    stored = json.loads(path.read_text(encoding="utf-8"))["routes"]["free/m"]
    return {key: stored.get(key) for key in ("future_scalar", "future_list", "future_map")}


_UNKNOWN = {
    "future_scalar": "x",
    "future_list": [1, {"a": [2, 3]}],
    "future_map": {"k": {"n": None}},
}


def test_an_entry_with_unknown_keys_is_still_hashable(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _stored_with_unknown_keys(path)
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert isinstance(hash(entry), int)
    assert entry == HealthEntry.from_dict(entry.to_dict())
    assert hash(entry) == hash(HealthEntry.from_dict(entry.to_dict()))


def test_unknown_keys_survive_load_and_save(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _stored_with_unknown_keys(path)
    cache = HealthCache(path)
    cache.save()
    assert _unknown_of(path) == _UNKNOWN


def test_unknown_keys_survive_every_writer_that_rebuilds_an_entry(tmp_path: Path) -> None:
    def fresh(name: str) -> HealthCache:
        path = tmp_path / name / "health-cache.json"
        path.parent.mkdir()
        _stored_with_unknown_keys(path)
        return HealthCache(path)

    def unknown(cache: HealthCache) -> dict[str, Any]:
        entry = cache.entry("free/m")
        assert entry is not None
        payload = entry.to_dict()
        return {key: payload.get(key) for key in _UNKNOWN}

    cache = fresh("record_ok")
    cache.record("free/m", _agentic_pass(), _t(0))
    assert unknown(cache) == _UNKNOWN

    cache = fresh("record_failure")
    cache.record("free/m", _agentic_failure(), _t(0))
    assert unknown(cache) == _UNKNOWN

    cache = fresh("record_liveness")
    cache.record_liveness("free/m", latency_ms=1.0, pool="p", capacity_evidence=None, now=_t(0))
    assert unknown(cache) == _UNKNOWN

    cache = fresh("passive_traffic")
    assert (
        cache.record_passive_traffic(
            "free/m", observed_at=_LATE, now=_LATE, source="omniroute_traffic"
        )
        == "recorded"
    )
    assert unknown(cache) == _UNKNOWN

    cache = fresh("passive_failure")
    assert (
        cache.record_passive_failure(
            "free/m",
            observed_at=_t(0),
            now=_t(0),
            http_status=500,
            category=CATEGORY_UPSTREAM,
            source="omniroute_traffic",
        )
        == "recorded"
    )
    assert unknown(cache) == _UNKNOWN

    cache = fresh("evidence")
    assert cache.record_agentic_evidence("free/m", passed=True, at=_t(0), source="review")
    assert unknown(cache) == _UNKNOWN

    cache = fresh("merge_and_save")
    cache.merge_and_save(lambda locked: locked.record("free/m", _agentic_pass(), _t(0)))
    assert _unknown_of(cache.path) == _UNKNOWN
    cache.merge_and_save(
        lambda locked: locked.record_agentic_evidence(
            "free/m", passed=False, at=_t(10), source="review"
        )
    )
    assert _unknown_of(cache.path) == _UNKNOWN


# -- entries stored before this change (D8) ----------------------------------


def _legacy(tmp_path: Path, **stored: Any) -> HealthEntry:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(path, **stored)
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    return entry


def test_legacy_entry_with_a_passing_agentic_probe_is_not_recovering(tmp_path: Path) -> None:
    entry = _legacy(tmp_path)
    assert entry.agentic_ok is True
    assert _recovery(entry) == _NOT_RECOVERING


@pytest.mark.parametrize(
    "category", [CATEGORY_TIMEOUT, "agentic_fail", CATEGORY_UPSTREAM, "http_error", CATEGORY_OK]
)
def test_legacy_failed_agentic_entry_with_a_counted_category_is_recovering(
    tmp_path: Path, category: str
) -> None:
    entry = _legacy(
        tmp_path,
        agentic_ok=False,
        healthy=False,
        category=category,
        agentic_checked_at="2026-12-08T09:15:00Z",
    )
    assert _recovery(entry) == (True, 0, _t(-45), AGENTIC_FAILURE_SOURCE_LEGACY)


@pytest.mark.parametrize("category", _IGNORED_CATEGORIES)
def test_legacy_failed_agentic_entry_with_an_ignored_category_is_not_recovering(
    tmp_path: Path, category: str
) -> None:
    entry = _legacy(
        tmp_path,
        agentic_ok=False,
        healthy=False,
        category=category,
        agentic_checked_at="2026-12-08T09:15:00Z",
    )
    assert _recovery(entry) == _NOT_RECOVERING


def test_legacy_failed_entry_without_an_agentic_time_is_not_recovering(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(path, agentic_ok=False, healthy=False, category=CATEGORY_TIMEOUT)
    # ``_write_stored_entry`` seeds a checked time; remove it.
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["routes"]["free/m"]["agentic_checked_at"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    entry = HealthCache(path).entry("free/m")
    assert entry is not None and entry.agentic_checked_at is None
    assert _recovery(entry) == _NOT_RECOVERING


def test_a_classified_legacy_entry_is_not_reclassified_by_a_later_write(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(
        path,
        agentic_ok=False,
        healthy=False,
        category=CATEGORY_TIMEOUT,
        agentic_checked_at="2026-12-08T09:15:00Z",
    )
    cache = HealthCache(path)
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(-45), AGENTIC_FAILURE_SOURCE_LEGACY)
    cache.record(
        "free/m", ProbeResult(category=CATEGORY_CATALOG_STALE, chat_ok=False, tool_ok=False), _t(0)
    )
    cache.save()
    reloaded = HealthCache(path)
    assert _recovery(reloaded.entry("free/m")) == (True, 0, _t(-45), AGENTIC_FAILURE_SOURCE_LEGACY)

    # And the other way: a classified not-recovering entry stays so.
    other = tmp_path / "other.json"
    _write_stored_entry(
        other,
        agentic_ok=False,
        healthy=False,
        category=CATEGORY_CATALOG_STALE,
        agentic_checked_at="2026-12-08T09:15:00Z",
    )
    cache = HealthCache(other)
    assert _recovery(cache.entry("free/m")) == _NOT_RECOVERING
    cache.record(
        "free/m", ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False), _t(0)
    )
    cache.save()
    assert _recovery(HealthCache(other).entry("free/m")) == _NOT_RECOVERING


def test_agentic_capability_for_a_not_recovering_entry_has_todays_keys(tmp_path: Path) -> None:
    entry = _legacy(tmp_path)
    capability = agentic_capability(entry, _t(0), CapacityClass.FREE)
    assert set(capability) == {
        "source",
        "child_id",
        "checked_at",
        "qualified",
        "ttl_seconds",
        "ledger",
    }
    assert capability["qualified"] is True


# -- wrongly typed or oddly formatted stored values --------------------------

_MALFORMED = [
    {"agentic_pass_streak": "x"},
    {"agentic_recovering": "yes"},
    {"agentic_recovering": False, "agentic_pass_streak": True},
    {"agentic_recovering": False, "agentic_failure_source": 7},
]


@pytest.mark.parametrize("stored", _MALFORMED)
def test_wrongly_typed_recovery_fields_are_read_as_if_absent(
    tmp_path: Path, stored: dict[str, Any]
) -> None:
    # Passing proof: classified not recovering, never raises.
    ok_path = tmp_path / "ok.json"
    _write_stored_entry(ok_path, **stored)
    entry = HealthCache(ok_path).entry("free/m")
    assert entry is not None
    assert _recovery(entry) == _NOT_RECOVERING
    # Failed proof with a counted category: the D8 rule starts recovery.
    bad_path = tmp_path / "bad.json"
    _write_stored_entry(
        bad_path,
        agentic_ok=False,
        healthy=False,
        category=CATEGORY_TIMEOUT,
        agentic_checked_at="2026-12-08T09:15:00Z",
        **stored,
    )
    entry = HealthCache(bad_path).entry("free/m")
    assert entry is not None
    assert _recovery(entry) == (True, 0, _t(-45), AGENTIC_FAILURE_SOURCE_LEGACY)


# A stored ``agentic_recovering: true`` is a valid claim of a failure; a malformed sibling field
# must not erase it (final review R2: fail closed, never reclassify by category).
_RECOVERING_TRUE_MALFORMED = [
    {"agentic_failure_at": "not-a-time", "agentic_pass_streak": 1},
    {"agentic_pass_streak": 1},
    {"agentic_failure_at": "2026-12-08T10:03:00Z", "agentic_pass_streak": "x"},
    {"agentic_failure_at": "2026-12-08T10:03:00Z", "agentic_failure_source": 7},
]


@pytest.mark.parametrize("stored", _RECOVERING_TRUE_MALFORMED)
def test_a_stored_recovering_true_with_a_malformed_sibling_stays_recovering(
    tmp_path: Path, stored: dict[str, Any]
) -> None:
    path = tmp_path / "ok.json"
    # A passing proof, which category classification would call not recovering.
    _write_stored_entry(path, agentic_ok=True, agentic_recovering=True, **stored)
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert entry.agentic_ok is True
    # Streak 0, failure at the proof's own time, the legacy source.
    assert _recovery(entry) == (True, 0, entry.agentic_checked_at, AGENTIC_FAILURE_SOURCE_LEGACY)
    assert entry.agentic_checked_at is not None


def test_a_stored_recovering_true_with_no_proof_time_falls_back_to_the_epoch(
    tmp_path: Path,
) -> None:
    path = tmp_path / "epoch.json"
    _write_stored_entry(
        path,
        agentic_ok=True,
        agentic_recovering=True,
        agentic_failure_at="bad",
        agentic_checked_at=None,
    )
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert _recovery(entry) == (
        True,
        0,
        datetime(1970, 1, 1, tzinfo=timezone.utc),
        AGENTIC_FAILURE_SOURCE_LEGACY,
    )


@pytest.mark.parametrize("suffix", ["Z", "+00:00"])
def test_failure_at_with_z_or_offset_suffix_is_aware_utc_and_compares(
    tmp_path: Path, suffix: str
) -> None:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(
        path,
        agentic_recovering=True,
        agentic_pass_streak=0,
        agentic_failure_at=f"2026-12-08T10:03:00{suffix}",
        agentic_failure_source=AGENTIC_FAILURE_SOURCE_PROBE,
    )
    cache = HealthCache(path)
    entry = cache.entry("free/m")
    assert entry is not None
    assert entry.agentic_failure_at == _t(3)
    assert entry.agentic_failure_at is not None
    assert entry.agentic_failure_at.utcoffset() == timedelta(0)
    # A probe that started at 10:00 does not count; one at 10:04 does.
    cache.record("free/m", _agentic_pass(), _T0)
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(3), AGENTIC_FAILURE_SOURCE_PROBE)
    cache.record("free/m", _agentic_pass(), _t(4))
    assert _recovery(cache.entry("free/m")) == (True, 1, _t(3), AGENTIC_FAILURE_SOURCE_PROBE)
    cache.save()
    stored = json.loads(path.read_text(encoding="utf-8"))["routes"]["free/m"]
    assert stored["agentic_failure_at"] == "2026-12-08T10:03:00Z"


# ---------------------------------------------------------------------------
# #1466 task 1.5: the recovery helper, the capacity argument, acceptance's writer
# ---------------------------------------------------------------------------

_TODAYS_KEYS = {"source", "child_id", "checked_at", "qualified", "ttl_seconds", "ledger"}
_RECOVERY_CAPABILITY_KEYS = {
    "recovering",
    "pass_streak",
    "passes_needed",
    "failure_at",
    "failure_source",
}
_APPLIES = (CapacityClass.FREE, CapacityClass.UNKNOWN)
_DOES_NOT_APPLY = (CapacityClass.SUBSCRIPTION, CapacityClass.METERED)


def _recovering_entry(tmp_path: Path, *, passes: int = 0) -> HealthEntry:
    entry = _recovering_cache(tmp_path, passes=passes).entry("free/m")
    assert entry is not None
    assert entry.agentic_recovering
    return entry


@pytest.mark.parametrize("capacity", _APPLIES)
def test_recovery_applies_to_a_recovering_free_or_unknown_route(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    entry = _recovering_entry(tmp_path)
    assert agentic_recovery_applies(entry, capacity) is True
    assert agentic_recovery_applies(entry, capacity.value) is True


@pytest.mark.parametrize("capacity", _DOES_NOT_APPLY)
def test_recovery_never_applies_to_subscription_or_metered(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    entry = _recovering_entry(tmp_path)
    assert agentic_recovery_applies(entry, capacity) is False
    assert agentic_recovery_applies(entry, capacity.value) is False


@pytest.mark.parametrize("capacity", list(CapacityClass))
def test_recovery_does_not_apply_without_a_recovering_entry(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    healthy = _cache(tmp_path)
    healthy.record("free/m", _agentic_pass(), _t(0))
    assert agentic_recovery_applies(healthy.entry("free/m"), capacity) is False
    assert agentic_recovery_applies(None, capacity) is False
    assert agentic_recovery_applies(None, capacity.value) is False


@pytest.mark.parametrize("bad", ["", "FREE", "freee", "paid", "capacity_evidence"])
def test_recovery_helper_rejects_an_unrecognised_capacity_string(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        agentic_recovery_applies(_recovering_entry(tmp_path), bad)
    with pytest.raises(ValueError):
        agentic_recovery_applies(None, bad)


@pytest.mark.parametrize("capacity", _APPLIES)
@pytest.mark.parametrize("passes", [0, 1])
def test_capability_of_a_recovering_free_or_unknown_entry_is_unqualified_and_visible(
    tmp_path: Path, capacity: CapacityClass, passes: int
) -> None:
    now = _t(passes * 10 + 1)
    # Give the entry a fresh passing proof so the proof alone would qualify.
    entry = replace(
        _recovering_entry(tmp_path, passes=passes), agentic_ok=True, agentic_checked_at=_t(0.5)
    )
    assert agentic_capability(replace(entry, agentic_recovering=False), now, capacity)["qualified"]
    capability = agentic_capability(entry, now, capacity)
    assert capability["qualified"] is False
    assert set(capability) == _TODAYS_KEYS | _RECOVERY_CAPABILITY_KEYS
    assert capability["recovering"] is True
    assert capability["pass_streak"] == passes
    assert capability["passes_needed"] == AGENTIC_RECOVERY_PASSES
    assert capability["failure_at"] == "2026-12-08T10:00:00Z"
    assert capability["failure_source"] == AGENTIC_FAILURE_SOURCE_PROBE


@pytest.mark.parametrize("capacity", _APPLIES)
def test_capability_failure_at_is_none_when_the_entry_has_no_failure_time(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    entry = replace(
        _recovering_entry(tmp_path), agentic_failure_at=None, agentic_failure_source=None
    )
    capability = agentic_capability(entry, _t(1), capacity)
    assert capability["failure_at"] is None
    assert capability["failure_source"] is None


@pytest.mark.parametrize("capacity", _DOES_NOT_APPLY)
def test_capability_of_a_recovering_subscription_or_metered_entry_is_unchanged(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    entry = replace(_recovering_entry(tmp_path), agentic_ok=True, agentic_checked_at=_t(0.5))
    plain = replace(entry, agentic_recovering=False)
    for given in (capacity, capacity.value):
        assert agentic_capability(entry, _t(1), given) == agentic_capability(plain, _t(1), given)
        assert set(agentic_capability(entry, _t(1), given)) == _TODAYS_KEYS
        assert "recovering" not in agentic_capability(entry, _t(1), given)
    assert agentic_capability(entry, _t(1), capacity)["qualified"] is True


@pytest.mark.parametrize("capacity", list(CapacityClass))
def test_capability_of_a_not_recovering_entry_has_todays_keys_for_every_capacity(
    tmp_path: Path, capacity: CapacityClass
) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    capability = agentic_capability(cache.entry("free/m"), _t(1), capacity)
    assert set(capability) == _TODAYS_KEYS
    assert capability["qualified"] is True
    assert set(agentic_capability(None, _t(1), capacity)) == _TODAYS_KEYS


def test_capability_requires_a_capacity_class(tmp_path: Path) -> None:
    entry = _recovering_entry(tmp_path)
    with pytest.raises(TypeError):
        agentic_capability(entry, _t(1))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        agentic_capability(entry, _t(1), "capacity_evidence")


# -- acceptance's writer: record_agentic_failure (D6) --------------------------


def _save_and_reload(cache: HealthCache) -> HealthCache:
    return HealthCache(cache.path)


def test_record_agentic_failure_starts_recovery_and_touches_nothing_else(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(0))
    cache.save()
    before = cache.entry("free/m")
    assert before is not None
    recorded = cache.record_agentic_failure(
        ["free/m"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    assert recorded == ["free/m"]
    after = _save_and_reload(cache).entry("free/m")
    assert after is not None
    assert _recovery(after) == (True, 0, _t(5), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    # Only the recovery fields and the write revision move.
    assert replace(after, write_revision=before.write_revision, **_unrecovered(before)) == before
    assert after.agentic_ok is True
    assert after.agentic_checked_at == before.agentic_checked_at
    assert after.session_agentic_ok == before.session_agentic_ok
    assert after.session_agentic_at == before.session_agentic_at
    assert after.last_failure_at == before.last_failure_at
    assert after.healthy and after.category == CATEGORY_OK
    assert after.state_at(_t(1)) == before.state_at(_t(1))


def _unrecovered(entry: HealthEntry) -> dict[str, Any]:
    return {
        "agentic_recovering": entry.agentic_recovering,
        "agentic_pass_streak": entry.agentic_pass_streak,
        "agentic_failure_at": entry.agentic_failure_at,
        "agentic_failure_source": entry.agentic_failure_source,
    }


def test_record_agentic_failure_restarts_a_streak_and_replaces_the_source(tmp_path: Path) -> None:
    cache = _recovering_cache(tmp_path, passes=1)
    cache.save()
    assert _recovery(cache.entry("free/m"))[:2] == (True, 1)
    recorded = cache.record_agentic_failure(
        ["free/m"], at=_t(30), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    assert recorded == ["free/m"]
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(30), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)


def test_record_agentic_failure_records_several_routes_and_returns_them_in_order(
    tmp_path: Path,
) -> None:
    cache = _cache(tmp_path)
    cache.record("free/a", _agentic_pass(), _t(0))
    cache.save()
    recorded = cache.record_agentic_failure(
        iter(["free/a", "free/b"]), at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    assert recorded == ["free/a", "free/b"]
    reloaded = HealthCache(cache.path)
    assert _recovery(reloaded.entry("free/a"))[0] is True
    assert _recovery(reloaded.entry("free/b")) == (
        True,
        0,
        _t(5),
        AGENTIC_FAILURE_SOURCE_ACCEPTANCE,
    )


@pytest.mark.parametrize(
    ("at_minute", "expected", "source"),
    [
        (-1, False, AGENTIC_FAILURE_SOURCE_PROBE),
        (-0.001, False, AGENTIC_FAILURE_SOURCE_PROBE),
        # A tie on failure time is recorded, but the stored source is kept (D3).
        (0, True, AGENTIC_FAILURE_SOURCE_PROBE),
        (1, True, AGENTIC_FAILURE_SOURCE_ACCEPTANCE),
    ],
)
def test_record_agentic_failure_ignores_a_time_older_than_the_last_failure(
    tmp_path: Path, at_minute: float, expected: bool, source: str
) -> None:
    cache = _recovering_cache(tmp_path, failure_minute=0)
    cache.save()
    recorded = cache.record_agentic_failure(
        ["free/m"], at=_t(at_minute), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    assert recorded == (["free/m"] if expected else [])
    if expected:
        stored = _recovery(HealthCache(cache.path).entry("free/m"))
        assert stored == (True, 0, _t(at_minute), source)
    else:
        assert _recovery(cache.entry("free/m")) == (True, 0, _t(0), AGENTIC_FAILURE_SOURCE_PROBE)


def test_record_agentic_failure_ignores_a_time_older_than_the_last_agentic_probe(
    tmp_path: Path,
) -> None:
    cache = _cache(tmp_path)
    cache.record("free/m", _agentic_pass(), _t(10))
    cache.save()
    assert (
        cache.record_agentic_failure(["free/m"], at=_t(9), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
        == []
    )
    assert _recovery(cache.entry("free/m")) == _NOT_RECOVERING
    # An equal time is recorded: the failure wins the tie.
    assert cache.record_agentic_failure(
        ["free/m"], at=_t(10), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    ) == ["free/m"]
    assert _recovery(cache.entry("free/m")) == (True, 0, _t(10), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)


def test_record_agentic_failure_uses_the_later_of_failure_time_and_probe_time(
    tmp_path: Path,
) -> None:
    cache = _recovering_cache(tmp_path, failure_minute=0, passes=1)  # pass probe at minute 10
    cache.save()
    assert (
        cache.record_agentic_failure(["free/m"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
        == []
    )
    assert _recovery(cache.entry("free/m"))[:2] == (True, 1)


def test_record_agentic_failure_on_a_route_with_no_entry_builds_the_minimal_entry(
    tmp_path: Path,
) -> None:
    cache = _cache(tmp_path)
    recorded = cache.record_agentic_failure(
        ["free/new"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    assert recorded == ["free/new"]
    entry = HealthCache(cache.path).entry("free/new")
    assert entry is not None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert entry.category == CATEGORY_OK
    assert entry.checked_at == epoch
    assert not entry.healthy
    assert entry.state_at(_t(5)) == STATE_UNPROBED
    assert HealthCache(cache.path).lookup("free/new", _t(5)).state == STATE_UNPROBED
    assert _recovery(entry) == (True, 0, _t(5), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    # No proof: not agentic, never probed, no session evidence, no failure time.
    assert entry.agentic_ok is False
    assert entry.agentic_checked_at is None
    assert entry.session_agentic_at is None
    assert entry.last_failure_at is None
    assert entry.extra_fields == ()


def test_the_minimal_entry_cannot_supersede_an_in_flight_probe(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    cache.record_agentic_failure(["free/new"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    entry = cache.entry("free/new")
    assert entry is not None
    assert entry.checked_at < _t(-10_000)


def test_record_agentic_failure_with_no_routes_changes_nothing(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    assert (
        cache.record_agentic_failure([], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE) == []
    )
    assert cache.routes() == {}


def test_record_agentic_failure_keeps_unknown_stored_keys(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    _write_stored_entry(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["routes"]["free/m"]["from_the_future"] = {"nested": [1, 2]}
    path.write_text(json.dumps(payload), encoding="utf-8")
    cache = HealthCache(path)
    assert cache.record_agentic_failure(
        ["free/m"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    ) == ["free/m"]
    stored = json.loads(path.read_text(encoding="utf-8"))["routes"]["free/m"]
    assert stored["from_the_future"] == {"nested": [1, 2]}
    assert stored["agentic_recovering"] is True
    assert stored["agentic_failure_source"] == AGENTIC_FAILURE_SOURCE_ACCEPTANCE


def test_record_agentic_failure_saves_through_merge_and_save(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    seen: list[str] = []
    original = HealthCache.merge_and_save

    def spy(self: HealthCache, mutate: Any, **kwargs: Any) -> None:
        seen.append("merge_and_save")
        original(self, mutate, **kwargs)

    HealthCache.merge_and_save = spy  # type: ignore[method-assign]
    try:
        cache.record_agentic_failure(["free/m"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE)
    finally:
        HealthCache.merge_and_save = original  # type: ignore[method-assign]
    assert seen == ["merge_and_save"]
    assert _recovery(HealthCache(cache.path).entry("free/m"))[0] is True


def test_record_agentic_failure_does_not_overwrite_a_concurrent_writer(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    acceptance = HealthCache(path)  # loaded before the screen writes
    screen = HealthCache(path)
    screen.merge_and_save(lambda c: c.record("free/other", _agentic_pass(), _t(0)))
    assert acceptance.record_agentic_failure(
        ["free/m"], at=_t(5), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    ) == ["free/m"]
    reloaded = HealthCache(path)
    assert reloaded.entry("free/other") is not None
    assert _recovery(reloaded.entry("free/m"))[0] is True


# -- review focus: acceptance and the screen write the same route from two instances ------------


def test_acceptance_failure_then_screen_probe_keep_both_writes_and_count_the_pass(
    tmp_path: Path,
) -> None:
    path = tmp_path / "health-cache.json"
    seed = HealthCache(path)
    seed.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(-60)))
    acceptance = HealthCache(path)
    screen = HealthCache(path)  # both loaded before either writes
    acceptance.record_agentic_failure(
        ["free/m"], at=_t(0), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    # The screen's probe started at minute 5, after the failure.
    screen.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(5)))
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert entry.agentic_ok is True
    assert entry.agentic_checked_at == _t(5)
    assert entry.checked_at == _t(5)
    assert entry.healthy
    assert _recovery(entry) == (True, 1, _t(0), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)


def test_screen_probe_then_acceptance_failure_keep_both_writes(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    seed = HealthCache(path)
    seed.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(-60)))
    acceptance = HealthCache(path)
    screen = HealthCache(path)
    screen.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(5)))
    acceptance.record_agentic_failure(
        ["free/m"], at=_t(6), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert entry.agentic_checked_at == _t(5)
    assert entry.checked_at == _t(5)
    assert _recovery(entry) == (True, 0, _t(6), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)


def test_a_probe_that_started_before_the_acceptance_failure_does_not_count(tmp_path: Path) -> None:
    path = tmp_path / "health-cache.json"
    seed = HealthCache(path)
    seed.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(-60)))
    acceptance = HealthCache(path)
    screen = HealthCache(path)
    acceptance.record_agentic_failure(
        ["free/m"], at=_t(10), source=AGENTIC_FAILURE_SOURCE_ACCEPTANCE
    )
    # Started at minute 5, saved after the failure landed: it began before the failure.
    screen.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _t(5)))
    entry = HealthCache(path).entry("free/m")
    assert entry is not None
    assert _recovery(entry) == (True, 0, _t(10), AGENTIC_FAILURE_SOURCE_ACCEPTANCE)


# ---------------------------------------------------------------------------
# Rescreen hints expire after 24 hours (#1476)
# ---------------------------------------------------------------------------

_HINT_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)


def _hint_cache(path: Path, now: datetime = _HINT_NOW) -> HealthCache:
    return HealthCache(path, clock=lambda: now)


def _hints_on_disk(path: Path) -> dict[str, str]:
    return json.loads(path.read_text(encoding="utf-8")).get("rescreen_requests", {})


def _write_hints(path: Path, hints: dict[str, datetime]) -> None:
    """Put hints on disk exactly as an older build left them, bypassing expiry."""
    payload = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    payload["rescreen_requests"] = {route: format_datetime(at) for route, at in hints.items()}
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_rescreen_hint_older_than_a_day_is_dropped_on_read(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _write_hints(
        path,
        {
            "old/route": _HINT_NOW - timedelta(hours=24, seconds=1),
            "fresh/route": _HINT_NOW - timedelta(hours=23, minutes=59),
        },
    )
    assert _hint_cache(path).rescreen_requests() == {"fresh/route"}


def test_rescreen_hint_expires_at_exactly_twenty_four_hours(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _write_hints(path, {"edge/route": _HINT_NOW - timedelta(hours=24)})
    assert _hint_cache(path).rescreen_requests() == set()


def test_rescreen_hint_ages_out_in_a_cache_object_that_stays_open(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    clock = [_HINT_NOW]
    cache = HealthCache(path, clock=lambda: clock[0])
    cache.request_rescreen(["route/a"], now=_HINT_NOW)
    assert cache.rescreen_requests() == {"route/a"}
    clock[0] = _HINT_NOW + timedelta(hours=24, seconds=1)
    assert cache.rescreen_requests() == set()


def test_rescreen_hint_older_than_a_day_is_dropped_on_save(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _write_hints(
        path,
        {"old/route": _HINT_NOW - timedelta(days=3), "fresh/route": _HINT_NOW - timedelta(hours=1)},
    )
    assert set(_hints_on_disk(path)) == {"old/route", "fresh/route"}
    # An unrelated writer (a probe record) saves; it knows nothing about hints.
    _hint_cache(path).merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _HINT_NOW))
    assert set(_hints_on_disk(path)) == {"fresh/route"}


def test_complete_rescreen_still_removes_a_fresh_hint(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _write_hints(path, {"a/route": _HINT_NOW, "b/route": _HINT_NOW})
    _hint_cache(path).complete_rescreen("a/route")
    assert _hint_cache(path).rescreen_requests() == {"b/route"}
    assert set(_hints_on_disk(path)) == {"b/route"}


def test_requesting_a_hint_again_renews_its_clock(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    # Live (1 h old) when it is queued again, so only a renewal can keep it past 24 h.
    _write_hints(path, {"a/route": _HINT_NOW - timedelta(hours=1)})
    later = _HINT_NOW + timedelta(hours=2)
    _hint_cache(path, later).request_rescreen(["a/route"], now=later)
    # 25 h after the first request, 23 h after the renewal.
    assert _hint_cache(path, later + timedelta(hours=23)).rescreen_requests() == {"a/route"}


def test_request_rescreen_with_an_old_now_does_not_write_an_expired_hint(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _hint_cache(path).request_rescreen(["a/route"], now=_HINT_NOW - timedelta(days=2))
    assert _hints_on_disk(path) == {}


def test_save_drops_hints_that_aged_out_while_the_cache_was_open(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    clock = [_HINT_NOW]
    cache = HealthCache(path, clock=lambda: clock[0])
    cache.request_rescreen(["a/route"], now=_HINT_NOW)
    clock[0] = _HINT_NOW + timedelta(hours=6)
    cache.request_rescreen(["b/route"], now=clock[0])
    assert set(_hints_on_disk(path)) == {"a/route", "b/route"}
    clock[0] = _HINT_NOW + timedelta(hours=24, minutes=1)  # a/route aged out, b/route did not
    cache.save()
    assert set(_hints_on_disk(path)) == {"b/route"}


def test_existing_backlog_is_cleared_by_the_first_save_and_stays_clear(tmp_path: Path) -> None:
    """The one-time clear needs no migration: the first writer after deploy drops the backlog."""
    path = tmp_path / "health.json"
    seed = _hint_cache(path)
    seed.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _HINT_NOW))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rescreen_requests"] = {
        f"free/never-probed-{i}": format_datetime(
            _HINT_NOW - timedelta(days=1 + i % 30, hours=i % 5)
        )
        for i in range(500)
    }
    payload["rescreen_requests"]["free/recent"] = format_datetime(_HINT_NOW - timedelta(hours=2))
    path.write_text(json.dumps(payload), encoding="utf-8")

    _hint_cache(path).merge_and_save(lambda c: None)
    assert set(_hints_on_disk(path)) == {"free/recent"}

    settled = path.read_bytes()
    _hint_cache(path).merge_and_save(lambda c: None)
    assert path.read_bytes() == settled


def test_all_hints_expired_leaves_no_hint_key_and_keeps_health(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    cache = _hint_cache(path)
    cache.merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _HINT_NOW))
    # The expired hint is on the same route as the health entry.
    _write_hints(path, {"free/m": _HINT_NOW - timedelta(days=9)})
    before = _hint_cache(path).entry("free/m")
    assert before is not None and before.healthy
    _hint_cache(path).merge_and_save(lambda c: None)
    assert "rescreen_requests" not in json.loads(path.read_text(encoding="utf-8"))
    after = _hint_cache(path).entry("free/m")
    # Hints are scheduling only: dropping one never touches a route's health.
    assert after is not None and after.to_dict() == before.to_dict()


def test_unreadable_and_far_future_hint_stamps_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "health.json"
    _hint_cache(path).merge_and_save(lambda c: c.record("free/m", _agentic_pass(), _HINT_NOW))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rescreen_requests"] = {
        "bad/stamp": "not a time",
        "future/route": format_datetime(_HINT_NOW + timedelta(days=30)),
        "skew/route": format_datetime(_HINT_NOW + timedelta(minutes=5)),
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert _hint_cache(path).rescreen_requests() == {"skew/route"}
