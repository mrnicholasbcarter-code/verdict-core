"""Consented identify screening reuses the three-turn agentic probe, not chat proof."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verdict import identify
from verdict.http_safety import UNTRUSTED_RESPONSE_REASONS
from verdict.metadata.records import (
    SOURCE_OPENROUTER_AA,
    FieldProvenance,
    ModelMetadataRecord,
    ProvenancedField,
    SoftScores,
)
from verdict.metadata.store import MetadataSnapshot
from verdict.omniroute_evidence import LiveCandidate, OmniRouteEvidence, TrafficEvidence
from verdict.orchestration.health_cache import (
    CATEGORY_PAYMENT,
    HealthCache,
    HealthCacheLockTimeoutError,
    HealthEntry,
    ProbeResult,
)
from verdict.prove_at_rest import (
    AGENTIC_PROBE_FILE,
    AGENTIC_TOOL_EDIT,
    AGENTIC_TOOL_READ,
    ProbeExchange,
    _inband_refusal_exchange,
)

NOW = datetime(2026, 10, 21, 12, tzinfo=timezone.utc)
pytestmark = pytest.mark.usefixtures("no_gateway_network")


def snapshot():
    ids = ["p/weak", "p/strong", "q/model", "alias/strong"]
    return OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"p", "q"}),
        proven_by_traffic={
            r: TrafficEvidence(r, "q" if r.startswith("q/") else "p", "healthy", 2, 2, NOW)
            for r in ids
        },
        cooled_models=frozenset(),
        source_errors=(),
        route_identities={r: ("q" if r.startswith("q/") else "p", r.split("/", 1)[1]) for r in ids},
        route_capacities={r: "free" if r == "p/weak" else "subscription" for r in ids},
    )


def ratings():
    records = tuple(
        ModelMetadataRecord(
            id=route,
            omniroute_ids=(route,),
            scores=SoftScores(
                aa_coding=ProvenancedField(
                    value=score,
                    provenance=FieldProvenance(source="openrouter_aa", fetched_at=NOW.isoformat()),
                )
            ),
        )
        for route, score in [
            ("p/strong", 90),
            ("alias/strong", 90),
            ("q/model", 70),
            ("p/weak", 10),
        ]
    )
    return MetadataSnapshot(
        schema_version="1", refreshed_at=NOW.isoformat(), sources={}, records=records
    )


def passing(calls):
    def send(route, payload, timeout):
        calls.append((route, payload))
        turn = sum(m.get("role") == "user" for m in payload["messages"]) - 1
        script = [
            (AGENTIC_TOOL_READ, {"path": AGENTIC_PROBE_FILE}),
            (
                AGENTIC_TOOL_EDIT,
                {"path": AGENTIC_PROBE_FILE, "old_text": "line two", "new_text": "LINE TWO"},
            ),
            (AGENTIC_TOOL_READ, {"path": AGENTIC_PROBE_FILE}),
        ]
        name, args = script[turn]
        return ProbeExchange(
            http_status=200,
            ok=True,
            reported_model=route,
            latency_ms=2,
            response_body={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"t{turn}",
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                            ],
                        }
                    }
                ]
            },
        )

    return send


def _seed_fresh_passports(tmp_path, monkeypatch, routes):
    """Write a fresh healthy prove-at-rest passport for each route.

    ``skipped_fresh`` requires the admission passport to still be valid (ADR-055):
    the health cache keeps 24h proof but the passport dies at 6h, so the screen
    only skips a route while its passport is live.
    """
    from verdict.model_passports import ModelPassport

    state = tmp_path / "prove-at-rest-state.json"
    monkeypatch.setenv("VERDICT_PROVE_AT_REST_STATE", str(state))
    results = []
    for route in routes:
        provider = route.split("/", 1)[0]
        passport = ModelPassport(
            provider=provider,
            model_id=route,
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=2),
            last_verified_timestamp=NOW - timedelta(minutes=2),
        )
        results.append(
            {
                "identity_id": route,
                "status": "healthy",
                "provider": route.split("/", 1)[0],
                "proved_at": (NOW - timedelta(minutes=30)).isoformat(),
                "passport": passport.to_dict(),
            }
        )
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cycle_id": "test",
                "started_at": (NOW - timedelta(hours=1)).isoformat(),
                "finished_at": NOW.isoformat(),
                "results": results,
                "admitted": [r for r in routes],
            }
        )
    )


def screen(tmp_path, calls, **kwargs):
    options = dict(
        metadata=ratings(),
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=1,
        max_routes=2,
        clock=lambda: NOW,
        capacities=("subscription",),
    )
    options.update(kwargs)
    return identify.screen_models(snapshot(), **options)


def test_screen_without_consent_sends_nothing(tmp_path):
    calls = []
    with pytest.raises(ValueError, match="live_probe_consent_required"):
        screen(tmp_path, calls, allow_live_probe=False)
    assert calls == []
    assert not (tmp_path / "health.json").exists()


def test_screen_continues_to_next_route_after_one_dropped_connection(tmp_path):
    calls = []

    def send(route, payload, timeout):
        calls.append(route)
        if route == "alias/strong":
            return ProbeExchange(http_status=None, ok=False, error_category="timeout")
        return passing([])(route, payload, timeout)

    report = screen(tmp_path, [], transport=send, max_per_provider=5, max_routes=2)
    assert "q/model" in calls
    assert report["routes_checked"] == 2


def test_screen_caps_strongest_first_alias_dedupe_and_subscription_proof(tmp_path):
    calls = []
    report = screen(tmp_path, calls, capacities=("free", "subscription"))
    checked = [r for r in report["routes"] if r["turns_sent"]]
    assert [r["route_id"] for r in checked] == ["alias/strong", "q/model"]
    assert checked[0]["basis"] == "score"
    assert checked[0]["score"] == 90
    assert checked[0]["provider"] == "p"
    assert all(r["result"] == "pass" and r["turns_sent"] == 3 for r in checked)
    assert report["routes_checked"] == report["passed"] == 2
    assert report["model_requests_sent"] == len(calls) == 6
    assert report["stopped_reason"] == "route_cap"
    assert {r["result"] for r in report["routes"]} >= {"skipped_alias", "skipped_cap"}
    cache = HealthCache(tmp_path / "health.json")
    entry = cache.entry("alias/strong")
    assert entry.agentic_ok and entry.identity == "verified"
    assert entry.agentic_checked_at == NOW
    assert cache.entry("p/strong") is None
    assert any(m["role"] == "tool" for m in calls[1][1]["messages"])
    assert cache.entry("q/model").agentic_checked_at == NOW


def test_total_and_per_provider_caps_are_independent(tmp_path):
    calls = []
    report = screen(tmp_path, calls, max_routes=1, max_per_provider=5)
    assert len(calls) == 3
    assert report["routes_checked"] == 1
    assert report["stopped_reason"] == "route_cap"
    other = tmp_path / "other"
    report = screen(
        other, [], max_routes=5, max_per_provider=1, capacities=("free", "subscription")
    )
    assert report["routes_checked"] == 2
    assert report["stopped_reason"] == "provider_cap"


def test_capacity_is_only_an_explicit_filter(tmp_path):
    calls = []
    report = screen(tmp_path, calls, capacities=("free",))
    assert [r[0] for r in calls] == ["p/weak"] * 3
    assert report["routes_checked"] == 1
    assert report["model_requests_sent"] == 3


def test_fresh_agentic_route_is_reprobed_and_chat_does_not_qualify(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong"])
    cache = HealthCache(tmp_path / "health.json")
    cache.record(
        "alias/strong",
        ProbeResult(
            category="ok",
            chat_ok=True,
            tool_ok=True,
            probe_class="agentic",
            agentic_ok=True,
            identity="verified",
        ),
        NOW - timedelta(hours=1),
    )
    cache.record("q/model", ProbeResult(category="ok", chat_ok=True, tool_ok=True), NOW)
    cache.save()
    calls = []
    report = screen(tmp_path, calls, cache=cache)
    assert [r[0] for r in calls] == ["alias/strong"] * 3 + ["q/model"] * 3
    assert report["routes_checked"] == report["passed"] == 2
    assert cache.entry("alias/strong").agentic_checked_at == NOW
    assert cache.entry("q/model").agentic_ok


@pytest.mark.parametrize("limit_turn", [1, 2, 3])
def test_429_writes_no_capability_and_stops_provider_only(tmp_path, limit_turn):
    calls = []
    good = passing(calls)

    def send(route, payload, timeout):
        if route == "alias/strong" and len(calls) + 1 == limit_turn:
            calls.append((route, payload))
            return ProbeExchange(http_status=429, ok=False, retry_after_seconds=60)
        return good(route, payload, timeout)

    report = screen(tmp_path, calls, transport=send, max_per_provider=5, max_routes=5)
    assert [r[0] for r in calls] == ["alias/strong"] * limit_turn + ["q/model"] * 3
    assert report["model_requests_sent"] == limit_turn + 3
    assert report["routes"][0]["result"] == "rate_limited"
    assert (
        next(r for r in report["routes"] if r["route_id"] == "p/strong")["result"]
        == "skipped_alias"
    )
    cache = HealthCache(tmp_path / "health.json")
    assert cache.entry("alias/strong") is None
    assert cache.entry("q/model").agentic_ok


@pytest.mark.parametrize("kind", ["chat", "identity", "missing_identity"])
def test_chat_only_or_wrong_identity_never_mints_agentic_proof(tmp_path, kind):
    calls = []
    good = passing(calls)

    def send(route, payload, timeout):
        ex = good(route, payload, timeout)
        if kind == "chat":
            return replace(
                ex, response_body={"choices": [{"message": {"role": "assistant", "content": "OK"}}]}
            )
        return replace(ex, reported_model="" if kind == "missing_identity" else "wrong/model")

    report = screen(tmp_path, calls, transport=send, max_routes=1)
    assert report["passed"] == 0
    assert report["routes"][0]["result"] == ("fail" if kind == "chat" else "identity_mismatch")
    entry = HealthCache(tmp_path / "health.json").entry("alias/strong")
    assert entry is not None and not entry.agentic_ok


def test_current_negative_and_cooldown_routes_are_reprobed(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    cache.record(
        "alias/strong",
        ProbeResult(category="upstream", chat_ok=False, tool_ok=False),
        NOW - timedelta(hours=1),
    )
    cache.record(
        "q/other",
        ProbeResult(category="authentication", chat_ok=False, tool_ok=False),
        NOW - timedelta(hours=1),
    )
    cache.save()
    calls = []
    report = screen(tmp_path, calls, cache=cache, capacities=("free", "subscription"))
    assert {route for route, _ in calls} == {"alias/strong", "q/model"}
    assert all(_row(report, route)["turns_sent"] == 3 for route in ("alias/strong", "q/model"))
    assert all(_row(report, route)["result"] == "pass" for route in ("alias/strong", "q/model"))


def test_newer_negative_during_conversation_wins_and_original_clock_is_kept(tmp_path):
    calls = []
    good = passing(calls)
    path = tmp_path / "health.json"

    def send(route, payload, timeout):
        ex = good(route, payload, timeout)
        if len(calls) == 3:
            other = HealthCache(path)
            other.record(
                route,
                ProbeResult(category="upstream", chat_ok=False, tool_ok=False),
                NOW + timedelta(seconds=1),
            )
            other.record(
                "unrelated/route", ProbeResult(category="ok", chat_ok=True, tool_ok=True), NOW
            )
            other.save()
        return ex

    report = screen(tmp_path, calls, transport=send, max_routes=1)
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert report["passed"] == 0
    entry = HealthCache(path).entry("alias/strong")
    assert entry.category == "upstream" and not entry.agentic_ok
    assert HealthCache(path).entry("unrelated/route").tool_ok


_PROOF_FIELDS = (
    "category",
    "checked_at",
    "chat_ok",
    "tool_ok",
    "healthy",
    "probe_class",
    "agentic_ok",
    "agentic_checked_at",
    "last_success_at",
    "last_failure_at",
)


def _proof(entry: HealthEntry) -> dict[str, object]:
    return {name: getattr(entry, name) for name in _PROOF_FIELDS}


def _superseded_screen(tmp_path, transport, newer, *, turn=3, **screen_kwargs):
    """Screen one route that is recovering from a failure an hour before the probe.

    ``newer`` writes a newer entry for the route from another cache instance while
    the probe's ``turn`` is in flight, so the probe's result is superseded (#1495).
    """
    path = tmp_path / "health.json"
    seed = HealthCache(path)
    seed.record_agentic_failure(
        ["alias/strong"], at=NOW - timedelta(hours=1), source="acceptance_independent_check"
    )
    seed.save()
    calls: list = []
    written: dict[str, HealthEntry] = {}

    def send(route, payload, timeout):
        ex = transport(calls)(route, payload, timeout)
        if route == "alias/strong" and sum(c[0] == route for c in calls) == turn:
            other = HealthCache(path)
            newer(other, route)
            other.save()
            written["entry"] = HealthCache(path).entry(route)
        return ex

    options = dict(transport=send, max_routes=1, cache=HealthCache(path))
    options.update(screen_kwargs)
    report = screen(tmp_path, calls, **options)
    assert report["routes"][0]["route_id"] == "alias/strong"
    return report, HealthCache(path).entry("alias/strong"), written["entry"]


def _newer_chat_pass(cache: HealthCache, route: str) -> None:
    cache.record(
        route, ProbeResult(category="ok", chat_ok=True, tool_ok=False), NOW + timedelta(seconds=1)
    )


def _newer_agentic_failure(cache: HealthCache, route: str) -> None:
    cache.record(
        route,
        ProbeResult(category="agentic_fail", chat_ok=True, tool_ok=False, probe_class="agentic"),
        NOW + timedelta(seconds=1),
    )


def _answers_without_tools(calls):
    def send(route, payload, timeout):
        calls.append((route, payload))
        return ProbeExchange(
            http_status=200,
            ok=True,
            reported_model=route,
            latency_ms=2,
            response_body={"choices": [{"message": {"role": "assistant", "content": "done"}}]},
        )

    return send


def _newer_agentic_pass(cache: HealthCache, route: str) -> None:
    """A qualifying agentic pass after the recorded failure: the streak becomes 1."""
    cache.record(
        route,
        ProbeResult(
            category="ok",
            chat_ok=True,
            tool_ok=True,
            probe_class="agentic",
            agentic_ok=True,
            identity="verified",
        ),
        NOW + timedelta(seconds=1),
    )
    assert cache.entry(route).agentic_recovering
    assert cache.entry(route).agentic_pass_streak == 1


def test_superseded_pass_still_counts_toward_recovery(tmp_path):
    """A pass that started after the failure keeps its recovery credit (#1495)."""
    report, entry, newer = _superseded_screen(tmp_path, passing, _newer_chat_pass)
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert report["passed"] == 0
    assert entry.agentic_recovering
    assert entry.agentic_pass_streak == 1
    assert entry.agentic_failure_at == NOW - timedelta(hours=1)
    assert entry.agentic_failure_source == "acceptance_independent_check"
    assert _proof(entry) == _proof(newer)


def test_superseded_pass_does_not_count_after_a_newer_failure(tmp_path):
    """A newer counted failure moves the failure time past the probe: no credit."""
    report, entry, newer = _superseded_screen(tmp_path, passing, _newer_agentic_failure)
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert entry.agentic_recovering
    assert entry.agentic_pass_streak == 0
    assert entry.agentic_failure_at == NOW + timedelta(seconds=1)
    assert _proof(entry) == _proof(newer)


def test_superseded_failure_restarts_recovery_and_keeps_newer_proof(tmp_path):
    """Every counted agentic failure starts recovery, as on the prove-at-rest path."""

    report, entry, newer = _superseded_screen(tmp_path, _answers_without_tools, _newer_agentic_pass)
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert entry.agentic_recovering
    assert entry.agentic_pass_streak == 0
    # The failure time only moves forward: the probe started at NOW.
    assert entry.agentic_failure_at == NOW
    assert entry.agentic_failure_source == "agentic_probe"
    assert entry.agentic_ok and _proof(entry) == _proof(newer)


def test_superseded_second_pass_completes_recovery(tmp_path):
    """The recovery state under the lock decides: a second qualifying pass clears it."""
    report, entry, newer = _superseded_screen(tmp_path, passing, _newer_agentic_pass)
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert not entry.agentic_recovering
    assert entry.agentic_pass_streak == 0
    assert entry.agentic_failure_at is None
    assert entry.agentic_failure_source is None
    assert _proof(entry) == _proof(newer)


def test_negative_tie_at_the_probe_start_writes_nothing(tmp_path):
    """A negative entry saved at exactly the probe start keeps every field (#1495 D4)."""

    def negative_at_start(cache: HealthCache, route: str) -> None:
        cache.record(route, ProbeResult(category="upstream", chat_ok=False, tool_ok=False), NOW)

    report, entry, newer = _superseded_screen(tmp_path, passing, negative_at_start)
    assert newer.checked_at == NOW
    assert report["routes"][0]["result"] == "skipped_newer_evidence"
    assert entry == newer


def _recovery(entry: HealthEntry) -> tuple[object, ...]:
    return (
        entry.agentic_recovering,
        entry.agentic_pass_streak,
        entry.agentic_failure_at,
        entry.agentic_failure_source,
    )


@pytest.mark.parametrize("reason", sorted(UNTRUSTED_RESPONSE_REASONS))
def test_untrusted_turn_keeps_its_outcome_when_a_newer_write_lands(tmp_path, reason):
    """A cached or other-model turn is not a superseded pass: nothing moves."""

    def untrusted(calls):
        good = passing(calls)

        def send(route, payload, timeout):
            ex = good(route, payload, timeout)
            if sum(c[0] == route for c in calls) == 3:
                return replace(ex, ok=False, error_category=reason)
            return ex

        return send

    report, entry, newer = _superseded_screen(tmp_path, untrusted, _newer_chat_pass)
    assert report["routes"][0]["result"] == reason
    assert entry == newer
    assert _recovery(entry) == (True, 0, NOW - timedelta(hours=1), "acceptance_independent_check")


def test_rate_limited_probe_keeps_its_outcome_when_a_newer_write_lands(tmp_path):
    def limited(calls):
        good = passing(calls)

        def send(route, payload, timeout):
            if sum(c[0] == route for c in calls) == 2:
                calls.append((route, payload))
                return ProbeExchange(http_status=429, ok=False, retry_after_seconds=60)
            return good(route, payload, timeout)

        return send

    report, entry, newer = _superseded_screen(tmp_path, limited, _newer_chat_pass)
    assert report["routes"][0]["result"] == "rate_limited"
    assert entry == newer
    assert _recovery(entry)[:2] == (True, 0)


def test_incomplete_probe_keeps_its_outcome_when_a_newer_write_lands(tmp_path):
    """A conversation cut short by the deadline proves nothing and moves nothing."""
    tick = [0.0]

    def cut_short(calls):
        good = passing(calls)

        def send(route, payload, timeout):
            ex = good(route, payload, timeout)
            tick[0] = 601.0
            return ex

        return send

    report, entry, newer = _superseded_screen(
        tmp_path, cut_short, _newer_chat_pass, turn=1, monotonic=lambda: tick[0]
    )
    assert report["routes"][0]["result"] != "skipped_newer_evidence"
    assert report["passed"] == 0
    assert entry == newer
    assert _recovery(entry)[:2] == (True, 0)


def test_evidence_preserves_authoritative_alias_identity_and_capacity(billing_overlay_subscription):
    # CP2 removed oauth → SUBSCRIPTION; write the operator overlay so the
    # fake "alpha/oauth" connection classifies as subscription.
    billing_overlay_subscription([("alpha", "oauth")])

    from test_identify import payloads

    from verdict.omniroute_evidence import parse_omniroute_evidence

    data = payloads()
    data["providers"]["connections"][0]["authType"] = "oauth"
    evidence = parse_omniroute_evidence(**data, now=NOW)
    assert evidence.route_identities["a/best"] == ("alpha", "best")
    assert evidence.route_identities["alias/best"] == ("alpha", "best")
    assert evidence.route_capacities["a/best"] == "subscription"
    # Contradictory usable connections cannot establish a capacity class.
    other = dict(data["providers"]["connections"][0], id="second", authType="apikey")
    data["providers"]["connections"].append(other)
    live = dict(data["resilience"]["connections"][0], id="second")
    data["resilience"]["connections"].append(live)
    evidence = parse_omniroute_evidence(**data, now=NOW)
    assert evidence.route_capacities["a/best"] == "unknown"


def test_partial_deadline_counts_sent_turn_but_writes_no_proof(tmp_path):
    calls = []
    tick = [0.0]
    good = passing(calls)

    def send(route, payload, timeout):
        ex = good(route, payload, timeout)
        tick[0] = 601.0
        return ex

    report = screen(tmp_path, calls, transport=send, monotonic=lambda: tick[0], max_routes=1)
    assert report["model_requests_sent"] == 1
    assert report["passed"] == 0
    assert report["stopped_reason"] == "wall_cap"
    assert HealthCache(tmp_path / "health.json").entry("alias/strong") is None


@pytest.mark.parametrize("status", [401, 403])
def test_screen_auth_failure_cannot_flush_over_newer_positive(tmp_path, status):
    calls = []
    good = passing(calls)
    path = tmp_path / "health.json"
    newer = NOW + timedelta(minutes=5)

    def send(route, payload, timeout):
        if route == "alias/strong":
            calls.append((route, payload))
            return ProbeExchange(http_status=status, ok=False)
        if route == "q/model":
            other = HealthCache(path)
            other.record(
                "alias/strong",
                ProbeResult(
                    category="ok",
                    chat_ok=True,
                    tool_ok=True,
                    probe_class="agentic",
                    agentic_ok=True,
                    identity="verified",
                ),
                newer,
            )
            other.save()
        return good(route, payload, timeout)

    report = screen(tmp_path, calls, transport=send, max_per_provider=5, max_routes=5)
    entry = HealthCache(path).entry("alias/strong")
    assert entry.agentic_ok and entry.checked_at == newer
    assert report["routes"][0]["result"] == "auth_failed"
    assert next(r for r in report["routes"] if r["route_id"] == "q/model")["result"] == "pass"


@pytest.mark.parametrize("status", [401, 403])
def test_every_screen_route_fails_auth_and_report_matches_cache(tmp_path, status):
    calls = []

    def send(route, payload, timeout):
        calls.append((route, payload))
        return ProbeExchange(http_status=status, ok=False)

    report = screen(tmp_path, calls, transport=send, max_per_provider=5, max_routes=5)
    cache = HealthCache(tmp_path / "health.json")
    attempted = [row for row in report["routes"] if row["turns_sent"]]
    assert attempted
    assert report["passed"] == 0
    assert report["model_requests_sent"] == len(calls) == len(attempted)
    for row in report["routes"]:
        entry = cache.entry(row["route_id"])
        if row["turns_sent"]:
            assert row["result"] == "auth_failed"
            assert entry.category == ("authentication" if status == 401 else "permission")
            assert entry.checked_at == NOW
            assert not entry.agentic_ok and entry.http_status == status
        else:
            assert row["result"].startswith("skipped_")
            assert entry is None


def test_empty_bucket_does_not_prevent_screen_probe(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    assert cache.reserve_bucket("q", NOW, amount=10) is not None
    calls = []
    report = screen(tmp_path, calls, cache=cache, providers=("q",))
    assert [route for route, _ in calls] == ["q/model"] * 3
    assert report["routes"][0]["result"] == "pass"
    assert report["routes"][0]["turns_sent"] == 3


@pytest.mark.parametrize(
    "status,detail,scope,cooled",
    [
        (401, "bad credentials", None, True),
        (403, "account access denied", None, True),
        (403, "model alias/strong is not permitted", "route", False),
    ],
)
def test_screen_auth_keeps_existing_failure_scope_and_pool_cooldown(
    tmp_path, status, detail, scope, cooled
):
    from verdict.prove_at_rest import _cooled_pools

    cache = HealthCache(tmp_path / "health.json")
    calls = []

    def send(route, payload, timeout):
        calls.append((route, payload))
        return ProbeExchange(http_status=status, ok=False, detail=detail)

    report = screen(tmp_path, calls, cache=cache, transport=send, max_routes=1)
    assert report["routes"][0]["result"] == "auth_failed"
    entry = HealthCache(tmp_path / "health.json").entry("alias/strong")
    assert entry.failure_scope == scope
    assert entry.pool == "alias"
    assert ("alias" in _cooled_pools(cache, NOW)) is cooled


def test_strongest_rating_screens_before_lower_rated_free(tmp_path):
    calls = []
    report = screen(tmp_path, calls, capacities=("free", "subscription"))
    checked = [r for r in report["routes"] if r["turns_sent"]]
    assert [r["route_id"] for r in checked] == ["alias/strong", "q/model"]
    assert [r[0] for r in calls] == ["alias/strong"] * 3 + ["q/model"] * 3
    assert report["passed"] == 2


def test_community_screen_joins_exact_routes_and_skips_billing_aliases(tmp_path):
    from verdict.discovery.sources.community import parse_fcm
    from verdict.omniroute_evidence import LiveCandidate

    roster = parse_fcm(
        'export const p = [["org/good", "Good"], ["bad", "Bad"],'
        ' ["metered", "Metered"], ["missing", "Missing"]];'
    )
    ids = ["p/org/good", "p/bad", "alias/bad", "p/metered", "p/not-in-roster"]
    evidence = replace(
        snapshot(),
        proven_by_traffic={},
        inventory_route_ids=frozenset(ids),
        inventory_rows={
            rid: {"owned_by": "p", "capabilities": {"tool_calling": True}} for rid in ids
        },
        route_identities={rid: ("p", rid.partition("/")[2]) for rid in ids},
        live_candidates={rid: LiveCandidate(rid, "p", ("connection",), True) for rid in ids},
        route_capacities={rid: "metered" if rid == "p/metered" else "unknown" for rid in ids},
    )
    cache = HealthCache(tmp_path / "health.json")
    cache.record(
        "alias/bad",
        ProbeResult(chat_ok=False, tool_ok=False, category=CATEGORY_PAYMENT, http_status=402),
        NOW - timedelta(hours=1),
    )
    cache.save()
    calls = []
    report = identify.screen_models(
        evidence,
        metadata=None,
        cache=cache,
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=10,
        max_routes=10,
        capacities=("free", "unknown"),
        clock=lambda: NOW,
        roster=roster,
    )
    assert {rid for rid, _ in calls} == {"p/org/good"}
    assert {r["model_id"]: r["result"] for r in report["roster"]} == {
        "p/bad": "skipped_billing_refusal",
        "p/metered": "skipped_capacity",
        "p/missing": "model_not_registered",
        "p/org/good": "pass",
    }
    assert (
        next(r for r in report["routes"] if r["route_id"] == "p/org/good")["capacity"] == "unknown"
    )


def test_roster_screen_checks_unknown_capacity_and_expired_refusals_by_default(tmp_path):
    """Catches unknown-capacity routes, or refusals past their window, never being screened."""
    from verdict.discovery.sources.community import parse_fcm
    from verdict.omniroute_evidence import LiveCandidate

    roster = parse_fcm('export const p = [["unknown", "Unknown"], ["was-refused", "Refused"]];')
    ids = ["p/unknown", "p/was-refused"]
    evidence = replace(
        snapshot(),
        proven_by_traffic={},
        inventory_route_ids=frozenset(ids),
        inventory_rows={
            rid: {"owned_by": "p", "capabilities": {"tool_calling": True}} for rid in ids
        },
        route_identities={rid: ("p", rid.partition("/")[2]) for rid in ids},
        live_candidates={rid: LiveCandidate(rid, "p", ("connection",), True) for rid in ids},
        route_capacities=dict.fromkeys(ids, "unknown"),
    )
    cache = HealthCache(tmp_path / "health.json")
    refusal = ProbeResult(chat_ok=False, tool_ok=False, category=CATEGORY_PAYMENT, http_status=402)
    cache.record("p/was-refused", refusal, NOW - timedelta(days=3))
    cache.save()
    calls = []
    report = identify.screen_models(
        evidence,
        metadata=None,
        cache=cache,
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=10,
        max_routes=10,
        clock=lambda: NOW,
        roster=roster,
    )
    assert {rid for rid, _ in calls} == set(ids)
    assert report["roster_counts"] == {"pass": 2}


def test_roster_counts_a_keyless_inventory_provider_as_configured():
    """Catches a keyless provider's unregistered models reported as an unconfigured provider."""
    from verdict.discovery.sources.community import parse_fcm

    roster = parse_fcm(
        'export const keyless = [["served", "Served"], ["missing", "Missing"]];'
        '\nexport const absent = [["other", "Other"]];'
    )
    evidence = replace(
        snapshot(),
        usable_providers=frozenset(),
        proven_by_traffic={},
        inventory_route_ids=frozenset({"keyless/served"}),
        inventory_rows={"keyless/served": {"owned_by": "keyless"}},
        route_identities={},
    )
    report = identify._roster_report(identify._roster_routes(roster, evidence), [], evidence)
    assert {r["model_id"]: r["result"] for r in report["roster"]} == {
        "keyless/served": "not_reachable",
        "keyless/missing": "model_not_registered",
        "absent/other": "not_configured",
    }
    assert report["roster_coverage"]["configured_provider_matches"] == 2


def test_assumed_free_screen_records_capacity_evidence(tmp_path):
    evidence = replace(
        snapshot(),
        route_capacities={"p/weak": "free"},
        route_capacity_evidence={"p/weak": "assumed_free_no_paid_evidence"},
    )
    cache = HealthCache(tmp_path / "health.json")
    report = identify.screen_models(
        evidence,
        metadata=ratings(),
        cache=cache,
        transport=passing([]),
        allow_live_probe=True,
        max_per_provider=1,
        max_routes=1,
        capacities=("free",),
        clock=lambda: NOW,
    )
    row = next(r for r in report["routes"] if r["route_id"] == "p/weak")
    assert row["result"] == "pass"
    assert row["capacity_evidence"] == "assumed_free_no_paid_evidence"
    assert cache.entry("p/weak").capacity_evidence == "assumed_free_no_paid_evidence"


def tiered_snapshot():
    """Free routes with known tier 1, tier 3 and unknown tier, all strongest-rated."""
    ids = ["p/claude-sonnet-4.5", "p/gemma-4-26b-a4b-it", "q/zzqx-blob"]
    rows = {
        r: {"id": r, "capabilities": {"tool_calling": True}, "context_length": 200_000} for r in ids
    }
    return OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"p", "q"}),
        proven_by_traffic={
            r: TrafficEvidence(r, r.split("/", 1)[0], "healthy", 2, 2, NOW) for r in ids
        },
        cooled_models=frozenset(),
        source_errors=(),
        route_identities={r: (r.split("/", 1)[0], r.split("/", 1)[1]) for r in ids},
        route_capacities=dict.fromkeys(ids, "free"),
        inventory_rows=rows,
    )


def test_tier_cap_never_probes_insufficient_or_unknown_tier(tmp_path):
    """Catches the cert preflight spending its cap on routes the planner rejects."""
    calls = []
    report = identify.screen_models(
        tiered_snapshot(),
        metadata=None,
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=1,
        clock=lambda: NOW,
        capacities=("free",),
        max_capability_tier=2,
    )
    assert {r[0] for r in calls} == {"p/claude-sonnet-4.5"}
    by_id = {r["route_id"]: r for r in report["routes"]}
    assert by_id["p/gemma-4-26b-a4b-it"]["result"] == "skipped_capability_tier"
    # Unknown-tier routes with no band membership get skipped_unknown_tier (fix
    # for #1284 narrowed by ADR-051): metadata=None → empty band → q/zzqx-blob
    # is filtered before consuming a cap slot.
    assert by_id["q/zzqx-blob"]["result"] == "skipped_unknown_tier"
    assert by_id["p/claude-sonnet-4.5"]["capability_tier"] == 1
    assert by_id["p/claude-sonnet-4.5"]["supports_tools"] is True
    assert by_id["p/claude-sonnet-4.5"]["context_window"] == 200_000
    # Only the probed route consumed the cap; tier-filtered routes did not.
    assert report["routes_checked"] == report["passed"] == 1
    # stopped_reason is complete: the skipped routes were filtered, not capped.
    assert report["stopped_reason"] == "complete"


def test_without_tier_cap_screen_order_and_membership_are_unchanged(tmp_path):
    """Catches the tier filter leaking into screens that did not ask for it."""
    calls = []
    report = identify.screen_models(
        tiered_snapshot(),
        metadata=None,
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=3,
        clock=lambda: NOW,
        capacities=("free",),
    )
    assert report["routes_checked"] == 3
    assert not any(r["result"].startswith("skipped_") for r in report["routes"])


def test_tier_cap_outside_known_tiers_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="max_capability_tier"):
        screen(tmp_path, [], max_capability_tier=4)


def inventory_snapshot(specs):
    """Free routes from ``(route_id, tier, context_window, tools)``; ``None`` leaves a fact unknown."""
    rows = {}
    for route_id, tier, context, tools in specs:
        row = {"id": route_id}
        if tier is not None:
            row["capability_tier"] = tier
        if context is not None:
            row["context_length"] = context
        if tools is not None:
            row["capabilities"] = {"tool_calling": tools}
        rows[route_id] = row
    ids = list(rows)
    prefixes = frozenset(r.split("/", 1)[0] for r in ids)
    return OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=prefixes,
        proven_by_traffic={
            r: TrafficEvidence(r, r.split("/", 1)[0], "healthy", 2, 2, NOW) for r in ids
        },
        cooled_models=frozenset(),
        source_errors=(),
        route_identities={r: (r.split("/", 1)[0], r.split("/", 1)[1]) for r in ids},
        route_capacities=dict.fromkeys(ids, "free"),
        inventory_rows=rows,
    )


def screen_inventory(tmp_path, calls, specs, **kwargs):
    options = dict(
        metadata=None,
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=8,
        clock=lambda: NOW,
        capacities=("free",),
    )
    options.update(kwargs)
    return identify.screen_models(inventory_snapshot(specs), **options)


def probed(calls):
    """Route ids in first-probe order."""
    return list(dict.fromkeys(route for route, _ in calls))


# Two aliased pools (google-antigravity, openrouter-free), routes below and
# without the planner floor, and more candidates than the caps admit.
GOLDEN_INVENTORY = [
    ("agy/alpha", 1, 200_000, True),
    ("antigravity/beta", 1, 200_000, True),
    ("cerebras/zeta", 2, 131_072, True),
    ("cf/small-context", 2, 24_000, True),
    ("cf/unknown-context", 2, None, True),
    ("groq/tools-unknown", 1, 200_000, None),
    ("groq/tools-false", 1, 200_000, False),
    ("kc/gamma:free", 2, 131_072, True),
    ("nvidia/epsilon", 1, 128_000, True),
    ("openrouter/delta:free", 2, 131_072, True),
    ("zz/unknown-tier", None, 200_000, True),
]
GOLDEN_PATH = (
    Path(__file__).parent / "fixtures" / "identify_screen" / "no_new_flags_main_59cfc45d.json"
)
PLANNER_FLOOR = dict(max_capability_tier=2, min_context_tokens=100_000, require_tools=True)


def results(report):
    return {row["route_id"]: row["result"] for row in report["routes"]}


def test_route_below_context_floor_is_never_probed_and_takes_no_slot(tmp_path):
    """Catches #1151: cap slots spent on routes below the caller's context floor."""
    calls = []
    report = screen_inventory(
        tmp_path,
        calls,
        [
            ("cf/context-24k", 2, 24_000, True),
            ("cf/context-80k", 2, 80_000, True),
            ("groq/context-200k", 1, 200_000, True),
        ],
        max_routes=1,
        min_context_tokens=100_000,
    )
    assert probed(calls) == ["groq/context-200k"]
    assert results(report) == {
        "cf/context-24k": "skipped_task_floor",
        "cf/context-80k": "skipped_task_floor",
        "groq/context-200k": "pass",
    }
    assert report["routes_checked"] == report["passed"] == 1
    assert report["stopped_reason"] == "complete"


def test_unknown_context_and_unknown_tools_are_below_the_floor(tmp_path):
    """Catches an unknown fact being treated as meeting the floor."""
    specs = [
        ("a/context-unknown", 1, None, True),
        ("b/tools-unknown", 1, 200_000, None),
        ("c/tools-false", 1, 200_000, False),
        ("d/meets-floor", 1, 200_000, True),
    ]
    calls = []
    report = screen_inventory(
        tmp_path / "both", calls, specs, min_context_tokens=100_000, require_tools=True
    )
    assert probed(calls) == ["d/meets-floor"]
    assert results(report) == {
        "a/context-unknown": "skipped_task_floor",
        "b/tools-unknown": "skipped_task_floor",
        "c/tools-false": "skipped_task_floor",
        "d/meets-floor": "pass",
    }
    # The context half of the floor applies only when asked for. The tools half is
    # now also the default: a route whose catalog row does not declare tool support
    # is never probed (``skipped_no_tools``, #1395); ``require_tools`` keeps its own
    # reason, ``skipped_task_floor``, for the same routes.
    calls = []
    screen_inventory(tmp_path / "tools", calls, specs, require_tools=True)
    assert probed(calls) == ["a/context-unknown", "d/meets-floor"]
    calls = []
    context_only = screen_inventory(tmp_path / "context", calls, specs, min_context_tokens=100_000)
    assert probed(calls) == ["d/meets-floor"]
    assert results(context_only) == {
        "a/context-unknown": "skipped_task_floor",
        "b/tools-unknown": "skipped_no_tools",
        "c/tools-false": "skipped_no_tools",
        "d/meets-floor": "pass",
    }


@pytest.mark.parametrize(
    "first,second,pool",
    [
        ("agy/alpha", "antigravity/beta", "google-antigravity"),
        ("kc/alpha:free", "openrouter/beta:free", "openrouter-free"),
    ],
)
def test_pool_cap_counts_aliased_prefixes_as_one_pool(tmp_path, first, second, pool):
    """Catches two probes landing in one quota pool while another pool goes unproven."""
    calls = []
    report = screen_inventory(
        tmp_path,
        calls,
        [(first, 1, 200_000, True), (second, 1, 200_000, True), ("zz/other", 1, 200_000, True)],
        max_routes=2,
        max_per_pool=1,
    )
    assert probed(calls) == [first, "zz/other"]
    assert results(report) == {first: "pass", second: "skipped_pool_cap", "zz/other": "pass"}
    assert {r["route_id"]: r["backend_pool"] for r in report["routes"]} == {
        first: pool,
        second: pool,
        "zz/other": "zz",
    }
    assert report["routes_checked"] == 2
    assert report["stopped_reason"] == "pool_cap"


def test_pool_cap_covers_every_pool_before_any_pool_gets_a_second_probe(tmp_path):
    """Catches the total cap being spent inside the first pools in rating order."""
    specs = [
        ("a/one", 1, 200_000, True),
        ("a/two", 1, 200_000, True),
        ("b/one", 1, 200_000, True),
        ("b/two", 1, 200_000, True),
        ("c/one", 1, 200_000, True),
    ]
    calls = []
    report = screen_inventory(tmp_path / "three", calls, specs, max_routes=3, max_per_pool=2)
    assert probed(calls) == ["a/one", "b/one", "c/one"]
    assert report["stopped_reason"] == "route_cap"
    # Rows keep the screen's own order whatever order the probes ran in.
    assert [r["route_id"] for r in report["routes"]] == [s[0] for s in specs]
    calls = []
    screen_inventory(tmp_path / "five", calls, specs, max_routes=5, max_per_pool=2)
    assert probed(calls) == ["a/one", "b/one", "c/one", "a/two", "b/two"]


def test_skipped_route_takes_no_pool_slot(tmp_path):
    """Catches a floor skip using up its pool's first-round probe."""
    calls = []
    report = screen_inventory(
        tmp_path,
        calls,
        [
            ("a/one", 1, 200_000, True),
            ("a/two", 1, 200_000, True),
            ("b/context-24k", 1, 24_000, True),
            ("b/two", 1, 200_000, True),
        ],
        max_routes=3,
        max_per_pool=2,
        min_context_tokens=100_000,
    )
    assert probed(calls) == ["a/one", "b/two", "a/two"]
    assert results(report)["b/context-24k"] == "skipped_task_floor"


def test_without_new_options_the_screen_matches_main(tmp_path):
    """Catches the floor or the pool cap leaking into screens that did not ask for them.

    The golden file is this screen's JSON as produced by main at 59cfc45d, changed
    only where #1395 changes the default screen: the two groq routes whose catalog
    row does not declare tool support are ``skipped_no_tools`` and take no slot, and
    the report carries ``provider_record``, and changed only where #1466 adds the row
    field ``recovering`` and the report count ``recovering_not_reached``.
    """
    calls = []
    report = screen_inventory(tmp_path, calls, GOLDEN_INVENTORY, max_per_provider=1, max_routes=4)
    assert json.dumps(report, sort_keys=True, indent=1, default=str) + "\n" == (
        GOLDEN_PATH.read_text()
    )
    assert probed(calls) == ["agy/alpha", "antigravity/beta", "cerebras/zeta", "cf/small-context"]


def test_new_options_only_remove_routes_from_the_probed_set(tmp_path):
    """Catches an option adding a candidate or probing a route the plain screen would not."""
    plain_calls, calls = [], []
    plain = screen_inventory(tmp_path / "plain", plain_calls, GOLDEN_INVENTORY, max_routes=99)
    report = screen_inventory(
        tmp_path / "floor", calls, GOLDEN_INVENTORY, max_routes=99, max_per_pool=1, **PLANNER_FLOOR
    )
    assert [r["route_id"] for r in report["routes"]] == [r["route_id"] for r in plain["routes"]]
    # zz/unknown-tier has no band membership (metadata=None → empty band) so it
    # receives skipped_unknown_tier and is never probed (ADR-051 narrowing).
    assert probed(calls) == ["agy/alpha", "cerebras/zeta", "kc/gamma:free", "nvidia/epsilon"]
    assert set(probed(calls)) < set(probed(plain_calls))
    assert results(report) == {
        "agy/alpha": "pass",
        "antigravity/beta": "skipped_pool_cap",
        "cerebras/zeta": "pass",
        "cf/small-context": "skipped_task_floor",
        "cf/unknown-context": "skipped_task_floor",
        "groq/tools-false": "skipped_task_floor",
        "groq/tools-unknown": "skipped_task_floor",
        "kc/gamma:free": "pass",
        "nvidia/epsilon": "pass",
        "openrouter/delta:free": "skipped_pool_cap",
        "zz/unknown-tier": "skipped_unknown_tier",
    }


@pytest.mark.parametrize("option", [{"max_per_pool": 0}, {"min_context_tokens": 0}])
def test_non_positive_floor_or_pool_cap_is_rejected(tmp_path, option):
    """Catches a zero cap or floor being read as 'not set'."""
    calls = []
    with pytest.raises(ValueError, match="invalid_" + next(iter(option))):
        screen(tmp_path, calls, **option)
    assert calls == []


@pytest.mark.parametrize(
    "option", [{"max_per_pool": 1}, {"min_context_tokens": 100_000}, {"require_tools": True}]
)
def test_floor_and_pool_cap_require_screen_mode(option):
    """Catches a passive report silently ignoring a screen-only option."""
    with pytest.raises(ValueError, match="requires --screen"):
        identify.identify_report(**option)


def _refusing(calls, refusals):
    """Pass every route except those in ``refusals``, which return their exchange."""
    good = passing(calls)

    def send(route, payload, timeout):
        if route in refusals:
            calls.append((route, payload))
            return refusals[route]
        return good(route, payload, timeout)

    return send


INBAND_CREDIT = {
    "usage": {"prompt_tokens": 10, "completion_tokens": 0},
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": "Insufficient credits. Please add credits to your account to continue.",
            }
        }
    ],
}


@pytest.mark.parametrize(
    "refusal",
    [
        ProbeExchange(http_status=401, ok=False, detail="bad credentials"),
        ProbeExchange(http_status=402, ok=False, detail="payment required"),
    ],
    ids=["auth_401", "payment_402"],
)
def test_pool_seen_refusing_takes_no_more_cap_slots(tmp_path, refusal):
    """Catches cert-fix10: slots spent on pools that already refused auth or payment.

    The refusing pool's second route is skipped without a probe and the cap
    reaches a later good pool instead.
    In-band credit refusals are route-scoped (failure_scope="route") and do not
    mark the pool; they are covered by test_route_scoped_402_does_not_skip_its_pool.
    """
    from verdict.prove_at_rest import is_inband_billing_refusal

    assert is_inband_billing_refusal(INBAND_CREDIT)
    calls = []
    specs = [
        ("bad/one", 1, 200_000, True),
        ("bad/two", 1, 200_000, True),
        ("good/one", 1, 200_000, True),
    ]
    report = screen_inventory(
        tmp_path,
        calls,
        specs,
        transport=_refusing(calls, {"bad/one": refusal, "bad/two": refusal}),
        max_routes=2,
        max_per_pool=2,
    )
    assert probed(calls) == ["bad/one", "good/one"]
    assert results(report)["bad/two"] == "skipped_pool_refused"
    assert results(report)["good/one"] == "pass"
    assert report["routes_checked"] == 2


def test_route_scoped_403_does_not_skip_its_pool(tmp_path):
    """Catches one model's 403 being read as the whole pool refusing."""
    calls = []
    refusal = ProbeExchange(http_status=403, ok=False, detail="model bad/one is not permitted")
    report = screen_inventory(
        tmp_path,
        calls,
        [("bad/one", 1, 200_000, True), ("bad/two", 1, 200_000, True)],
        transport=_refusing(calls, {"bad/one": refusal}),
        max_routes=2,
        max_per_pool=2,
    )
    assert probed(calls) == ["bad/one", "bad/two"]
    assert results(report)["bad/two"] == "pass"


def test_named_http_402_does_not_skip_its_sibling(tmp_path):
    calls = []
    refusal = ProbeExchange(http_status=402, ok=False, detail="model bad/one requires credits")
    report = screen_inventory(
        tmp_path,
        calls,
        [("bad/one", 1, 200_000, True), ("bad/two", 1, 200_000, True)],
        transport=_refusing(calls, {"bad/one": refusal}),
        max_routes=2,
        max_per_pool=2,
    )
    assert probed(calls) == ["bad/one", "bad/two"]
    assert results(report)["bad/two"] == "pass"
    entry = HealthCache(tmp_path / "health.json").entry("bad/one")
    assert entry is not None and entry.failure_scope == "route"
    assert entry.capacity_evidence == "billing_402_metered"


def test_route_scoped_402_does_not_skip_its_pool(tmp_path):
    """Route-scoped 402 (in-band credit refusal) must not mark the pool.

    Catches OCR finding on PR #1172: a paid model's in-band payment refusal was
    recorded with failure_scope='route' but _account_refusal() ignored that scope
    and blocked free siblings in the same pool. Payment refusals must respect
    failure_scope the same way auth refusals do.
    """
    calls = []
    # _inband_refusal_exchange → ProbeExchange(http_status=200, CATEGORY_PAYMENT)
    # The prober records this with failure_scope="route" (route's own pricing).
    refusal = _inband_refusal_exchange(2, "bad/one")
    report = screen_inventory(
        tmp_path,
        calls,
        [("bad/one", 1, 200_000, True), ("bad/two", 1, 200_000, True)],
        transport=_refusing(calls, {"bad/one": refusal}),
        max_routes=2,
        max_per_pool=2,
    )
    assert probed(calls) == ["bad/one", "bad/two"]
    assert results(report)["bad/two"] == "pass"


@pytest.mark.parametrize(
    "failure_scope,expected",
    [
        ("route", False),  # route-scoped: free sibling in the same pool is not blocked
        (None, True),  # unscoped: pool is marked refusing (account-wide payment failure)
        ("pool", True),  # pool-scoped: pool is marked refusing
        ("account", True),  # account-scoped: pool is marked refusing
    ],
)
def test_account_refusal_payment_honours_failure_scope(failure_scope, expected):
    """_account_refusal() respects failure_scope for payment the same way it does for auth."""
    entry = HealthEntry(
        route_id="bad/one",
        category=CATEGORY_PAYMENT,
        checked_at=NOW,
        until=NOW,
        consecutive_failures=1,
        chat_ok=False,
        tool_ok=False,
        http_status=402,
        failure_scope=failure_scope,
    )
    row: dict[str, object] = {"turns_sent": 1}
    assert identify._account_refusal(row, entry) == expected


def test_rescreen_requests_are_consumed_after_probe_without_priority(
    tmp_path: object, monkeypatch
) -> None:
    """A pending rescreen request is consumed, while fresh routes are probed normally."""
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong", "q/model"])
    cache = HealthCache(tmp_path / "health.json", clock=lambda: NOW)  # type: ignore[operator]
    # Both subscription routes have fresh agentic proof (1 hour old — well within 24-h TTL).
    for route in ("alias/strong", "q/model"):
        cache.record(
            route,
            ProbeResult(
                category="ok",
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
                identity="verified",
            ),
            NOW - timedelta(hours=1),
        )
    cache.save()
    # Only alias/strong has a pending rescreen request.
    cache.request_rescreen(["alias/strong"], now=NOW)

    calls: list[object] = []
    report = screen(tmp_path, calls, cache=cache)  # type: ignore[arg-type]

    routes_by_id = {r["route_id"]: r for r in report["routes"]}

    # alias/strong: fresh proof + rescreen request → must be probed, not skipped_fresh.
    alias_row = routes_by_id["alias/strong"]
    assert alias_row["result"] not in {"skipped_fresh", "skipped_negative"}, (
        f"alias/strong has a rescreen request and should be probed; got {alias_row['result']!r}"
    )
    assert alias_row["turns_sent"] == 3, "full 3-turn agentic probe must run"

    # Fresh proof no longer suppresses any admitted screen candidate.
    q_row = routes_by_id.get("q/model")
    assert q_row is not None
    assert q_row["result"] == "pass"
    assert q_row["turns_sent"] == 3

    # The hint must be consumed after the probe sends its first turn.
    reloaded = HealthCache(tmp_path / "health.json", clock=lambda: NOW)  # type: ignore[operator]
    assert "alias/strong" not in reloaded.rescreen_requests()


def _seed_rescreen_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HealthCache:
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong", "q/model"])
    cache = HealthCache(tmp_path / "health.json", clock=lambda: NOW)
    for route in ("alias/strong", "q/model"):
        cache.record(
            route,
            ProbeResult(
                category="ok",
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
                identity="verified",
            ),
            NOW - timedelta(hours=1),
        )
    cache.save()
    cache.request_rescreen(["alias/strong"], now=NOW)
    return cache


def test_screen_models_retries_transient_lock_timeout_on_complete_rescreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _seed_rescreen_case(tmp_path, monkeypatch)
    real_complete = cache.complete_rescreen
    attempts = 0

    def flaky_complete(route_id: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise HealthCacheLockTimeoutError("health cache lock timed out")
        real_complete(route_id)

    monkeypatch.setattr(cache, "complete_rescreen", flaky_complete)
    sleeps: list[float] = []
    calls: list[object] = []
    now_mono = 100.0

    report = screen(
        tmp_path,
        calls,
        cache=cache,
        monotonic=lambda: now_mono,
        sleep=sleeps.append,
        max_wall_seconds=60.0,
    )

    rows = {r["route_id"]: r for r in report["routes"]}
    assert attempts == 2
    assert sleeps == [0.25]
    assert report["stopped_reason"] == "complete"
    assert "rescreen_clear_deferred" not in rows["alias/strong"]
    reloaded = HealthCache(tmp_path / "health.json", clock=lambda: NOW)
    assert "alias/strong" not in reloaded.rescreen_requests()


def test_screen_models_persists_record_and_report_when_rescreen_clear_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verdict.screen_record import RECORD_FILE

    cache = _seed_rescreen_case(tmp_path, monkeypatch)
    attempts = 0

    def always_timeout(route_id: str) -> None:
        nonlocal attempts
        attempts += 1
        raise HealthCacheLockTimeoutError("health cache lock timed out")

    monkeypatch.setattr(cache, "complete_rescreen", always_timeout)
    sleeps: list[float] = []
    calls: list[object] = []
    now_mono = 100.0

    report = screen(
        tmp_path,
        calls,
        cache=cache,
        monotonic=lambda: now_mono,
        sleep=sleeps.append,
        max_wall_seconds=60.0,
    )

    rows = {r["route_id"]: r for r in report["routes"]}
    assert attempts == 3
    assert sleeps == [0.25, 0.5]
    assert report["stopped_reason"] == "complete"
    assert report["routes_checked"] == 2
    assert rows["alias/strong"]["rescreen_clear_deferred"] == "lock_timeout"
    assert rows["q/model"]["result"] == "pass"
    assert "lock_timeout" in capsys.readouterr().err
    record_payload = json.loads((tmp_path / RECORD_FILE).read_text())
    assert "alias/strong" in json.dumps(record_payload)
    reloaded = HealthCache(tmp_path / "health.json", clock=lambda: NOW)
    assert "alias/strong" in reloaded.rescreen_requests()


def test_screen_models_stops_with_wall_cap_when_rescreen_clear_hits_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.screen_record import RECORD_FILE

    cache = _seed_rescreen_case(tmp_path, monkeypatch)
    now_mono = 100.0

    def expire_and_timeout(route_id: str) -> None:
        nonlocal now_mono
        now_mono = 200.0
        raise HealthCacheLockTimeoutError("health cache lock timed out")

    monkeypatch.setattr(cache, "complete_rescreen", expire_and_timeout)
    sleeps: list[float] = []
    calls: list[object] = []

    report = screen(
        tmp_path,
        calls,
        cache=cache,
        monotonic=lambda: now_mono,
        sleep=sleeps.append,
        max_wall_seconds=10.0,
    )

    rows = {r["route_id"]: r for r in report["routes"]}
    assert sleeps == []
    assert report["stopped_reason"] == "wall_cap"
    assert rows["alias/strong"]["rescreen_clear_deferred"] == "lock_timeout"
    assert "q/model" not in rows
    record_payload = json.loads((tmp_path / RECORD_FILE).read_text())
    assert "alias/strong" in json.dumps(record_payload)
    reloaded = HealthCache(tmp_path / "health.json", clock=lambda: NOW)
    assert "alias/strong" in reloaded.rescreen_requests()


# ---------------------------------------------------------------------------
# Issue #1284: subscription frontier routes + tier filter + provider namespace
# ---------------------------------------------------------------------------


def _band_evidence(route_id: str) -> OmniRouteEvidence:
    """Evidence where route_id is in inventory_route_ids but not proven_by_traffic.

    The route has no capability_tier in its inventory row (tier is None).
    """
    prefix = route_id.split("/", 1)[0]
    return OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({prefix}),
        proven_by_traffic={},
        cooled_models=frozenset(),
        source_errors=(),
        route_capacities={route_id: "subscription"},
        inventory_route_ids=frozenset({route_id}),
        inventory_rows={
            route_id: {
                "id": route_id,
                "context_length": 200_000,
                "capabilities": {"tool_calling": True},
                # no capability_tier → tier is None
            }
        },
    )


def _intelligence_snapshot(route_id: str, *, stale: bool = False) -> MetadataSnapshot:
    """MetadataSnapshot with a fresh (or stale) aa_intelligence score for route_id."""
    hours_before = 24 if stale else 3
    fetched_at = (NOW - timedelta(hours=hours_before)).strftime("%Y-%m-%dT%H:%M:%SZ")
    prov = ProvenancedField(
        value=0.95, provenance=FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=fetched_at)
    )
    record = ModelMetadataRecord(
        id=route_id, omniroute_ids=(route_id,), scores=SoftScores(aa_intelligence=prov)
    )
    return MetadataSnapshot(
        schema_version="1", refreshed_at=fetched_at, sources={}, records=(record,)
    )


def test_unknown_tier_in_band_passes_tier_filter(tmp_path: Path) -> None:
    """A no-tier route in the planner band passes the max_capability_tier filter.

    Issue #1284 narrowed: unknown-tier routes pass only when their stripped
    model key is in the ADR-051 fallback band per fresh aa_intelligence ratings.
    With a fresh score, the route is in the band and must reach the probe stage.
    The route id uses a prefix unknown to the classifier so tier stays None.
    """
    rid = "zz/frontier-test-model"
    calls: list[object] = []
    report = identify.screen_models(
        _band_evidence(rid),
        metadata=_intelligence_snapshot(rid),
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=2,
        clock=lambda: NOW,
        capacities=("subscription",),
        max_capability_tier=1,
    )
    rows = {r["route_id"]: r for r in report["routes"]}
    assert rid in rows
    assert rows[rid]["result"] != "skipped_unknown_tier", (
        "Route in planner band must not be filtered by max_capability_tier"
    )
    assert calls != [], "Route in band must be probed"


def test_unknown_tier_with_stale_ratings_is_filtered(tmp_path: Path) -> None:
    """A no-tier route with stale aa_intelligence ratings gets skipped_unknown_tier.

    The planner band is computed only from fresh ratings (within 12 hours of now).
    A route whose only rating is older than 12 hours falls out of the band and is
    filtered with skipped_unknown_tier; it must not be probed.
    The route id uses a prefix unknown to the classifier so tier stays None.
    """
    rid = "zz/frontier-test-model"
    calls: list[object] = []
    report = identify.screen_models(
        _band_evidence(rid),
        metadata=_intelligence_snapshot(rid, stale=True),
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=2,
        clock=lambda: NOW,
        capacities=("subscription",),
        max_capability_tier=1,
    )
    rows = {r["route_id"]: r for r in report["routes"]}
    assert rid in rows
    assert rows[rid]["result"] == "skipped_unknown_tier", (
        "Route with stale ratings must be filtered (not in band)"
    )
    assert calls == [], "Stale-rated route must not be probed"


def test_screen_uses_live_candidate_provider_for_provider_filter(tmp_path: Path) -> None:
    """Extra-ratings provider name uses live_candidates.provider, not route_identities.

    When owned_by ('cc') differs from the connection provider ('cursor'), the
    --provider filter must use the connection namespace so the route is not dropped.
    """
    rid = "cursor/sonnet-4"
    ev = replace(
        snapshot(),
        usable_providers=frozenset({"p", "q", "cursor"}),
        route_identities={
            **{
                r: ("q" if r.startswith("q/") else "p", r.split("/", 1)[1])
                for r in ["p/weak", "p/strong", "q/model", "alias/strong"]
            },
            rid: ("cc", "sonnet-4"),  # mismatched: owned_by is 'cc', connection is 'cursor'
        },
        inventory_route_ids=frozenset({rid}),
        live_candidates={
            rid: LiveCandidate(
                route_id=rid,
                provider="cursor",  # connection/live_candidates uses 'cursor'
                connection_ids=("conn1",),
                reachable=True,
            )
        },
        route_capacities={
            **{r: "subscription" for r in ["p/weak", "p/strong", "q/model", "alias/strong"]},
            rid: "subscription",
        },
    )
    calls: list[object] = []
    cache = HealthCache(tmp_path / "health.json")  # type: ignore[operator]
    report = identify.screen_models(
        ev,
        metadata=ratings(),
        cache=cache,
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=1,
        clock=lambda: NOW,
        capacities=("subscription",),
        providers=("cursor",),  # filter uses live_candidates.provider, not owned_by
    )
    rows = {r["route_id"]: r for r in report["routes"]}
    assert rid in rows, f"Route must appear in screen report; got: {report['routes']}"
    assert rows[rid]["result"] != "skipped_provider_filter", (
        "Route must not be filtered: live_candidates.provider='cursor' matches --provider cursor"
    )


def test_screen_includes_subscription_frontier_route_not_in_live_candidates(tmp_path: Path) -> None:
    """Subscription frontier routes in inventory but not live_candidates are screened.

    The route's owned_by ('anthropic') differs from the route prefix ('cc') which
    is the namespace usable_providers uses.  The fix must use the prefix.
    """
    rid = "cc/claude-opus-5-5"
    ev = OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"cc"}),
        proven_by_traffic={},
        cooled_models=frozenset(),
        source_errors=(),
        route_identities={rid: ("anthropic", "claude-opus-5-5")},  # owned_by ≠ prefix
        route_capacities={rid: "subscription"},
        inventory_route_ids=frozenset({rid}),
        # live_candidates is empty: not in auto-combo pool
    )
    calls: list[object] = []
    cache = HealthCache(tmp_path / "health.json")  # type: ignore[operator]
    report = identify.screen_models(
        ev,
        metadata=ratings(),
        cache=cache,
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=2,
        clock=lambda: NOW,
        capacities=("subscription",),
    )
    rows = {r["route_id"]: r for r in report["routes"]}
    assert rid in rows, (
        f"Subscription frontier route must appear when its provider is usable; "
        f"got: {report['routes']}"
    )


def test_screen_opaque_inventory_route_never_screened(tmp_path: Path) -> None:
    """Opaque routes (auto/*, combo/*) in inventory must never appear in the screen."""
    opaque_rid = "auto/best"
    ev = OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"auto"}),
        proven_by_traffic={},
        cooled_models=frozenset(),
        source_errors=(),
        route_identities={opaque_rid: ("auto", "best")},
        route_capacities={opaque_rid: "subscription"},
        inventory_route_ids=frozenset({opaque_rid}),
    )
    calls: list[object] = []
    cache = HealthCache(tmp_path / "health.json")  # type: ignore[operator]
    report = identify.screen_models(
        ev,
        metadata=ratings(),
        cache=cache,
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=2,
        max_routes=2,
        clock=lambda: NOW,
        capacities=("subscription",),
    )
    rows = {r["route_id"]: r for r in report["routes"]}
    assert opaque_rid not in rows, "Opaque route must never appear in screen report"
    assert calls == [], "No requests must be sent for opaque routes"


# ---------------------------------------------------------------------------
# Issue #1316: the inventory-only path applies the roster path's exclusions
# ---------------------------------------------------------------------------

_CHAT_ROW = {"type": "chat", "context_length": 200_000, "capabilities": {"tool_calling": True}}


def _inventory_only_evidence(
    rows: dict[str, dict[str, object]],
    *,
    cooled: frozenset[str] = frozenset(),
    live: frozenset[str] = frozenset(),
) -> OmniRouteEvidence:
    """Routes that are in the inventory with no traffic proof, on one usable provider.

    ``live`` routes are also in the auto-combo pool (reachable); the others are
    subscription-style routes that only the inventory lists.
    """
    ids = frozenset(rows)
    return OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"cc"}),
        proven_by_traffic={},
        cooled_models=cooled,
        source_errors=(),
        route_identities={r: ("anthropic", r.split("/", 1)[1]) for r in ids},
        route_capacities=dict.fromkeys(ids, "subscription"),
        inventory_route_ids=ids,
        inventory_rows={r: {"id": r, **row} for r, row in rows.items()},
        live_candidates={
            r: LiveCandidate(route_id=r, provider="cc", connection_ids=("conn1",), reachable=True)
            for r in live
        },
    )


def _screen_inventory_only(tmp_path: Path, calls: list[object], ev: OmniRouteEvidence) -> dict:
    return identify.screen_models(
        ev,
        metadata=None,
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=4,
        max_routes=4,
        clock=lambda: NOW,
        capacities=("subscription",),
    )


@pytest.mark.parametrize("in_live_pool", [False, True], ids=["inventory_only", "live_pool"])
def test_screen_inventory_route_cooling_down_is_never_screened_or_probed(
    tmp_path: Path, in_live_pool: bool
) -> None:
    """A route the gateway reports as cooling down is not screened and costs no probe.

    The roster path already requires ``route not in cooled_models``; the
    inventory-only loop must too, whether or not the route is in the live pool.
    The control route proves the screen still runs for a route that is not cooled.
    """
    cooled, control = "cc/claude-opus-5-5", "cc/claude-sonnet-5-5"
    ev = _inventory_only_evidence(
        {cooled: _CHAT_ROW, control: _CHAT_ROW},
        cooled=frozenset({cooled}),
        live=frozenset({cooled, control}) if in_live_pool else frozenset(),
    )
    calls: list[object] = []
    report = _screen_inventory_only(tmp_path, calls, ev)
    rows = {r["route_id"] for r in report["routes"]}
    assert cooled not in rows, f"cooling-down route was screened: {report['routes']}"
    assert cooled not in probed(calls), "cooling-down route was probed"
    assert control in rows and control in probed(calls), "the control route must still be screened"


@pytest.mark.parametrize(
    "row",
    [
        {"type": "embedding"},
        {"type": "image"},
        {"type": "rerank"},
        {"capabilities": {"embedding": True}},
    ],
    ids=["type_embedding", "type_image", "type_rerank", "capability_embedding"],
)
@pytest.mark.parametrize("in_live_pool", [False, True], ids=["inventory_only", "live_pool"])
def test_screen_inventory_row_marked_non_chat_with_neutral_id_is_never_screened(
    tmp_path: Path, row: dict[str, object], in_live_pool: bool
) -> None:
    """An inventory row that marks a route non-chat excludes it even when its id looks neutral.

    The id has no marker such as ``embed``, so only the row can exclude it; the
    roster path passes the row, the inventory-only loop must too.
    """
    non_chat, control = "cc/atlas-7", "cc/atlas-8"
    ev = _inventory_only_evidence(
        {non_chat: row, control: _CHAT_ROW},
        live=frozenset({non_chat, control}) if in_live_pool else frozenset(),
    )
    calls: list[object] = []
    report = _screen_inventory_only(tmp_path, calls, ev)
    rows = {r["route_id"] for r in report["routes"]}
    assert non_chat not in rows, f"non-chat route was screened: {report['routes']}"
    assert non_chat not in probed(calls), "non-chat route was probed"
    assert control in rows and control in probed(calls), "the control route must still be screened"


def test_screen_inventory_id_marker_still_excludes_when_the_row_says_chat(tmp_path: Path) -> None:
    """Passing the row only ever narrows the screened set.

    Before the row was passed, an id marker alone excluded a route.  An explicit
    chat row would clear that marker in ``is_non_chat_route(rid, row)``; the
    screen must still skip the route, so nothing is probed that was not before.
    """
    marked, control = "cc/embed-chat-9", "cc/atlas-8"
    ev = _inventory_only_evidence({marked: _CHAT_ROW, control: _CHAT_ROW})
    calls: list[object] = []
    report = _screen_inventory_only(tmp_path, calls, ev)
    rows = {r["route_id"] for r in report["routes"]}
    assert marked not in rows, f"id-marked route was screened: {report['routes']}"
    assert marked not in probed(calls)
    assert control in rows and control in probed(calls)


def _agentic_pass(route_cache: HealthCache, route: str) -> None:
    route_cache.record(
        route,
        ProbeResult(
            category="ok",
            chat_ok=True,
            tool_ok=True,
            probe_class="agentic",
            agentic_ok=True,
            identity="verified",
        ),
        NOW - timedelta(hours=1),
    )
    route_cache.save()
    # The failure lands after the pass: the route is recovering with its proof in hand (#1466).
    route_cache.record_agentic_failure(
        [route], at=NOW - timedelta(minutes=30), source="agentic_probe"
    )


def test_recovering_subscription_route_is_reprobed_despite_fresh_proof(tmp_path, monkeypatch):
    """Subscription recovery classification does not suppress a screen probe."""
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong"])
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "alias/strong")
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path))
    assert report["routes"][0]["route_id"] == "alias/strong"
    assert report["routes"][0]["result"] == "pass"
    assert report["routes"][0]["turns_sent"] == 3


def test_recovering_free_route_is_not_skipped_fresh(tmp_path, monkeypatch):
    """A recovering FREE route's fresh proof does not excuse it from the screen."""
    _seed_fresh_passports(tmp_path, monkeypatch, ["p/weak"])
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",))
    assert report["routes"][0]["route_id"] == "p/weak"
    assert report["routes"][0]["result"] != "skipped_fresh"
    assert {r[0] for r in calls} == {"p/weak"}


def _free_snapshot():
    """The shared fixture with every route FREE, so each one can be recovering."""
    base = snapshot()
    return replace(base, route_capacities=dict.fromkeys(base.route_capacities, "free"))


def _screen_free(tmp_path, calls, **kwargs):
    options = dict(
        metadata=ratings(),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=5,
        max_routes=5,
        clock=lambda: NOW,
        capacities=("free",),
    )
    options.update(kwargs)
    return identify.screen_models(_free_snapshot(), **options)


def _fresh_pass(route_cache: HealthCache, route: str) -> None:
    route_cache.record(
        route,
        ProbeResult(
            category="ok",
            chat_ok=True,
            tool_ok=True,
            probe_class="agentic",
            agentic_ok=True,
            identity="verified",
        ),
        NOW - timedelta(hours=1),
    )
    route_cache.save()


def _row(report, route):
    return next(r for r in report["routes"] if r["route_id"] == route)


def test_recovering_route_with_a_fresh_pass_is_probed_and_reported(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["p/weak"])
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",))
    row = _row(report, "p/weak")
    assert row["result"] == "pass"
    assert row["recovering"] is True
    assert {r[0] for r in calls} == {"p/weak"}
    assert report["recovering_not_reached"] == 0


def test_a_sibling_pass_does_not_skip_a_recovering_route_as_alias_or_fresh(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong", "p/strong"])
    cache = HealthCache(tmp_path / "health.json")
    _fresh_pass(cache, "alias/strong")
    _agentic_pass(cache, "p/strong")
    calls = []
    report = _screen_free(tmp_path, calls, cache=HealthCache(cache.path))
    assert _row(report, "alias/strong")["result"] == "pass"
    assert _row(report, "alias/strong")["recovering"] is False
    assert "alias/strong" in {r[0] for r in calls}
    assert _row(report, "p/strong")["result"] == "pass"
    assert _row(report, "p/strong")["recovering"] is True
    assert "p/strong" in {r[0] for r in calls}


def test_recovering_route_whose_alias_was_handled_first_is_not_skipped_as_alias(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/strong")
    calls = []
    report = _screen_free(tmp_path, calls, cache=HealthCache(cache.path))
    handled = [
        r["route_id"] for r in report["routes"] if r["route_id"] in {"alias/strong", "p/strong"}
    ]
    assert len(handled) == 2
    assert _row(report, "p/strong")["result"] == "pass"
    assert _row(report, "alias/strong")["result"] == "pass"
    assert {"p/strong", "alias/strong"} <= {r[0] for r in calls}


def _cover_loss_screen(tmp_path, monkeypatch, *, recovering):
    """FREE ``p/strong`` and SUBSCRIPTION ``alias/strong`` are one backend model.

    ``alias/strong`` has a fresh passport and no agentic proof of its own: it is
    covered only by its sibling's proof.     ``alias/strong`` is handled BEFORE
    ``p/strong`` (the fixture's screen order). The screen probes both admitted
    routes instead of letting a fresh sibling proof suppress either one.
    """
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong", "p/strong"])
    cache = HealthCache(tmp_path / "health.json")
    if recovering:
        _agentic_pass(cache, "p/strong")  # failure BEFORE the pass, so the flag is set
        assert cache.entry("p/strong").agentic_recovering is True
    else:
        _fresh_pass(cache, "p/strong")
        assert cache.entry("p/strong").agentic_recovering is False
    evidence = replace(
        snapshot(),
        route_capacities={
            "p/weak": "free",
            "p/strong": "free",
            "q/model": "subscription",
            "alias/strong": "subscription",
        },
    )
    calls = []
    report = identify.screen_models(
        evidence,
        metadata=ratings(),
        cache=HealthCache(cache.path),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=5,
        max_routes=5,
        clock=lambda: NOW,
        capacities=("free", "subscription"),
    )
    return report, calls


def test_screen_probes_subscription_alias_even_when_free_sibling_is_sound(tmp_path, monkeypatch):
    report, calls = _cover_loss_screen(tmp_path, monkeypatch, recovering=False)
    assert _row(report, "alias/strong")["result"] == "pass"
    assert _row(report, "alias/strong")["recovering"] is False
    assert "alias/strong" in {r[0] for r in calls}


def test_recovering_free_sibling_no_longer_covers_its_subscription_alias(tmp_path, monkeypatch):
    report, calls = _cover_loss_screen(tmp_path, monkeypatch, recovering=True)
    alias = _row(report, "alias/strong")
    assert alias["result"] != "skipped_fresh"
    assert alias["result"] == "pass"
    assert alias["recovering"] is False  # SUBSCRIPTION: the flag never applies (D5)
    assert "alias/strong" in {r[0] for r in calls}
    assert _row(report, "p/strong")["result"] == "pass"
    assert _row(report, "p/strong")["recovering"] is True
    assert report["recovering_not_reached"] == 0


def test_flagged_subscription_route_is_reprobed_and_reads_not_recovering(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["alias/strong"])
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "alias/strong")
    assert cache.entry("alias/strong").agentic_recovering is True
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path))
    row = _row(report, "alias/strong")
    assert row["result"] == "pass"
    assert row["recovering"] is False
    assert "alias/strong" in {r[0] for r in calls}
    assert report["recovering_not_reached"] == 0


def test_a_fresh_route_that_is_not_recovering_is_reprobed(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["p/weak"])
    cache = HealthCache(tmp_path / "health.json")
    _fresh_pass(cache, "p/weak")
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",))
    row = _row(report, "p/weak")
    assert row["result"] == "pass"
    assert row["recovering"] is False
    assert {r[0] for r in calls} == {"p/weak"}


def test_recovering_route_in_negative_state_is_reprobed_without_losing_recovery(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    cache.record("p/weak", ProbeResult(category="upstream", chat_ok=False, tool_ok=False), NOW)
    cache.save()
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",))
    row = _row(report, "p/weak")
    assert row["result"] == "skipped_newer_evidence"
    assert row["recovering"] is True
    assert {r[0] for r in calls} == {"p/weak"}
    assert report["recovering_not_reached"] == 0


def test_recovering_route_over_the_provider_cap_is_skipped_as_today(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "a/two")
    calls = []
    report = screen_inventory(
        tmp_path,
        calls,
        [("a/one", 1, 200_000, True), ("a/two", 1, 200_000, True)],
        cache=HealthCache(cache.path),
        max_per_provider=1,
    )
    assert probed(calls) == ["a/one"]
    assert results(report)["a/two"] == "skipped_cap"
    assert _row(report, "a/two")["recovering"] is True
    assert report["recovering_not_reached"] == 1


def test_recovering_route_under_provider_backoff_is_still_probed(tmp_path):
    from verdict.screen_record import RECORD_FILE, ScreenRecord

    record = ScreenRecord.load(tmp_path / RECORD_FILE)
    for i in range(8):
        record.add("bad", f"bad/seen{i}", "tool_failure", NOW - timedelta(hours=1))
    record.save(NOW)
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "bad/m00")
    calls = []
    report = screen_inventory(
        tmp_path, calls, [("bad/m00", 1, 200_000, True)], cache=HealthCache(cache.path)
    )
    assert [route for route, _ in calls] == ["bad/m00"] * 3
    assert results(report) == {"bad/m00": "pass"}
    assert report["recovering_not_reached"] == 0


def test_recovering_route_without_declared_tools_is_skipped_no_tools(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "a/notools")
    calls = []
    report = screen_inventory(
        tmp_path, calls, [("a/notools", 1, 200_000, False)], cache=HealthCache(cache.path)
    )
    assert calls == []
    assert results(report) == {"a/notools": "skipped_no_tools"}
    assert _row(report, "a/notools")["recovering"] is True


def test_recovering_route_outside_the_capacity_filter_is_not_screened_or_counted(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    report = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("subscription",))
    assert "p/weak" not in {r["route_id"] for r in report["routes"]}
    assert "p/weak" not in {r[0] for r in calls}
    assert report["recovering_not_reached"] == 0


def test_recovering_route_on_a_rate_limited_provider_is_not_probed_and_counted(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    good = passing(calls)

    def send(route, payload, timeout):
        if route == "alias/strong":
            calls.append((route, payload))
            return ProbeExchange(http_status=429, ok=False, retry_after_seconds=60)
        return good(route, payload, timeout)

    report = _screen_free(tmp_path, calls, cache=HealthCache(cache.path), transport=send)
    assert _row(report, "alias/strong")["result"] == "rate_limited"
    row = _row(report, "p/weak")
    assert row["result"] == "skipped_provider_stopped"
    assert row["recovering"] is True
    assert row["turns_sent"] == 0
    assert "p/weak" not in {r[0] for r in calls}
    assert report["recovering_not_reached"] == 1


def test_recovering_route_probed_and_failed_is_not_counted_as_not_reached(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []

    def send(route, payload, timeout):
        calls.append((route, payload))
        return ProbeExchange(
            http_status=200,
            ok=True,
            reported_model=route,
            latency_ms=2,
            response_body={"choices": [{"message": {"role": "assistant", "content": "no tools"}}]},
        )

    report = screen(
        tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",), transport=send
    )
    row = _row(report, "p/weak")
    assert row["result"] == "fail"
    assert row["recovering"] is True
    assert row["turns_sent"] > 0
    assert report["recovering_not_reached"] == 0


def test_recovering_route_the_wall_budget_never_reached_is_counted(tmp_path):
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    report = screen(
        tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",), max_wall_seconds=0
    )
    assert calls == []
    assert _row(report, "p/weak")["result"] == "skipped_deadline"
    assert report["recovering_not_reached"] == 1


def test_recovering_route_is_counted_when_the_lease_is_held(tmp_path):
    from verdict.orchestration.verified_refresh import _JobLock

    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    _agentic_pass(cache, "alias/strong")
    lock = _JobLock(tmp_path / "verified-refresh.lock")
    assert lock.acquire()
    try:
        calls = []
        report = screen(
            tmp_path, calls, cache=HealthCache(cache.path), capacities=("free", "subscription")
        )
    finally:
        lock.release()
    assert calls == []
    assert report["stopped_reason"] == "lock_timeout"
    assert _row(report, "p/weak")["recovering"] is True
    # A SUBSCRIPTION route is outside the helper's scope: not flagged, not counted.
    assert _row(report, "alias/strong")["recovering"] is False
    assert report["recovering_not_reached"] == 1


def test_lease_held_report_does_not_count_recovering_routes_outside_the_filters(tmp_path):
    from verdict.orchestration.verified_refresh import _JobLock

    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    lock = _JobLock(tmp_path / "verified-refresh.lock")
    assert lock.acquire()
    try:
        by_capacity = screen(
            tmp_path, [], cache=HealthCache(cache.path), capacities=("subscription",)
        )
        by_provider = _screen_free(
            tmp_path, [], cache=HealthCache(cache.path), providers=("elsewhere",)
        )
    finally:
        lock.release()
    for report in (by_capacity, by_provider):
        assert report["stopped_reason"] == "lock_timeout"
        assert report["recovering_not_reached"] == 0


def test_roster_report_does_not_count_recovering_routes_filtered_out(tmp_path):
    from verdict.discovery.sources.community import parse_fcm
    from verdict.omniroute_evidence import LiveCandidate

    roster = parse_fcm('export const p = [["org/good", "Good"]];')
    ids = ["p/org/good"]
    evidence = replace(
        snapshot(),
        proven_by_traffic={},
        inventory_route_ids=frozenset(ids),
        inventory_rows={
            rid: {"owned_by": "p", "capabilities": {"tool_calling": True}} for rid in ids
        },
        route_identities={rid: ("p", rid.partition("/")[2]) for rid in ids},
        live_candidates={rid: LiveCandidate(rid, "p", ("connection",), True) for rid in ids},
        route_capacities=dict.fromkeys(ids, "free"),
    )
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/org/good")
    reports = {}
    for name, options in {
        "capacity": {"capacities": ("subscription",)},
        "provider": {"capacities": ("free",), "providers": ("elsewhere",)},
        "reached": {"capacities": ("free",)},
    }.items():
        calls = []
        reports[name] = identify.screen_models(
            evidence,
            metadata=None,
            cache=HealthCache(cache.path),
            transport=passing(calls),
            allow_live_probe=True,
            max_per_provider=10,
            max_routes=10,
            clock=lambda: NOW,
            roster=roster,
            **options,
        )
        assert bool(calls) == (name == "reached")
    assert reports["capacity"]["routes"][0]["result"] == "skipped_capacity"
    assert reports["provider"]["routes"][0]["result"] == "skipped_provider_filter"
    assert reports["capacity"]["recovering_not_reached"] == 0
    assert reports["provider"]["recovering_not_reached"] == 0
    assert reports["reached"]["recovering_not_reached"] == 0


def test_two_screen_runs_with_passing_probes_end_recovery(tmp_path, monkeypatch):
    _seed_fresh_passports(tmp_path, monkeypatch, ["p/weak"])
    cache = HealthCache(tmp_path / "health.json")
    _agentic_pass(cache, "p/weak")
    calls = []
    first = screen(tmp_path, calls, cache=HealthCache(cache.path), capacities=("free",))
    assert _row(first, "p/weak")["result"] == "pass"
    mid = HealthCache(cache.path).entry("p/weak")
    assert (mid.agentic_recovering, mid.agentic_pass_streak) == (True, 1)
    second = screen(
        tmp_path,
        calls,
        cache=HealthCache(cache.path),
        capacities=("free",),
        clock=lambda: NOW + timedelta(hours=6),
    )
    assert _row(second, "p/weak")["result"] == "pass"
    assert len([r for r in calls if r[0] == "p/weak"]) == 6
    assert HealthCache(cache.path).entry("p/weak").agentic_recovering is False


def test_roster_proof_facts_use_each_routes_own_capacity():
    from verdict.discovery.sources.community import parse_fcm

    roster = parse_fcm(
        'export const p = [["weak", "Weak"]];\nexport const q = [["model", "Model"]];'
    )
    free_route, sub_route = "p/weak", "q/model"
    evidence = replace(
        snapshot(),
        usable_providers=frozenset({"p", "q"}),
        proven_by_traffic={},
        inventory_route_ids=frozenset({free_route, sub_route}),
        inventory_rows={free_route: {"owned_by": "p"}, sub_route: {"owned_by": "q"}},
        route_identities={},
        route_capacities={free_route: "free", sub_route: "subscription"},
    )
    cache = {}
    for route in (free_route, sub_route):
        entry = HealthCache(Path("/nonexistent/never-written.json"))
        entry.record(
            route,
            ProbeResult(
                category="ok", chat_ok=True, tool_ok=True, probe_class="agentic", agentic_ok=True
            ),
            NOW - timedelta(hours=1),
        )
        cache[route] = replace(
            entry.entry(route),
            agentic_recovering=True,
            agentic_failure_at=NOW - timedelta(minutes=30),
            agentic_failure_source="agentic_probe",
        )
    report = identify._roster_report(
        identify._roster_routes(roster, evidence), [], evidence, tool_proof=cache, observed_at=NOW
    )
    facts = {
        route: proof["fresh_tool_proof"]
        for row in report["roster"]
        for route, proof in row["route_evidence"].items()
    }
    assert facts[free_route] is False
    assert facts[sub_route] is True


def test_free_planner_band_route_without_traffic_or_proof_is_screened_within_caps(
    tmp_path: Path,
) -> None:
    """#1538: free band routes with no traffic, no live-pool row and no proof are screened.

    Their id prefix is not a usable provider; the catalog row's ``owned_by`` is.
    Caps still bound the run, and an unrated route of the same provider stays out.
    """
    band = ["ollamacloud/kilo/model-a", "ollamacloud/kilo/model-b"]
    unrated = "ollamacloud/kilo/model-c"
    ids = [*band, unrated]
    ev = OmniRouteEvidence(
        fetched_at=NOW,
        connections=(),
        usable_providers=frozenset({"ollama-cloud"}),
        proven_by_traffic={},
        cooled_models=frozenset(),
        source_errors=(),
        route_capacities={r: "free" for r in ids},
        inventory_route_ids=frozenset(ids),
        inventory_rows={
            r: {
                "id": r,
                "owned_by": "ollama-cloud",
                "context_length": 200_000,
                "capabilities": {"tool_calling": True},
            }
            for r in ids
        },
    )
    fetched_at = (NOW - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    score = ProvenancedField(
        value=0.95, provenance=FieldProvenance(source=SOURCE_OPENROUTER_AA, fetched_at=fetched_at)
    )
    metadata = MetadataSnapshot(
        schema_version="1",
        refreshed_at=fetched_at,
        sources={},
        records=tuple(
            ModelMetadataRecord(id=r, omniroute_ids=(r,), scores=SoftScores(aa_intelligence=score))
            for r in band
        ),
    )
    calls: list[object] = []
    report = identify.screen_models(
        ev,
        metadata=metadata,
        cache=HealthCache(tmp_path / "health.json"),
        transport=passing(calls),
        allow_live_probe=True,
        max_per_provider=1,
        max_routes=8,
        clock=lambda: NOW,
        capacities=("free",),
    )
    rows = results(report)
    assert set(band) <= rows.keys(), report["routes"]
    assert unrated not in rows
    assert len(probed(calls)) == 1 and probed(calls)[0] in band
    assert sorted(rows[r] for r in band) == ["pass", "skipped_cap"]
