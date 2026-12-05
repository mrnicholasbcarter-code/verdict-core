"""Offline tests for explicit CI rehearsal runtime bounds."""

import argparse

import pytest

from verdict.admission import RuntimeEvidence
from verdict.orchestration import cli, eligibility_report, run
from verdict.orchestration.eligibility import HarnessVisibility
from verdict.subagent_selection import HealthResult


def _parser():
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command"))
    return parser


def test_optional_bounds_preserve_defaults():
    args = _parser().parse_args(["orchestrate", "goal"])
    assert args.capacity == ()
    assert args.max_attempts_per_node is None
    args = _parser().parse_args(
        ["orchestrate", "goal", "--capacity", "free,subscription", "--max-attempts-per-node", "2"]
    )
    assert args.capacity == ("free", "subscription")
    assert args.max_attempts_per_node == 2


@pytest.mark.parametrize(
    "option,value", [("--capacity", ""), ("--capacity", "paid"), ("--max-attempts-per-node", "0")]
)
def test_invalid_bounds_rejected(option, value):
    with pytest.raises(SystemExit):
        _parser().parse_args(["orchestrate", "goal", option, value])


@pytest.mark.parametrize(
    ("discovered_count", "expected"), [(0, 4), (49, 4), (50, 8), (499, 8), (500, 12), (4339, 12)]
)
def test_worker_attempts_scale_with_discovered_count(discovered_count, expected):
    assert cli._attempts_for_pool(discovered_count, None) == expected


@pytest.mark.parametrize(("extra", "expected"), [((), 12), (("--max-attempts-per-node", "2"), 2)])
def test_orchestrate_sizes_attempts_from_one_unfiltered_snapshot(
    tmp_path, monkeypatch, extra, expected
):
    rows = [{"id": "local/worker"}, *({"id": f"other/route-{i}"} for i in range(499))]
    inventory_fetches = []

    def fetch_inventory(gateway, **_kwargs):
        inventory_fetches.append(gateway)
        return rows

    async def capture_run(_goal, *, selector, policy, **_kwargs):
        assert selector.inventory_route_ids() == ["local/worker"]
        assert policy.max_attempts_per_node == expected
        return run.GoldenRunResult(tmp_path, "COMPLETE", "", tmp_path / "receipt.json")

    gateway = "http://127.0.0.1:1"
    monkeypatch.setenv("VERDICT_OMNIROUTE_API_KEY", "fixture-only")
    monkeypatch.setattr(run, "fetch_inventory", fetch_inventory)
    monkeypatch.setattr(run, "fetch_connections", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        "verdict.omniroute_health.load_omniroute_health", lambda *_a, **_kw: RuntimeEvidence()
    )
    monkeypatch.setattr(run, "run_golden_path", capture_run)
    monkeypatch.setattr(cli, "_executor", lambda _args: object())
    monkeypatch.setattr(cli, "_planner_executor", lambda _args: object())
    args = _parser().parse_args(
        [
            "orchestrate",
            "goal",
            "--repo",
            str(tmp_path),
            "--json",
            "--gateway",
            gateway,
            "--scope",
            "local/",
            "--no-review",
            *extra,
        ]
    )

    assert cli._orchestrate(args) == 0
    assert inventory_fetches == [gateway]


@pytest.mark.parametrize("capacity", [(), ("free", "subscription")])
def test_capacity_is_canonical_narrowing_before_probe(
    tmp_path, monkeypatch, capacity, billing_overlay_subscription
):
    # CP2 removed oauth → SUBSCRIPTION; declare the fake "sub/oauth" connection.
    billing_overlay_subscription([("sub", "oauth")])
    rows = [
        {"id": "free/model", "owned_by": "free", "pricing": {"input": 0, "output": 0}},
        {"id": "sub/model", "owned_by": "sub", "pricing": {"input": 1}},
        {"id": "paid/model", "owned_by": "paid", "pricing": {"input": 1}},
        {"id": "unknown/model", "owned_by": "unknown"},
    ]
    connections = [
        {"provider": name, "isActive": True, "authType": auth}
        for name, auth in [
            ("free", "apikey"),
            ("sub", "oauth"),
            ("paid", "apikey"),
            ("unknown", "apikey"),
        ]
    ]
    monkeypatch.setattr(run, "fetch_inventory", lambda *a, **k: rows)
    monkeypatch.setattr(run, "fetch_connections", lambda *a, **k: connections)
    monkeypatch.setattr(
        eligibility_report,
        "prime_visibility",
        lambda **k: HarnessVisibility(frozenset(r["id"] for r in rows), source="test"),
    )
    probes = []
    monkeypatch.setattr(
        "verdict.subagent_selection.openai_health_probe",
        lambda *a, **k: lambda c: probes.append(c) or HealthResult(True, ""),
    )
    selector = eligibility_report.build_selector(
        "http://127.0.0.1:20128",
        scope="",
        prefer="",
        state_file=tmp_path / "health.json",
        capacity=capacity,
    )
    assert probes == []
    assert selector.admitted is not None
    if capacity:
        # No price and no free flag is UNKNOWN, never free (capacity-from-facts).
        assert selector.admitted.ids == {"free/model", "sub/model"}
        for route in ("paid/model", "unknown/model"):
            assert selector.admitted.first_failure(route).reason == "outside_capacity_filter"
            assert not selector.admitted.launchable(route)
    else:
        assert selector.admitted.ids == {r["id"] for r in rows}
