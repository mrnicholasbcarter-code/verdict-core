"""#1466 task 1.5: every caller of agentic_capability() passes the route's own capacity.

Each test gives a FREE and a SUBSCRIPTION route the same fresh agentic proof and marks
both recovering. A caller that passes no capacity, UNKNOWN for everything, or the wrong
class gets one of the two wrong: the FREE route must read as unqualified and the
SUBSCRIPTION route must stay qualified.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.test_identify_pools import conn, evidence, live, pools, proof
from verdict.orchestration.contracts import EligibilityStage
from verdict.orchestration.health_cache import HealthCache, HealthEntry
from verdict.prove_at_rest import AdmittedRoute, order_cycle, status_report

NOW = datetime(2026, 10, 21, 12, tzinfo=timezone.utc)
FREE_ROUTE = "pf/free-model"
SUB_ROUTE = "ps/sub-model"
CAPACITIES = {FREE_ROUTE: "free", SUB_ROUTE: "subscription"}


def recovering(route: str, *, age: timedelta = timedelta(hours=1)) -> HealthEntry:
    """A passing agentic proof inside its lifetime, on a route recovering from a failure."""
    return replace(
        proof(route, age=age),
        agentic_recovering=True,
        agentic_pass_streak=0,
        agentic_failure_at=NOW - age - timedelta(minutes=30),
        agentic_failure_source="agentic_probe",
    )


def recovering_cache() -> dict[str, HealthEntry]:
    return {route: recovering(route) for route in CAPACITIES}


def test_task_pools_judge_each_route_by_its_own_capacity() -> None:
    candidates = [live(FREE_ROUTE, provider="pf"), live(SUB_ROUTE, provider="ps")]
    ev = evidence(
        candidates, capacities=CAPACITIES, connections=(conn("c1", "pf"), conn("c2", "ps"))
    )
    report = pools(ev, cache=recovering_cache())["implementation"]
    eligible = {row["route_id"] for row in report["eligible"]}
    fallback = {row["route_id"] for row in report["fallback"]}
    assert eligible == {SUB_ROUTE}
    assert fallback == {FREE_ROUTE}


def test_supply_counts_only_routes_whose_proof_counts_for_their_capacity() -> None:
    from verdict.identify_pools import build_supply

    ev = evidence(
        [live(FREE_ROUTE, provider="pf"), live(SUB_ROUTE, provider="ps")],
        capacities=CAPACITIES,
        connections=(conn("c1", "pf"), conn("c2", "ps")),
    )
    supply = build_supply(ev, recovering_cache(), NOW)
    assert supply["totals"]["tool_proven"] == 1


def test_status_report_judges_each_route_by_the_capacity_the_caller_names() -> None:
    cache = HealthCache(Path("/nonexistent/never-written.json"))
    cache._routes.update(recovering_cache())
    report = status_report(cache, now=NOW, capacity_class=CAPACITIES.__getitem__)
    assert report["agentic_qualified_by_capacity_class"] == {
        "free": 0,
        "subscription": 1,
        "metered": 0,
        "unknown": 0,
    }
    evidence_by_route = report["agentic_capability_evidence"]
    assert evidence_by_route[FREE_ROUTE]["qualified"] is False
    assert evidence_by_route[FREE_ROUTE]["recovering"] is True
    assert evidence_by_route[SUB_ROUTE]["qualified"] is True
    assert "recovering" not in evidence_by_route[SUB_ROUTE]


def test_status_report_ignores_the_capacity_evidence_reason_string() -> None:
    """``capacity_evidence`` is a reason such as ``plan_free``, never a capacity class."""
    cache = HealthCache(Path("/nonexistent/never-written.json"))
    entry = replace(recovering(SUB_ROUTE), capacity_evidence="subscription")
    cache._routes[SUB_ROUTE] = entry
    report = status_report(cache, now=NOW)
    assert report["agentic_capability_evidence"][SUB_ROUTE]["qualified"] is False


def test_order_cycle_warm_pools_use_each_cached_routes_capacity() -> None:
    cache = HealthCache(Path("/nonexistent/never-written.json"))
    # Stale (so order_cycle lists them: past 6h fresh, inside the grace) with a live proof.
    age = timedelta(hours=6, minutes=10)
    free_entry = replace(recovering(FREE_ROUTE, age=age), pool="pool-free")
    sub_entry = replace(recovering(SUB_ROUTE, age=age), pool="pool-sub")
    cache._routes.update({FREE_ROUTE: free_entry, SUB_ROUTE: sub_entry})
    routes = [
        AdmittedRoute(FREE_ROUTE, "pf", "free", pool="pool-free"),
        AdmittedRoute(SUB_ROUTE, "ps", "subscription", pool="pool-sub"),
    ]
    for listed in (routes, routes[::-1]):
        ordered = [r.route_id for r, _kind in order_cycle(listed, cache, NOW, epsilon=0)]
        assert set(ordered) == set(CAPACITIES)
        # Only the SUBSCRIPTION route's proof still warms its pool, so it goes first.
        assert ordered == [SUB_ROUTE, FREE_ROUTE]


# -- eligibility: the assessment copy and the agentic gate --------------------------------------


def _ladder_with_recovery(tmp_path: Path):  # type: ignore[no-untyped-def]
    from tests.test_orch_eligibility import REQ, conn, make_ladder, row
    from verdict.orchestration.health_cache import CATEGORY_OK, ProbeResult

    cache = HealthCache(tmp_path / "health-cache.json")
    free_route, sub_route = "gl/glm-5", "cc/claude-sonnet-5"
    for route in (free_route, sub_route):
        cache.record(
            route, ProbeResult(CATEGORY_OK, True, True, probe_class="agentic", agentic_ok=True), NOW
        )
    cache.save()
    # The failure lands after the pass: both routes are recovering, with proof in hand.
    cache.record_agentic_failure(
        [free_route, sub_route], at=NOW + timedelta(seconds=1), source="agentic_probe"
    )
    ladder, _ = make_ladder(
        tmp_path,
        [
            row(free_route, owned_by="glm", pricing={"input": 0.0, "output": 0.0}),
            row(sub_route, owned_by="claude"),
        ],
        [conn("glm", auth="apikey", plan="free", free_only=True), conn("claude", plan="max")],
        health_cache=HealthCache(cache.path),
    )
    return ladder, free_route, sub_route, REQ


def test_eligibility_gate_and_assessment_judge_each_route_by_its_own_capacity(
    tmp_path: Path,
) -> None:
    ladder, free_route, sub_route, req = _ladder_with_recovery(tmp_path)
    verdicts = {v.route_id: v for v in ladder.evaluate(req, now=NOW + timedelta(seconds=2))}
    free, sub = verdicts[free_route], verdicts[sub_route]
    # Assessment copy: the FREE route's proof carries its recovery, the SUBSCRIPTION's does not.
    assert free.agentic_capability is not None and sub.agentic_capability is not None
    assert free.agentic_capability["qualified"] is False
    assert free.agentic_capability["recovering"] is True
    assert sub.agentic_capability["qualified"] is True
    assert "recovering" not in sub.agentic_capability
    # The gate: a recovering FREE route is not an implementation worker; a SUBSCRIPTION one is.
    assert free.failed_stage is EligibilityStage.TASK_ELIGIBLE
    assert free.reason == "agentic_recovering"
    assert not sub.reason.startswith(("no_agentic_probe", "agentic_probe"))


# -- screen (identify): skipped_fresh and the per-route proof facts -----------------------------


def test_status_report_rejects_a_capacity_callable_that_returns_a_misspelling() -> None:
    import pytest

    cache = HealthCache(Path("/nonexistent/never-written.json"))
    cache._routes.update(recovering_cache())
    with pytest.raises(ValueError):
        status_report(cache, now=NOW, capacity_class=lambda _route: "subscripton")


# -- the status action's capacity source: the identify report's pool items (#1466 I3) -----------


def _status_action(tmp_path: Path, monkeypatch, pools_payload) -> dict:  # type: ignore[no-untyped-def]
    import json

    from verdict.actions.extra import _action_prove_at_rest_status

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VERDICT_HOME", str(home))
    cache = HealthCache(tmp_path / "health.json")
    # The action reads the real clock, so the fixture proof is relative to it.
    real_now = datetime.now(timezone.utc)
    cache._routes.update(
        {
            route: replace(
                entry,
                agentic_checked_at=real_now - timedelta(hours=1),
                agentic_failure_at=real_now - timedelta(hours=2),
                checked_at=real_now - timedelta(hours=1),
                until=real_now + timedelta(hours=1),
                last_success_at=real_now - timedelta(hours=1),
            )
            for route, entry in recovering_cache().items()
        }
    )
    cache.save()
    if pools_payload is not None:
        (home / "identify-latest.json").write_text(
            json.dumps({"task_pools": pools_payload}), encoding="utf-8"
        )
    return _action_prove_at_rest_status(state_path=str(cache.path)).data


def _pool_item(route: str, capacity: str) -> dict:  # type: ignore[type-arg]
    return {"route_id": route, "capacity": capacity}


def test_status_action_uses_the_identify_reports_capacity_for_each_route(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    data = _status_action(
        tmp_path,
        monkeypatch,
        {
            "implementation": {
                "eligible": [_pool_item(SUB_ROUTE, "subscription")],
                "fallback": [_pool_item(FREE_ROUTE, "free")],
            }
        },
    )
    evidence_by_route = data["agentic_capability_evidence"]
    assert evidence_by_route[SUB_ROUTE]["qualified"] is True
    assert "recovering" not in evidence_by_route[SUB_ROUTE]
    assert evidence_by_route[FREE_ROUTE]["qualified"] is False
    assert evidence_by_route[FREE_ROUTE]["recovering"] is True
    assert data["agentic_qualified_by_capacity_class"]["subscription"] == 1


def test_status_action_reads_metered_from_the_report_and_never_recovers_it(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    data = _status_action(
        tmp_path,
        monkeypatch,
        {"implementation": {"eligible": [_pool_item(SUB_ROUTE, "metered")], "fallback": []}},
    )
    assert data["agentic_capability_evidence"][SUB_ROUTE]["qualified"] is True
    assert data["agentic_qualified_by_capacity_class"]["metered"] == 1


def test_status_action_without_an_identify_report_treats_every_route_as_unknown(
    tmp_path, monkeypatch
):  # type: ignore[no-untyped-def]
    # With no report no route has a class from the source, so none gets the recovery overlay
    # (final review I2): today's keys and values, counted under ``recovery_unclassified``.
    data = _status_action(tmp_path, monkeypatch, None)
    assert all(row["qualified"] for row in data["agentic_capability_evidence"].values())
    assert all("recovering" not in row for row in data["agentic_capability_evidence"].values())
    assert data["recovery_unclassified"] == 2


def test_status_action_treats_a_route_missing_from_the_report_as_unknown(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    data = _status_action(
        tmp_path,
        monkeypatch,
        {"implementation": {"eligible": [_pool_item(SUB_ROUTE, "subscription")], "fallback": []}},
    )
    assert data["agentic_capability_evidence"][SUB_ROUTE]["qualified"] is True
    absent = data["agentic_capability_evidence"][FREE_ROUTE]
    # Absent from the report: no class, so no overlay and today's qualified, but counted.
    assert "recovering" not in absent
    assert absent["qualified"] is True
    assert data["recovery_unclassified"] == 1
    assert data["agentic_qualified_by_capacity_class"]["unknown"] == 1
    assert data["agentic_qualified_by_capacity_class"]["subscription"] == 1


def test_status_action_reports_the_capacity_source(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    read = _status_action(
        tmp_path / "a",
        monkeypatch,
        {"implementation": {"eligible": [_pool_item(SUB_ROUTE, "subscription")], "fallback": []}},
    )
    assert read["capacity_source"] == "identify_report"
    assert read["status"] == "ok"
    missing = _status_action(tmp_path / "b", monkeypatch, None)
    assert missing["capacity_source"] == "unavailable"
    assert missing["status"] == "ok"


def _status_with_report_text(tmp_path, monkeypatch, write):  # type: ignore[no-untyped-def]
    data = _status_action(tmp_path, monkeypatch, None)  # builds the cache; home exists, no report
    write(tmp_path / "home" / "identify-latest.json")
    from verdict.actions.extra import _action_prove_at_rest_status

    return _action_prove_at_rest_status(state_path=str(tmp_path / "health.json")).data, data


def test_status_action_survives_a_corrupt_or_unreadable_report(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    for name, write in {
        "corrupt": lambda p: p.write_text("{not json", encoding="utf-8"),
        "not_an_object": lambda p: p.write_text("[1, 2]", encoding="utf-8"),
        "binary": lambda p: p.write_bytes(b"\xff\xfe\x00\x80"),
        "directory": lambda p: p.mkdir(),
    }.items():
        data, _ = _status_with_report_text(tmp_path / name, monkeypatch, write)
        assert data["status"] == "ok", name
        assert data["capacity_source"] == "unavailable", name
        assert all(row["qualified"] for row in data["agentic_capability_evidence"].values())
        assert all("recovering" not in row for row in data["agentic_capability_evidence"].values())
        assert data["recovery_unclassified"] == 2, name


def test_status_action_drops_an_invalid_capacity_value_instead_of_failing(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """One bad value in a well-formed report must not break the command (it has no class)."""
    data = _status_action(
        tmp_path,
        monkeypatch,
        {
            "implementation": {
                "eligible": [_pool_item(SUB_ROUTE, "paid")],
                "fallback": [_pool_item(FREE_ROUTE, "free")],
            }
        },
    )
    assert data["status"] == "ok"
    # SUB_ROUTE had an invalid capacity, so it is absent: no overlay, counted unclassified.
    assert "recovering" not in data["agentic_capability_evidence"][SUB_ROUTE]
    assert data["agentic_capability_evidence"][SUB_ROUTE]["qualified"] is True
    assert data["recovery_unclassified"] == 1
    assert data["agentic_capability_evidence"][FREE_ROUTE]["recovering"] is True


def test_identify_route_capacities_skips_an_item_without_a_valid_capacity() -> None:
    from verdict.discovery_funnel import identify_route_capacities

    report = {
        "task_pools": {
            "implementation": {
                "eligible": [
                    {"route_id": "p/a"},
                    {"route_id": "p/b", "capacity": "paid"},
                    {"route_id": "p/c", "capacity": "subscription"},
                    {"route_id": "p/d", "capacity": ["free"]},
                    {"route_id": "p/e", "capacity": {"c": "free"}},
                    {"route_id": "p/f", "capacity": 3},
                ],
                "fallback": [
                    {"route_id": "p/d", "capacity": "metered"},
                    {"route_id": "p/a", "capacity": "metered"},
                    {"route_id": "p/b", "capacity": "free"},
                ],
            }
        }
    }
    # The first item that has a valid capacity wins; invalid ones never mask a later valid one.
    assert identify_route_capacities(report) == {
        "p/a": "metered",
        "p/b": "free",
        "p/c": "subscription",
        "p/d": "metered",
    }


# -- 2.4: the warm pool and the census, one route per capacity class (#1466 D4) ---------------

ALL_CAPACITIES = {
    "pf/free-model": "free",
    "pu/unknown-model": "unknown",
    "ps/sub-model": "subscription",
    "pm/metered-model": "metered",
}
RECOVERS = {"free", "unknown"}


def test_order_cycle_warm_pools_cover_all_four_capacities() -> None:
    cache = HealthCache(Path("/nonexistent/never-written.json"))
    age = timedelta(hours=6, minutes=10)
    routes = []
    for route, capacity in ALL_CAPACITIES.items():
        pool = f"pool-{capacity}"
        cache._routes[route] = replace(recovering(route, age=age), pool=pool)
        routes.append(AdmittedRoute(route, route.split("/")[0], capacity, pool=pool))
    ordered = [r.route_id for r, _kind in order_cycle(routes, cache, NOW, epsilon=0)]
    assert set(ordered) == set(ALL_CAPACITIES)
    # Only the SUBSCRIPTION and METERED proofs still warm their pools; FREE and UNKNOWN
    # are recovering, so their proof warms nothing.
    warm = {r for r in ordered[:2]}
    assert warm == {"ps/sub-model", "pm/metered-model"}


def test_census_counts_agentic_proof_by_capacity_and_names_recovery() -> None:
    from verdict.prove_at_rest import census_report

    cache = HealthCache(Path("/nonexistent/never-written.json"))
    routes = []
    for route, capacity in ALL_CAPACITIES.items():
        cache._routes[route] = replace(recovering(route, age=timedelta(minutes=5)), pool=capacity)
        routes.append(AdmittedRoute(route, route.split("/")[0], capacity, pool=capacity))
    pools = census_report(routes, cache, now=NOW)["pools"]
    for capacity in ALL_CAPACITIES.values():
        bucket = pools[capacity]
        if capacity in RECOVERS:
            assert (bucket["agentic_ok"], bucket["agentic_recovering"]) == (0, 1)
        else:
            assert (bucket["agentic_ok"], bucket["agentic_recovering"]) == (1, 0)


def test_census_counts_a_never_failed_free_route_as_agentic_ok() -> None:
    from verdict.prove_at_rest import census_report

    cache = HealthCache(Path("/nonexistent/never-written.json"))
    cache._routes[FREE_ROUTE] = replace(proof(FREE_ROUTE, age=timedelta(minutes=5)), pool="p")
    routes = [AdmittedRoute(FREE_ROUTE, "pf", "free", pool="p")]
    bucket = census_report(routes, cache, now=NOW)["pools"]["p"]
    assert (bucket["agentic_ok"], bucket["agentic_recovering"]) == (1, 0)


def test_census_agentic_ok_keeps_its_raw_meaning_for_non_recovering_routes() -> None:
    from verdict.prove_at_rest import census_report

    # A pass 30 hours old is past the 24h agentic TTL but still counted as agentic_ok by the
    # census, for every capacity class, exactly as before #1466.
    cache = HealthCache(Path("/nonexistent/never-written.json"))
    routes = []
    for route, capacity in ALL_CAPACITIES.items():
        cache._routes[route] = replace(proof(route, age=timedelta(hours=30)), pool=capacity)
        routes.append(AdmittedRoute(route, route.split("/")[0], capacity, pool=capacity))
    pools = census_report(routes, cache, now=NOW)["pools"]
    for capacity in ALL_CAPACITIES.values():
        assert (pools[capacity]["agentic_ok"], pools[capacity]["agentic_recovering"]) == (1, 0)
