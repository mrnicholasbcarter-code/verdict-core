"""Tests for verdict.orchestration.eligibility.EligibilityLadder."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import (
    CapacityClass,
    EligibilityStage,
    FailureClassification,
    NodeKind,
    TaskRequirements,
    WorkNode,
)
from verdict.orchestration.eligibility import EligibilityLadder
from verdict.subagent_selection import HealthResult

NOW = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _state_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every default state path this file resolves inside the test's tmp_path.

    Several tests below write a ``ProveAtRestCycle`` at ``default_state_path()``
    and the ladder reads the same path; a ladder built without ``health_cache=``
    writes ``<verdict_home>/health-cache.json``. Pinning HOME and VERDICT_HOME
    (and dropping the per-store overrides) keeps all of it off the operator's
    ``~/.verdict`` even when ``tests/conftest.py`` is not loaded (issue #1306).
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VERDICT_HOME", str(home / ".verdict"))
    for name in ("VERDICT_PROVE_AT_REST_STATE", "VERDICT_HEALTH_CACHE", "VERDICT_SESSION_EVIDENCE"):
        monkeypatch.delenv(name, raising=False)
    return home / ".verdict"


def row(
    route_id: str,
    owned_by: str | None = None,
    *,
    context: int = 200_000,
    tools: bool = True,
    reasoning: bool = True,
    pricing: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    return {
        "id": route_id,
        "owned_by": owned_by or route_id.split("/", 1)[0],
        "context_length": context,
        "max_input_tokens": context,
        "max_output_tokens": 32_000,
        "capabilities": {"tool_calling": tools, "reasoning": reasoning},
        "pricing": dict(pricing) if pricing is not None else {"input": 1.0, "output": 2.0},
    }


def conn(
    provider: str,
    *,
    auth: str = "oauth",
    active: bool = True,
    plan: str = "max",
    free_only: bool = False,
    rate_limited_until: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "authType": auth,
        "isActive": active,
        "testStatus": "ok",
        "backoffLevel": 0,
        "plan_label": plan,
        "rate_limited_until": rate_limited_until,
        "import_free_only": free_only,
    }


# CP2 removed oauth → SUBSCRIPTION; declare the fake test providers via overlay.
@pytest.fixture(autouse=True)
def _subscription_overlay(billing_overlay_subscription) -> None:  # type: ignore[no-untyped-def]
    # D36: list price is METERED evidence for API-key connections only.  Fake
    # oauth providers used in tests would fall through to UNKNOWN (no catalog
    # entry, non-apikey), triggering the agentic-probe gate.  Declare them as
    # SUBSCRIPTION so tests that do not care about authType are not blocked.
    billing_overlay_subscription(
        [("kiro", "oauth"), ("zz", "oauth"), ("pp", "oauth"), ("p0", "oauth")]
    )


class FakeProbe:
    def __init__(self, results: Mapping[str, HealthResult] | None = None) -> None:
        self.results = dict(results or {})
        self.calls: list[str] = []

    def __call__(self, route_id: str) -> HealthResult:
        self.calls.append(route_id)
        return self.results.get(route_id, HealthResult(healthy=True, category=""))


def make_ladder(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    connections: list[dict[str, Any]],
    probe: FakeProbe | None = None,
    **kwargs: Any,
) -> tuple[EligibilityLadder, FakeProbe]:
    probe = probe or FakeProbe()
    ladder = EligibilityLadder(rows, connections, probe, tmp_path / "state.json", **kwargs)
    return ladder, probe


def by_route(verdicts: tuple[Any, ...]) -> dict[str, Any]:
    return {v.route_id: v for v in verdicts}


REQ = TaskRequirements()


@pytest.mark.parametrize("reverse", [False, True])
def test_codex_bound_account_cannot_borrow_quota(tmp_path: Path, reverse: bool) -> None:
    rid = "cx/gpt-5.5"
    accounts = [
        dict(conn("codex"), id="a", quota_percent=90),
        dict(conn("codex"), id="b", quota_percent=0),
    ]
    if reverse:
        accounts.reverse()
    ladder, _ = make_ladder(tmp_path, [dict(row(rid, owned_by="codex"), account_id="b")], accounts)
    (verdict,) = ladder.evaluate(REQ, now=NOW)
    assert verdict.reason == "quota_low"


@pytest.mark.parametrize("reverse", [False, True])
def test_codex_other_bucket_does_not_block_selection(tmp_path: Path, reverse: bool) -> None:
    rid = "codex/gpt-5.5"
    until = (NOW + timedelta(minutes=4)).isoformat()
    accounts = [
        dict(conn("codex", rate_limited_until={"spark": until}), id=name) for name in ("a", "b")
    ]
    if reverse:
        accounts.reverse()
    ladder, _ = make_ladder(tmp_path, [row(rid)], accounts)
    assert ladder.select(REQ, now=NOW)[0] is not None


@pytest.mark.parametrize("reverse", [False, True])
def test_codex_route_binding_is_not_a_gateway_billing_pin(tmp_path: Path, reverse: bool) -> None:
    rid = "cx/gpt-5.5"
    accounts = [dict(conn("codex"), id="a"), dict(conn("codex", auth="apikey"), id="b")]
    if reverse:
        accounts.reverse()
    ladder, probe = make_ladder(
        tmp_path, [dict(row(rid, owned_by="codex"), account_id="a")], accounts
    )
    assert ladder.capacity_fact(rid)[0] is CapacityClass.UNKNOWN
    assert ladder.select(REQ, now=NOW)[0] is None
    assert not probe.calls


def test_codex_capacity_filter_and_refresh_use_same_gateway_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict import omniroute_health
    from verdict.admission import RuntimeEvidence
    from verdict.orchestration import eligibility_report, run

    rid = "cx/gpt-5.5"
    cooled = dict(
        conn("codex", rate_limited_until={"codex": "2099-01-01T00:00:00Z"}),
        id="a",
        quota_percent=90,
    )
    ready = dict(conn("codex"), id="b", quota_percent=60)
    accounts = [cooled, ready]
    monkeypatch.setattr(run, "resolve_api_key", lambda: None)
    monkeypatch.setattr(run, "fetch_inventory", lambda *a, **kw: [row(rid, owned_by="codex")])
    monkeypatch.setattr(
        run, "fetch_connections", lambda *a, **kw: list(accounts) if kw.get("include_quota") else []
    )
    monkeypatch.setattr(
        omniroute_health, "load_omniroute_health", lambda *a, **kw: RuntimeEvidence()
    )
    ladder = eligibility_report.build_selector(
        "http://127.0.0.1:1",
        scope="",
        prefer="",
        capacity=("subscription",),
        state_file=tmp_path / "state.json",
        now=NOW,
        no_confirm=True,
        openrouter_free_set=None,
    )
    assert rid in ladder.admitted
    assert ladder.dispatch_blocker(rid, now=NOW) is None
    accounts.pop()
    assert ladder.dispatch_blocker(rid, now=NOW) is not None


def test_codex_dispatch_keeps_selected_billing_when_input_mutates(tmp_path: Path) -> None:
    rid = "codex/gpt-5.5"
    accounts = [dict(conn("codex"), id=name, quota_percent=60) for name in ("a", "b")]
    ladder, _ = make_ladder(tmp_path, [row(rid)], accounts, refresh_connections=lambda: accounts)
    chosen, _ = ladder.select(REQ, now=NOW)
    assert chosen is not None and chosen.capacity_class is CapacityClass.SUBSCRIPTION
    for account in accounts:
        account["authType"] = "apikey"
    assert ladder.dispatch_blocker(rid, now=NOW) is not None


@pytest.mark.parametrize(
    "change",
    [
        {"isActive": False},
        {"quota_percent": 0},
        {"authType": "apikey"},
        {"testStatus": "unauthorized"},
    ],
)
def test_codex_single_account_local_revocation(tmp_path: Path, change: dict[str, Any]) -> None:
    rid = "codex/gpt-5.5"
    account = dict(conn("codex"), id="a", quota_percent=60)
    ladder, _ = make_ladder(tmp_path, [row(rid)], [account])
    chosen, _ = ladder.select(REQ, now=NOW)
    assert chosen is not None and chosen.capacity_class is CapacityClass.SUBSCRIPTION
    assert ladder.dispatch_blocker(rid, now=NOW) is None
    account.update(change)
    assert ladder.dispatch_blocker(rid, now=NOW) is not None


@pytest.mark.parametrize("terminal", ["success", "failure", "revoked", "session_failure"])
def test_codex_authorization_lasts_until_last_dispatch_finishes(
    tmp_path: Path, terminal: str
) -> None:
    rid = "codex/gpt-5.5"
    account = dict(conn("codex"), id="a", quota_percent=60)
    ladder, _ = make_ladder(tmp_path, [row(rid)], [account])
    for _ in range(2):
        chosen, _ = ladder.select(REQ, now=NOW)
        assert chosen is not None and chosen.capacity_class is CapacityClass.SUBSCRIPTION
        assert ladder.dispatch_blocker(rid, now=NOW) is None
    ladder.record_success(rid, now=NOW)
    account["id"] = "b"
    assert ladder.select(REQ, now=NOW)[0] is None  # second dispatch is still in flight
    if terminal == "success":
        ladder.record_success(rid, now=NOW)
    elif terminal == "revoked":
        assert ladder.dispatch_blocker(rid, now=NOW) is not None
    elif terminal == "session_failure":
        from verdict.orchestration.contracts import WorkerTerminal

        ladder.record_session_failure(
            rid,
            FailureClassification("verification_failed", "REROUTE", 0, "none"),
            WorkerTerminal(ok=False, model=rid),
            now=NOW,
            provenance="fixture",
        )
    else:
        ladder.record_failure(
            rid, FailureClassification("verification_failed", "REROUTE", 0, "none"), now=NOW
        )
    chosen, _ = ladder.select(REQ, now=NOW)
    assert chosen is not None and chosen.capacity_class is CapacityClass.SUBSCRIPTION
    assert ladder.dispatch_blocker(rid, now=NOW) is None


def test_codex_failure_publishes_cooldown_before_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    rid = "codex/gpt-5.5"
    account = dict(conn("codex"), id="a", quota_percent=60)
    ladder, _ = make_ladder(tmp_path, [row(rid)], [account])
    assert ladder.select(REQ, now=NOW)[0] is not None
    assert ladder.dispatch_blocker(rid, now=NOW) is None
    account["id"] = "b"
    released, resume = Event(), Event()
    release = ladder._release_codex

    def pause_after_release(route_id: str) -> None:
        release(route_id)
        released.set()
        assert resume.wait(timeout=10)

    monkeypatch.setattr(ladder, "_release_codex", pause_after_release)
    failure = FailureClassification("rate_limited", "REROUTE", 60, "provider")
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(ladder.record_failure, rid, failure, now=NOW)
        try:
            assert released.wait(timeout=10)
            replacement, _ = ladder.select(REQ, now=NOW)
            assert replacement is None or ladder.dispatch_blocker(rid, now=NOW) is not None
            # A second reader cannot rely on the original ladder's in-memory veto.
            fresh, _ = make_ladder(tmp_path, [row(rid)], [account])
            assert fresh.dispatch_blocker(rid, now=NOW) == "pool:codex"
        finally:
            resume.set()
            pending.result(timeout=10)
    assert ladder.select(REQ, now=NOW + timedelta(seconds=61))[0] is not None


def test_codex_prefix_cannot_hide_owner_cooldown(tmp_path: Path) -> None:
    import json

    rid = "codex/gpt-5.5"
    ladder, _ = make_ladder(
        tmp_path, [row(rid, owned_by="claude")], [conn("codex"), conn("claude")]
    )
    until = (NOW + timedelta(minutes=5)).isoformat()
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "health": {},
                "cooldowns": {"provider:claude": {"until": until, "category": "permission"}},
            }
        )
    )
    assert ladder.dispatch_blocker(rid, now=NOW) == "provider:claude"
    assert ladder.select(REQ, now=NOW)[0] is None


class TestDiscovered:
    def test_opaque_routers_skipped(self, tmp_path: Path) -> None:
        rows = [
            row("auto/best-coding"),
            row("combo/mix"),
            row("router/x"),
            row("virtual/y"),
            row("magic/blend", owned_by="combo"),
            row("cc/claude-sonnet-5", owned_by="claude"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        verdicts = ladder.evaluate(REQ, now=NOW)
        assert [v.route_id for v in verdicts] == ["cc/claude-sonnet-5"]


class TestEntitled:
    def test_missing_connection_fails(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [])
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.ENTITLED
        assert v.reason == "no_active_account"
        assert v.reached is EligibilityStage.DISCOVERED

    def test_inactive_connection_fails(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude", active=False)]
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.ENTITLED
        assert v.reason == "no_active_account"

    def test_free_suffix_without_connection_stays_unknown(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(tmp_path, [row("openrouter/model:free")], [])
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.ENTITLED
        assert v.reason == "no_active_account"
        assert v.capacity_class is CapacityClass.UNKNOWN
        assert v.capacity_evidence == "no_connection"

    def test_harness_visibility_gate(self, tmp_path: Path) -> None:
        visible: Callable[[str], bool] = lambda r: r != "cc/claude-sonnet-5"  # noqa: E731
        ladder, _ = make_ladder(
            tmp_path,
            [row("cc/claude-sonnet-5", owned_by="claude")],
            [conn("claude")],
            harness_visible=visible,
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.ENTITLED
        assert v.reason == "not_harness_visible"


class TestHealthy:
    def test_evaluate_never_probes(self, tmp_path: Path) -> None:
        ladder, probe = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")]
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert probe.calls == []
        assert v.failed_stage is None
        assert v.reason == "unprobed"
        assert v.reached is EligibilityStage.ENTITLED  # not yet HEALTHY, not failed

    def test_cached_unhealthy_fails_with_category(self, tmp_path: Path) -> None:
        probe = FakeProbe(
            {"cc/claude-sonnet-5": HealthResult(healthy=False, category="authentication")}
        )
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")], probe
        )
        selected, _ = ladder.select(REQ, now=NOW)
        assert selected is None
        # a later evaluate() must see the cached probe failure, without probing
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.HEALTHY
        assert v.reason == "authentication"
        assert probe.calls == ["cc/claude-sonnet-5"]

    def test_stale_health_is_reprobed_on_select(self, tmp_path: Path) -> None:
        ladder, probe = make_ladder(
            tmp_path,
            [row("cc/claude-sonnet-5", owned_by="claude")],
            [conn("claude")],
            healthy_ttl_seconds=300,
        )
        selected, _ = ladder.select(REQ, now=NOW)
        assert selected is not None and probe.calls == ["cc/claude-sonnet-5"]
        later = NOW + timedelta(seconds=301)
        selected, _ = ladder.select(REQ, now=later)
        assert selected is not None
        assert probe.calls == ["cc/claude-sonnet-5", "cc/claude-sonnet-5"]


class TestAvailable:
    def test_cooldown_from_retry_after(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")]
        )
        failure = FailureClassification(
            category="rate_limited", action="REROUTE", cooldown_seconds=90.0, scope="route"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        v = by_route(ladder.evaluate(REQ, now=NOW + timedelta(seconds=89)))["cc/claude-sonnet-5"]
        assert v.failed_stage is EligibilityStage.AVAILABLE
        assert v.cooldown_until == (NOW + timedelta(seconds=90)).isoformat()

    def test_category_default_cooldown_when_no_retry_after(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")]
        )
        failure = FailureClassification(
            category="quota_exhausted", action="REROUTE", cooldown_seconds=0.0, scope="route"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        v = ladder.evaluate(REQ, now=NOW + timedelta(seconds=3599))[0]
        assert v.failed_stage is EligibilityStage.AVAILABLE
        assert v.cooldown_until == (NOW + timedelta(seconds=3600)).isoformat()

    def test_provider_scope_cooldown_hits_sibling_routes(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cc/claude-haiku-5", owned_by="claude"),
            row("cx/gpt-6-codex", owned_by="codex"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude"), conn("codex")])
        failure = FailureClassification(
            category="quota_exhausted", action="REROUTE", cooldown_seconds=0.0, scope="provider"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        verdicts = by_route(ladder.evaluate(REQ, now=NOW + timedelta(seconds=10)))
        # sibling route of the same provider is also cooled down
        assert verdicts["cc/claude-haiku-5"].failed_stage is EligibilityStage.AVAILABLE
        assert verdicts["cc/claude-haiku-5"].reason == "cooldown:pool"
        # a different provider is unaffected
        assert verdicts["cx/gpt-6-codex"].failed_stage is None

    def test_cooldown_expiry_readmits_route(self, tmp_path: Path) -> None:
        ladder, _probe = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")]
        )
        failure = FailureClassification(
            category="rate_limited", action="REROUTE", cooldown_seconds=60.0, scope="route"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        assert ladder.select(REQ, now=NOW + timedelta(seconds=30))[0] is None
        selected, _ = ladder.select(REQ, now=NOW + timedelta(seconds=61))
        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"

    def test_connection_rate_limited_until_blocks(self, tmp_path: Path) -> None:
        until = (NOW + timedelta(seconds=120)).isoformat()
        ladder, _ = make_ladder(
            tmp_path,
            [row("cc/claude-sonnet-5", owned_by="claude")],
            [conn("claude", rate_limited_until={"default": until})],
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.AVAILABLE
        assert v.reason == "provider_rate_limited"
        assert v.cooldown_until == until


class TestTaskEligible:
    def test_missing_tool_capability(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude", tools=False)], [conn("claude")]
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.TASK_ELIGIBLE
        assert v.reason == "missing_capability:tools"

    def test_reasoning_capability_required(self, tmp_path: Path) -> None:
        req = TaskRequirements(required_capabilities=frozenset({"tools", "reasoning"}))
        ladder, _ = make_ladder(
            tmp_path,
            [row("cc/claude-sonnet-5", owned_by="claude", reasoning=False)],
            [conn("claude")],
        )
        v = ladder.evaluate(req, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.TASK_ELIGIBLE
        assert v.reason == "missing_capability:reasoning"

    def test_insufficient_context(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path,
            [row("cc/claude-sonnet-5", owned_by="claude", context=8_000)],
            [conn("claude")],
        )
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is EligibilityStage.TASK_ELIGIBLE
        assert v.reason == "insufficient_context"

    def test_metered_frontier_allowed_for_ordinary_work(self, tmp_path: Path) -> None:
        rows = [row("cx/gpt-6-sol", owned_by="codex")]
        ladder, probe = make_ladder(tmp_path, rows, [conn("codex", auth="apikey", plan="pay")])
        v = ladder.evaluate(REQ, now=NOW)[0]
        assert v.failed_stage is None and v.rank == 0
        assert probe.calls == []
        worthy = TaskRequirements(frontier_worthy=True)
        assert ladder.evaluate(worthy, now=NOW)[0].failed_stage is None

    def test_prepaid_frontier_is_an_allowed_fallback(self, tmp_path: Path) -> None:
        # Subscription frontier costs nothing extra per call: not restricted.
        rows = [row("kr/claude-opus-5.5", owned_by="kiro")]
        ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
        assert ladder.evaluate(REQ, now=NOW)[0].failed_stage is None

    def test_prepaid_frontier_never_beats_a_cheaper_sufficient_route(self, tmp_path: Path) -> None:
        rows = [
            row("kr/claude-opus-5.5", owned_by="kiro"),
            row("kr/claude-haiku-4.5", owned_by="kiro"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
        chosen, _ = ladder.select(REQ, now=NOW)
        assert chosen is not None and chosen.route_id == "kr/claude-haiku-4.5"

    def test_declared_frontier_tier_does_not_trigger_spend_guard(self, tmp_path: Path) -> None:
        rows = [{**row("cx/new-frontier", owned_by="codex"), "capability_tier": 0}]
        ladder, _ = make_ladder(tmp_path, rows, [conn("codex", auth="apikey", plan="pay")])
        verdict = ladder.evaluate(REQ, now=NOW)[0]
        assert verdict.failed_stage is None and verdict.rank == 0

    def test_exclude_families_for_reviewer_independence(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cx/gpt-6-codex", owned_by="codex"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude"), conn("codex")])
        req = TaskRequirements(exclude_families=frozenset({"claude"}))
        verdicts = by_route(ladder.evaluate(req, now=NOW))
        assert verdicts["cc/claude-sonnet-5"].reason == "excluded_family"
        assert verdicts["cc/claude-sonnet-5"].failed_stage is EligibilityStage.TASK_ELIGIBLE
        assert verdicts["cx/gpt-6-codex"].failed_stage is None

    def test_kc_free_worker_excludes_openrouter_free_reviewer(self, tmp_path: Path) -> None:
        rows = [
            row("kc/cohere/north-mini-code:free", owned_by="kilocode"),
            row("openrouter/cohere/north-mini-code:free", owned_by="openrouter"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("kilocode"), conn("openrouter")])
        req = TaskRequirements(exclude_routes=frozenset({"kc/cohere/north-mini-code:free"}))
        verdicts = by_route(ladder.evaluate(req, now=NOW))
        assert verdicts["kc/cohere/north-mini-code:free"].reason == "excluded_route"
        assert verdicts["openrouter/cohere/north-mini-code:free"].reason == "excluded_family"

    def test_exclude_routes(self, tmp_path: Path) -> None:
        ladder, _ = make_ladder(
            tmp_path, [row("cc/claude-sonnet-5", owned_by="claude")], [conn("claude")]
        )
        req = TaskRequirements(exclude_routes=frozenset({"cc/claude-sonnet-5"}))
        assert ladder.evaluate(req, now=NOW)[0].reason == "excluded_route"

    def test_effort_suffix_duplicate_skipped_only_with_base(self, tmp_path: Path) -> None:
        rows = [
            row("cx/gpt-6-codex", owned_by="codex"),
            row("cx/gpt-6-codex-high", owned_by="codex"),
            row("zz/solo-model-max", owned_by="zz"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("codex"), conn("zz")])
        verdicts = by_route(ladder.evaluate(REQ, now=NOW))
        assert verdicts["cx/gpt-6-codex-high"].reason == "effort_duplicate"
        assert verdicts["cx/gpt-6-codex"].failed_stage is None
        assert verdicts["zz/solo-model-max"].failed_stage is None  # no base id exists


class TestCapacityAndRanking:
    def test_capacity_class_from_evidence(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("gl/glm-5", owned_by="glm", pricing={"input": 0.0, "output": 0.0}),
            row("op/qwen3-coder", owned_by="openrouter"),
            row("mm/minimax-m2", owned_by="minimax"),
        ]
        connections = [
            conn("claude", auth="oauth", plan="claude_max"),
            conn("glm", auth="apikey", plan="", free_only=True),
            conn("openrouter", auth="apikey", plan="payg"),
            conn("minimax", auth="apikey", plan="", free_only=False),
        ]
        rows[3]["pricing"] = {}
        ladder, _ = make_ladder(tmp_path, rows, connections)
        verdicts = by_route(ladder.evaluate(REQ, now=NOW))
        assert verdicts["cc/claude-sonnet-5"].capacity_class is CapacityClass.SUBSCRIPTION
        assert verdicts["gl/glm-5"].capacity_class is CapacityClass.FREE
        assert verdicts["op/qwen3-coder"].capacity_class is CapacityClass.METERED
        assert verdicts["mm/minimax-m2"].capacity_class is CapacityClass.UNKNOWN

    def test_free_route_needs_agentic_proof_and_ranks_without_price(self, tmp_path: Path) -> None:
        """Implementation workers: cheapest qualified capacity tier orders ranking.

        A health cache with a fresh agentic PASS is required for the FREE
        route to be implementation-eligible. Without it, FREE routes are
        rejected with ``no_health_cache``.
        """
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult

        rows = [
            row("op/qwen3-coder", owned_by="openrouter"),
            row("gl/glm-5", owned_by="glm", pricing={"input": 0.0, "output": 0.0}),
            row("cc/claude-sonnet-5", owned_by="claude"),
        ]
        connections = [
            conn("openrouter", auth="apikey", plan="payg"),
            conn("glm", auth="apikey", plan="free", free_only=True),
            conn("claude", auth="oauth", plan="claude_max"),
        ]
        # Provide a cache with a fresh agentic PASS for the free route.
        cache = HealthCache(tmp_path / "health-cache.json")
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "gl/glm-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        cache.save()
        ladder, _ = make_ladder(tmp_path, rows, connections, health_cache=cache)
        verdicts = ladder.evaluate(REQ, now=NOW)
        ranked = sorted((v for v in verdicts if v.rank is not None), key=lambda v: v.rank or 0)
        # D6: capacity tier orders qualified routes. Without ratings the
        # equal-tier routes tie-break on provider preference (claude); the
        # unknown-tier route ranks last.
        assert [v.route_id for v in ranked] == ["gl/glm-5", "cc/claude-sonnet-5", "op/qwen3-coder"]
        assert {v.route_id: v.capacity_class for v in ranked}["gl/glm-5"] is CapacityClass.FREE

    def test_frontier_worthy_ranks_without_price(self, tmp_path: Path) -> None:
        """Planning/controller/review: capacity order follows unchanged capability gates."""
        rows = [
            row("op/qwen3-coder", owned_by="openrouter"),
            row("gl/glm-5", owned_by="glm", pricing={"input": 0.0, "output": 0.0}),
            row("cc/claude-sonnet-5", owned_by="claude"),
        ]
        connections = [
            conn("openrouter", auth="apikey", plan="payg"),
            conn("glm", auth="apikey", plan="free", free_only=True),
            conn("claude", auth="oauth", plan="claude_max"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, connections)
        frontier_req = TaskRequirements(
            frontier_worthy=True,
            max_capability_tier=3,
            required_capabilities=frozenset({"reasoning"}),
        )
        verdicts = ladder.evaluate(frontier_req, now=NOW)
        ranked = sorted((v for v in verdicts if v.rank is not None), key=lambda v: v.rank or 0)
        # D6 applies to frontier ranking too; the capability floor still gates.
        assert [v.route_id for v in ranked] == ["gl/glm-5", "cc/claude-sonnet-5", "op/qwen3-coder"]

    def test_prefer_providers_is_configurable(self, tmp_path: Path) -> None:
        # Preference orders routes of equal capability; declare both tiers.
        rows = [
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},
            {**row("cx/gpt-6-codex", owned_by="codex"), "capability_tier": 1},
        ]
        connections = [conn("claude", plan="max"), conn("codex", plan="pro")]
        default, _ = make_ladder(tmp_path, rows, connections)
        selected, _ = default.select(REQ, now=NOW)
        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"
        flipped, _ = make_ladder(tmp_path / "flip", rows, connections, prefer_providers=("codex",))
        selected, _ = flipped.select(REQ, now=NOW)
        assert selected is not None and selected.route_id == "cx/gpt-6-codex"

    def test_at_capacity_spreads_load(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cc/claude-haiku-5", owned_by="claude"),
        ]
        loads = {"cc/claude-sonnet-5": 2}
        ladder, _ = make_ladder(
            tmp_path, rows, [conn("claude")], load=lambda r: loads.get(r, 0), max_per_route=2
        )
        selected, verdicts = ladder.select(REQ, now=NOW)
        assert selected is not None and selected.route_id == "cc/claude-haiku-5"
        assert by_route(verdicts)["cc/claude-sonnet-5"].reason == "at_capacity"

    def test_lower_load_ranks_first_within_class(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cc/claude-haiku-5", owned_by="claude"),
        ]
        loads = {"cc/claude-sonnet-5": 1}
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")], load=lambda r: loads.get(r, 0))
        req = TaskRequirements(coding=False)
        selected, _ = ladder.select(req, now=NOW)
        assert selected is not None and selected.route_id == "cc/claude-haiku-5"


class TestSelect:
    def test_max_probes_bound(self, tmp_path: Path) -> None:
        rows = [row(f"pp/model-{i:02d}", owned_by="pp") for i in range(6)]
        probe = FakeProbe({r["id"]: HealthResult(healthy=False, category="timeout") for r in rows})
        ladder, _ = make_ladder(tmp_path, rows, [conn("pp")], probe, max_probes_per_select=3)
        selected, verdicts = ladder.select(REQ, now=NOW)
        assert selected is None
        assert len(probe.calls) == 3
        reasons = {v.reason for v in verdicts}
        assert "probe_budget_exhausted" in reasons

    def test_select_skips_unhealthy_and_picks_next(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cx/gpt-6-codex", owned_by="codex"),
        ]
        probe = FakeProbe(
            {
                "cc/claude-sonnet-5": HealthResult(
                    healthy=False, category="rate_limited", retry_after_seconds=42.0
                )
            }
        )
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude"), conn("codex")], probe)
        selected, verdicts = ladder.select(REQ, now=NOW)
        assert selected is not None and selected.route_id == "cx/gpt-6-codex"
        assert selected.reached is EligibilityStage.SELECTED
        failed = by_route(verdicts)["cc/claude-sonnet-5"]
        assert failed.failed_stage is EligibilityStage.HEALTHY
        assert failed.reason == "rate_limited"
        # retry_after drove the persisted cooldown
        until = (NOW + timedelta(seconds=42)).isoformat()
        v = by_route(ladder.evaluate(REQ, now=NOW + timedelta(seconds=10)))["cc/claude-sonnet-5"]
        assert v.cooldown_until == until

    def test_lease_held_fresh_healthy_launchable_route_selected_zero_probes(
        self, tmp_path: Path
    ) -> None:
        """Lease held + a fresh healthy launchable route -> select returns it, zero probe calls."""

        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult
        from verdict.orchestration.verified_refresh import _JobLock
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        # Provide a fresh healthy probe result for the route
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        cache.save()

        # Create a passport store at the default path (under tmp_path, pinned by _state_in_tmp)
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=1),
            last_verified_timestamp=NOW - timedelta(minutes=1),
            expires_at=NOW + timedelta(minutes=10),
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=1),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=5),
            finished_at=NOW,
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        # Acquire the lease
        lock = _JobLock(tmp_path / "verified-refresh.lock")
        assert lock.acquire()
        try:
            probe = FakeProbe()
            ladder, _ = make_ladder(tmp_path, rows, connections, probe, health_cache=cache)
            selected, verdicts = ladder.select(REQ, now=NOW)
        finally:
            lock.release()

        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"
        assert selected.reached is EligibilityStage.SELECTED
        assert selected.reason == "selected"
        assert probe.calls == [], (
            "no probe calls should be made when lease is held and route is fresh"
        )
        # The verdict should show selected
        v = by_route(verdicts)["cc/claude-sonnet-5"]
        assert v.reason == "selected"

    def test_lease_held_only_route_needing_probe_returns_none_lease_held_reason(
        self, tmp_path: Path
    ) -> None:
        """Lease held + only a route that needs a probe -> no probe, chosen is None, reason is 'lease_held'."""
        from verdict.orchestration.health_cache import HealthCache
        from verdict.orchestration.verified_refresh import _JobLock

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        cache.save()  # Empty cache - route needs probe

        # Acquire the lease
        lock = _JobLock(tmp_path / "verified-refresh.lock")
        assert lock.acquire()
        try:
            probe = FakeProbe()
            ladder, _ = make_ladder(tmp_path, rows, connections, probe, health_cache=cache)
            selected, verdicts = ladder.select(REQ, now=NOW)
        finally:
            lock.release()

        assert selected is None, "no route should be chosen when all need probes and lease is held"
        assert probe.calls == [], "no probe calls should be made when lease is held"
        v = by_route(verdicts)["cc/claude-sonnet-5"]
        assert v.reason == "lease_held", f"expected 'lease_held', got '{v.reason}'"
        assert (
            v.failed_stage is EligibilityStage.HEALTHY
            or v.failed_stage is EligibilityStage.AVAILABLE
        )

    def test_lease_not_held_behaviour_unchanged(self, tmp_path: Path) -> None:
        """Lease not held -> behaviour unchanged (existing tests stay green)."""
        from verdict.orchestration.health_cache import HealthCache

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        cache.save()

        # Do NOT acquire the lease
        probe = FakeProbe({"cc/claude-sonnet-5": HealthResult(healthy=True, category="")})
        ladder, _ = make_ladder(tmp_path, rows, connections, probe, health_cache=cache)
        selected, _verdicts = ladder.select(REQ, now=NOW)

        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"
        assert selected.reached is EligibilityStage.SELECTED
        assert probe.calls == ["cc/claude-sonnet-5"], "probe should be called when lease not held"

    def test_read_only_mode_selects_valid_but_old_passport_zero_probes(
        self, tmp_path: Path
    ) -> None:
        """Read-only (no-confirm) mode selects a route with valid passport older than 10 min, zero probes."""
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        # Provide a fresh healthy probe result for the route
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        cache.save()

        # Create a passport store with a passport that is VALID but qualified_at is 30 min old
        # (older than the 10-minute PERMIT_PROOF_MAX_VALIDITY_SECONDS)
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=30),  # 30 min old - older than 10 min window
            last_verified_timestamp=NOW - timedelta(minutes=30),
            expires_at=NOW + timedelta(minutes=10),  # Not expired
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=30),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=35),
            finished_at=NOW - timedelta(minutes=30),
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        # Read-only mode: max_probes_per_select=0, read_only=True
        probe = FakeProbe()
        ladder, _ = make_ladder(
            tmp_path,
            rows,
            connections,
            probe,
            health_cache=cache,
            max_probes_per_select=0,
            read_only=True,
        )
        selected, _verdicts = ladder.select(REQ, now=NOW)

        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"
        assert selected.reached is EligibilityStage.SELECTED
        assert selected.reason == "selected"
        assert probe.calls == [], (
            "no probe calls should be made in read-only mode with valid passport"
        )

    def test_read_only_mode_skips_expired_passport_with_named_reason(self, tmp_path: Path) -> None:
        """Read-only mode skips expired passport with a reason naming the condition, not probe_budget_exhausted."""
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        cache.save()

        # Create a passport store with an EXPIRED passport
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=30),
            last_verified_timestamp=NOW - timedelta(minutes=30),
            expires_at=NOW - timedelta(minutes=5),  # EXPIRED
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=30),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=35),
            finished_at=NOW - timedelta(minutes=30),
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        probe = FakeProbe()
        ladder, _ = make_ladder(
            tmp_path,
            rows,
            connections,
            probe,
            health_cache=cache,
            max_probes_per_select=0,
            read_only=True,
        )
        selected, verdicts = ladder.select(REQ, now=NOW)

        assert selected is None, "expired passport should not be selected in read-only mode"
        assert probe.calls == [], "no probe calls in read-only mode"
        v = by_route(verdicts)["cc/claude-sonnet-5"]
        # The reason should name the condition (expired passport), not probe_budget_exhausted
        assert v.reason != "probe_budget_exhausted", f"expected named reason, got '{v.reason}'"
        assert "expired" in v.reason.lower() or "stale" in v.reason.lower(), (
            f"reason should mention expired/stale, got '{v.reason}'"
        )

    def test_normal_mode_unchanged_requires_fresh_proof(self, tmp_path: Path) -> None:
        """Normal mode (confirm allowed) still requires fresh proof within 10 minutes."""
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        cache.save()

        # Create a passport store with a passport that is VALID but qualified_at is 30 min old
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=30),  # 30 min old
            last_verified_timestamp=NOW - timedelta(minutes=30),
            expires_at=NOW + timedelta(minutes=10),  # Not expired
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=30),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=35),
            finished_at=NOW - timedelta(minutes=30),
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        # Normal mode: max_probes_per_select=8 (default), read_only=False (default)
        probe = FakeProbe({"cc/claude-sonnet-5": HealthResult(healthy=True, category="")})
        ladder, _ = make_ladder(
            tmp_path,
            rows,
            connections,
            probe,
            health_cache=cache,
            # max_probes_per_select defaults to 8
            # read_only defaults to False
        )
        selected, _verdicts = ladder.select(REQ, now=NOW)

        # In normal mode, the old passport should trigger a probe
        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"
        assert probe.calls == ["cc/claude-sonnet-5"], (
            "probe should be called in normal mode for old passport"
        )

    def test_read_only_mode_skips_passport_superseded_by_newer_negative_evidence(
        self, tmp_path: Path
    ) -> None:
        """Read-only mode skips a passport with newer negative health evidence, reason is passport_superseded."""
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import (
            CATEGORY_OK,
            CATEGORY_RATE_LIMITED,
            HealthCache,
            ProbeResult,
            default_cache_path,
        )
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        # Use the default health cache path so passport_confirmation sees the negative evidence
        cache = HealthCache(default_cache_path())
        # Provide a fresh healthy probe result for the route
        checked = NOW - timedelta(seconds=60)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            checked,
        )
        # Add newer negative evidence (rate limited) that supersedes the passport
        newer_negative = NOW - timedelta(seconds=10)
        cache.record(
            "cc/claude-sonnet-5",
            ProbeResult(
                category=CATEGORY_RATE_LIMITED,
                chat_ok=False,
                tool_ok=False,
                probe_class="agentic",
                agentic_ok=False,
            ),
            newer_negative,
        )
        cache.save()

        # Create a passport store with a VALID passport (not expired, authorized, eligible)
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=30),
            last_verified_timestamp=NOW - timedelta(minutes=30),
            expires_at=NOW + timedelta(minutes=10),
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=30),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=35),
            finished_at=NOW - timedelta(minutes=30),
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        # Read-only mode: the passport is valid but superseded by newer negative evidence
        probe = FakeProbe()
        ladder, _ = make_ladder(
            tmp_path,
            rows,
            connections,
            probe,
            health_cache=cache,
            max_probes_per_select=0,
            read_only=True,
        )
        selected, verdicts = ladder.select(REQ, now=NOW)

        assert selected is None, "superseded passport should not be selected in read-only mode"
        assert probe.calls == [], "no probe calls in read-only mode"
        v = by_route(verdicts)["cc/claude-sonnet-5"]
        # Newer negative evidence excludes the route where normal mode does (at
        # HEALTHY); read-only mode must not re-admit it from the old passport.
        assert v.failed_stage is EligibilityStage.HEALTHY
        assert v.reason == "rate_limited", f"expected 'rate_limited', got '{v.reason}'"

    def test_read_only_mode_lease_held_wins(self, tmp_path: Path) -> None:
        """Read-only mode with lease held returns lease_held reason, not passport_invalid."""
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.health_cache import HealthCache
        from verdict.orchestration.verified_refresh import _JobLock
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        connections = [conn("claude")]
        cache = HealthCache(tmp_path / "health.json")
        cache.save()  # Empty cache - route needs probe

        # Create a passport store with a VALID passport
        passport_store_path = default_state_path()
        passport_store_path.parent.mkdir(parents=True, exist_ok=True)
        passport = ModelPassport(
            provider="claude",
            model_id="cc/claude-sonnet-5",
            auth_state="authorized",
            availability_state="eligible",
            qualified_at=NOW - timedelta(minutes=30),
            last_verified_timestamp=NOW - timedelta(minutes=30),
            expires_at=NOW + timedelta(minutes=10),
        )
        proof_result = ProofResult(
            identity_id="cc/claude-sonnet-5",
            provider="claude",
            status=STATUS_HEALTHY,
            proved_at=NOW - timedelta(minutes=30),
            latency_ms=100,
            passport=passport,
        )
        cycle = ProveAtRestCycle(
            cycle_id="test-cycle",
            started_at=NOW - timedelta(minutes=35),
            finished_at=NOW - timedelta(minutes=30),
            results=(proof_result,),
        )
        store = ProveAtRestStore(path=passport_store_path)
        store.write(cycle)

        # Acquire the lease
        lock = _JobLock(tmp_path / "verified-refresh.lock")
        assert lock.acquire()
        try:
            probe = FakeProbe()
            ladder, _ = make_ladder(
                tmp_path,
                rows,
                connections,
                probe,
                health_cache=cache,
                max_probes_per_select=0,
                read_only=True,
            )
            selected, verdicts = ladder.select(REQ, now=NOW)
        finally:
            lock.release()

        assert selected is None, "no route should be chosen when lease is held"
        assert probe.calls == [], "no probe calls when lease is held"
        v = by_route(verdicts)["cc/claude-sonnet-5"]
        assert v.reason == "lease_held", f"expected 'lease_held', got '{v.reason}'"

    def test_read_only_mode_does_not_reject_unpassported_route_at_available(
        self, tmp_path: Path
    ) -> None:
        """Regression (PR #1061 f1f7fea2): a healthy route with no passport row.

        Live shape: ``passport_confirmation`` returns ``{"identity_id": ..., "fresh":
        False, "reason": "no_passport"}`` with no ``auth_state``. Main lets such a
        route reach TASK_ELIGIBLE (then probe_budget_exhausted under --no-confirm);
        f1f7fea2 rejected it at AVAILABLE as ``passport_unauthorized``.
        """
        from verdict.admit_prove_confirm import passport_confirmation
        from verdict.orchestration.health_cache import CATEGORY_OK, HealthCache, ProbeResult

        route = "openrouter/vendor/model-x:free"
        rows = [row(route, owned_by="openrouter")]
        cache = HealthCache(tmp_path / "health.json")
        cache.record(
            route,
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            NOW - timedelta(seconds=60),
        )
        cache.save()
        assert passport_confirmation([route], now=NOW)["passport"] == [
            {"identity_id": route, "fresh": False, "reason": "no_passport"}
        ]

        def run(read_only: bool) -> Any:
            ladder, probe = make_ladder(
                tmp_path,
                rows,
                [conn("openrouter")],
                FakeProbe(),
                health_cache=cache,
                max_probes_per_select=0,
                read_only=read_only,
            )
            selected, verdicts = ladder.select(REQ, now=NOW)
            assert selected is None and probe.calls == []
            return by_route(verdicts)[route]

        baseline, read_only = run(False), run(True)
        assert baseline.failed_stage is None
        assert read_only.failed_stage is baseline.failed_stage
        assert read_only.reached is baseline.reached
        assert read_only.reason == "passport_missing"

    def test_read_only_valid_proof_is_the_seed_and_ladder_test(self, tmp_path: Path) -> None:
        """build_selector seeds --no-confirm admission from read_only_valid_proof.

        Catches: the seed using the 10-minute passport_confirmation set, which left a
        valid 30-minute-old passport unlaunchable live (admitted_unverified). Only
        the permit window is waived: expired, unauthorized and superseded stay out.
        """
        from verdict.model_passports import ModelPassport
        from verdict.orchestration.eligibility import read_only_valid_proof
        from verdict.orchestration.health_cache import (
            CATEGORY_RATE_LIMITED,
            HealthCache,
            ProbeResult,
            default_cache_path,
        )
        from verdict.prove_at_rest_legacy import (
            STATUS_HEALTHY,
            ProofResult,
            ProveAtRestCycle,
            ProveAtRestStore,
            default_state_path,
        )

        def result(route: str, *, expires: timedelta, auth: str = "authorized") -> ProofResult:
            qualified = NOW - timedelta(minutes=30)
            return ProofResult(
                identity_id=route,
                provider="claude",
                status=STATUS_HEALTHY,
                proved_at=qualified,
                latency_ms=100,
                passport=ModelPassport(
                    provider="claude",
                    model_id=route,
                    auth_state=auth,
                    availability_state="eligible",
                    qualified_at=qualified,
                    last_verified_timestamp=qualified,
                    expires_at=NOW + expires,
                ),
            )

        results = (
            result("cc/valid-old", expires=timedelta(minutes=10)),
            result("cc/expired", expires=timedelta(minutes=-5)),
            result("cc/unauthorized", expires=timedelta(minutes=10), auth="unauthorized"),
            result("cc/superseded", expires=timedelta(minutes=10)),
        )
        path = default_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        ProveAtRestStore(path=path).write(
            ProveAtRestCycle(
                cycle_id="c",
                started_at=NOW - timedelta(minutes=35),
                finished_at=NOW - timedelta(minutes=30),
                results=results,
            )
        )
        cache = HealthCache(default_cache_path())
        cache.record(
            "cc/superseded",
            ProbeResult(category=CATEGORY_RATE_LIMITED, chat_ok=False, tool_ok=False),
            NOW - timedelta(seconds=10),
        )
        cache.save()

        ids = [r.identity_id for r in results] + ["cc/no-passport"]
        assert set(read_only_valid_proof(ids, now=NOW)) == {"cc/valid-old"}


class TestPersistence:
    def test_state_round_trip(self, tmp_path: Path) -> None:
        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        ladder, _probe = make_ladder(tmp_path, rows, [conn("claude")])
        selected, _ = ladder.select(REQ, now=NOW)
        assert selected is not None
        failure = FailureClassification(
            category="rate_limited", action="REROUTE", cooldown_seconds=300.0, scope="route"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        # a brand-new ladder instance sees the persisted cooldown and health
        reloaded, probe2 = make_ladder(tmp_path, rows, [conn("claude")])
        v = reloaded.evaluate(REQ, now=NOW + timedelta(seconds=10))[0]
        assert v.failed_stage is not None
        assert v.cooldown_until == (NOW + timedelta(seconds=300)).isoformat()
        assert probe2.calls == []
        assert not (tmp_path / "state.json.tmp").exists()

    def test_record_success_clears_cooldown(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("claude/claude-sonnet-5", owned_by="claude"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        failure = FailureClassification(
            category="rate_limited", action="REROUTE", cooldown_seconds=300.0, scope="route"
        )
        ladder.record_failure("cc/claude-sonnet-5", failure, now=NOW)
        assert ladder.dispatch_blocker("cc/claude-sonnet-5", now=NOW) == "route:cc/claude-sonnet-5"
        ladder.record_success("cc/claude-sonnet-5", now=NOW + timedelta(seconds=5))
        assert ladder.dispatch_blocker("cc/claude-sonnet-5", now=NOW) is None
        selected, _ = ladder.select(REQ, now=NOW + timedelta(seconds=6))
        assert selected is not None and selected.route_id == "cc/claude-sonnet-5"


class TestSummary:
    def test_summary_counts_per_stage(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cx/gpt-6-codex", owned_by="codex"),
            row("zz/orphan-model", owned_by="zz"),
            row("cc/claude-opus-5", owned_by="claude"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude"), conn("codex")])
        selected, _ = ladder.select(REQ, now=NOW)
        assert selected is not None
        summary = ladder.summary()
        assert summary["discovered"] == 4
        assert summary["entitled"] == 3  # zz has no account
        assert summary["healthy"] >= 1  # the selected route was probed healthy
        assert summary["eligible"] >= 1
        assert set(summary) == {"discovered", "entitled", "healthy", "available", "eligible"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_dispatch_blocker_reads_cooldowns_written_after_selection(tmp_path: Path) -> None:
    """BOD-223: a cooldown persisted by another writer after load blocks dispatch."""
    import json

    ladder, _ = make_ladder(tmp_path, [row("cc/a"), row("kr/b")], [])
    assert ladder.dispatch_blocker("cc/a", now=NOW) is None
    until = (NOW + timedelta(minutes=10)).isoformat()
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "health": {},
                "cooldowns": {"provider:cc": {"until": until, "category": "rate_limited"}},
            }
        )
    )
    assert ladder.dispatch_blocker("cc/a", now=NOW) == "provider:cc"
    assert ladder.dispatch_blocker("kr/b", now=NOW) is None
    # Expired evidence does not block.
    assert ladder.dispatch_blocker("cc/a", now=NOW + timedelta(hours=1)) is None


class TestDynamicAssignment:
    """BOD-271: the cheapest SUFFICIENT route wins; insufficient routes are dropped."""

    ROWS = (
        row("cc/claude-opus-5", owned_by="claude"),  # tier 0 (frontier)
        {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 2},  # declared
        row("cc/claude-haiku-5", owned_by="claude"),  # tier 3 (small)
    )

    def _select(self, tmp_path: Path, req: TaskRequirements) -> tuple[str | None, dict[str, Any]]:
        ladder, _ = make_ladder(tmp_path, list(self.ROWS), [conn("claude")])
        chosen, verdicts = ladder.select(req, now=NOW)
        return (chosen.route_id if chosen else None), by_route(verdicts)

    def test_cheaper_sufficient_beats_unnecessary_premium(self, tmp_path: Path) -> None:
        low_risk = TaskRequirements.for_node(
            WorkNode(
                "a",
                "rename a helper",
                owned_files=("x.py",),
                verification_command=("true",),
                risk="low",
            )
        )
        chosen, _ = self._select(tmp_path, replace(low_risk, frontier_worthy=True))
        # Cheapest sufficient first: for a tier-3 task (low risk), haiku (tier 3,
        # slack=0) beats sonnet (tier 2, slack=1) and opus (tier 0, slack=3).
        assert chosen == "cc/claude-haiku-5"

    def test_insufficient_cheap_route_is_dropped_before_ranking(self, tmp_path: Path) -> None:
        review = TaskRequirements.for_node(WorkNode("r", "review", kind=NodeKind.REVIEW))
        chosen, verdicts = self._select(tmp_path, review)
        assert verdicts["cc/claude-haiku-5"].failed_stage is EligibilityStage.TASK_ELIGIBLE
        assert verdicts["cc/claude-haiku-5"].reason == "insufficient_capability"
        assert verdicts["cc/claude-sonnet-5"].reason == "insufficient_capability"
        assert chosen == "cc/claude-opus-5"

    def test_different_work_units_get_different_models_from_same_inventory(
        self, tmp_path: Path
    ) -> None:
        bounded = TaskRequirements.for_node(
            WorkNode(
                "a", "fix typo", owned_files=("x.py",), verification_command=("true",), risk="low"
            )
        )
        medium = TaskRequirements.for_node(
            WorkNode(
                "b",
                "refactor module",
                owned_files=("x.py",),
                verification_command=("true",),
                risk="medium",
            )
        )
        high = TaskRequirements.for_node(
            WorkNode(
                "c",
                "security change",
                owned_files=("x.py",),
                verification_command=("true",),
                risk="high",
            )
        )
        picks = {
            name: self._select(tmp_path / name, replace(req, frontier_worthy=True))[0]
            for name, req in (("a", bounded), ("b", medium), ("c", high))
        }
        # Cheapest sufficient first (slack before rating). For low-risk (tier-3
        # task) haiku (slack=0) wins; for medium-risk (tier-2 task) haiku is
        # insufficient and sonnet (slack=0) wins; for high-risk (tier-1 task)
        # only opus passes, so opus wins.
        assert picks == {
            "a": "cc/claude-haiku-5",
            "b": "cc/claude-sonnet-5",
            "c": "cc/claude-opus-5",
        }

    def test_declared_tier_outranks_name_heuristics(self, tmp_path: Path) -> None:
        rows = [
            {**row("kr/mystery-large", owned_by="kiro"), "capability_tier": 1},
            row("kr/claude-haiku-5", owned_by="kiro"),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
        req = TaskRequirements.for_node(
            WorkNode("c", "x", owned_files=("x.py",), verification_command=("true",), risk="high")
        )
        chosen, verdicts = ladder.select(req, now=NOW)
        assert chosen is not None and chosen.route_id == "kr/mystery-large"
        assert by_route(verdicts)["kr/claude-haiku-5"].reason == "insufficient_capability"

    def test_equal_tier_ignores_metered_price(self, tmp_path: Path) -> None:
        rows = [
            row("cx/gpt-5.4", owned_by="codex", pricing={"input": 5.0, "output": 15.0}),
            row("cx/gpt-5.4-alt", owned_by="codex", pricing={"input": 1.0, "output": 3.0}),
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("codex", auth="apikey", plan="pay")])
        chosen, _ = ladder.select(TaskRequirements(), now=NOW)
        # Price is excluded: equal routes fall through to the route_id tie-break.
        assert chosen is not None and chosen.route_id == "cx/gpt-5.4"


class TestCheapestSufficientFirst:
    """Slack-before-rating: cheapest route that meets the tier floor wins first."""

    def test_tier_1_subscription_beats_tier_0_for_tier_1_task(self, tmp_path: Path) -> None:
        """For a task requiring tier <= 1, tier-1 (slack=0) beats tier-0 (slack=1)."""
        rows = [
            {**row("cc/claude-opus-5", owned_by="claude"), "capability_tier": 0},  # slack=1
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},  # slack=0
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        req = TaskRequirements(max_capability_tier=1)
        chosen, verdicts = ladder.select(req, now=NOW)
        assert chosen is not None and chosen.route_id == "cc/claude-sonnet-5", (
            "tier-1 route (slack=0) must beat tier-0 route (slack=1) for a tier-1 task"
        )
        rc = by_route(verdicts)
        assert rc["cc/claude-sonnet-5"].rank_components is not None
        assert rc["cc/claude-sonnet-5"].rank_components["slack"] == 0
        assert rc["cc/claude-opus-5"].rank_components is not None
        assert rc["cc/claude-opus-5"].rank_components["slack"] == 1

    def test_tier_0_wins_after_escalation_to_ceiling_0(self, tmp_path: Path) -> None:
        """With escalation ceiling=0 the tier-1 route drops; only tier-0 survives."""
        rows = [
            {**row("cc/claude-opus-5", owned_by="claude"), "capability_tier": 0},
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        req = TaskRequirements(max_capability_tier=1, escalation_max_tier=0)
        chosen, verdicts = ladder.select(req, now=NOW)
        assert by_route(verdicts)["cc/claude-sonnet-5"].reason == "below_escalation_floor"
        assert chosen is not None and chosen.route_id == "cc/claude-opus-5"

    def test_equal_slack_ordered_by_rating(self, tmp_path: Path) -> None:
        """When two routes share slack=0, declared-tier evidence beats unknown."""
        rows = [
            # Explicit capability_tier gives rating_rank=2 (declared tier).
            {**row("kr/known-route", owned_by="kiro"), "capability_tier": 0},
            # No capability_tier in row: classifier identifies tier 0 for
            # admission, but rate_model sees declared_tier=None -> rating_rank=3.
            row("cc/claude-opus-5-5", owned_by="claude"),
        ]
        ladder, _ = make_ladder(
            tmp_path,
            rows,
            [conn("kiro"), conn("claude")],
            metadata=None,  # disable external store: no scores either route
        )
        req = TaskRequirements(max_capability_tier=0)
        chosen, verdicts = ladder.select(req, now=NOW)
        rc = by_route(verdicts)
        assert rc["kr/known-route"].rank_components["slack"] == 0
        assert rc["cc/claude-opus-5-5"].rank_components["slack"] == 0
        # Equal slack -> rating breaks the tie: declared > unknown.
        assert chosen is not None and chosen.route_id == "kr/known-route"


class TestRoleOrdering:
    """role_ordering on TaskRequirements selects cheapest-sufficient vs strongest-first."""

    def test_worker_node_picks_smallest_slack_sufficient_route(self, tmp_path: Path) -> None:
        """An implement node uses cheapest_sufficient_first: slack=0 beats slack=1.

        A tier-1 route (slack=0 for a tier-1 task) must beat a tier-0 route
        (slack=1) when role_ordering is "cheapest_sufficient_first" (the default).
        """
        rows = [
            {**row("cc/claude-opus-5", owned_by="claude"), "capability_tier": 0},  # slack=1
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},  # slack=0
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        # Default role_ordering is "cheapest_sufficient_first".
        req = TaskRequirements(max_capability_tier=1, role_ordering="cheapest_sufficient_first")
        chosen, verdicts = ladder.select(req, now=NOW)
        assert chosen is not None and chosen.route_id == "cc/claude-sonnet-5", (
            "worker node must pick the smallest-slack sufficient route (cheapest_sufficient_first)"
        )
        rc = by_route(verdicts)
        assert rc["cc/claude-sonnet-5"].rank_components is not None
        assert rc["cc/claude-sonnet-5"].rank_components["slack"] == 0
        assert (
            rc["cc/claude-sonnet-5"].rank_components["ordering_basis"]
            == "cheapest_sufficient_first"
        )

    def test_planner_node_picks_highest_rated_admitted_route(self, tmp_path: Path) -> None:
        """A planner node uses strongest_first: tier-0 beats tier-1 even when slack is worse.

        For a tier-1 max task, tier-0 (slack=1) has worse slack than tier-1 (slack=0),
        but with role_ordering="strongest_first" the tier-0 route's lower rating_rank
        wins because rating comes before slack in the sort key.
        """
        rows = [
            # tier-0: rating_rank=2 (declared tier), slack=1 for a tier-1 task.
            {**row("cc/claude-opus-5", owned_by="claude"), "capability_tier": 0},
            # tier-1: rating_rank=2 (declared tier), slack=0 for a tier-1 task.
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},
        ]
        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")])
        req = TaskRequirements(max_capability_tier=1, role_ordering="strongest_first")
        chosen, verdicts = ladder.select(req, now=NOW)
        assert chosen is not None and chosen.route_id == "cc/claude-opus-5", (
            "planner node must pick the highest-rated admitted route (strongest_first)"
        )
        rc = by_route(verdicts)
        assert rc["cc/claude-opus-5"].rank_components is not None
        assert rc["cc/claude-opus-5"].rank_components["ordering_basis"] == "strongest_first"
        # Tier-0 has slack=1 yet wins because rating comes before slack.
        assert rc["cc/claude-opus-5"].rank_components["slack"] == 1
        assert rc["cc/claude-sonnet-5"].rank_components is not None
        assert rc["cc/claude-sonnet-5"].rank_components["slack"] == 0


def test_unknown_capability_is_never_promoted_to_sufficient(tmp_path: Path) -> None:
    """BOD-271: an unrecognized model is not silently medium tier."""
    rows = [row("kr/mystery-model", owned_by="kiro")]
    ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
    medium = TaskRequirements(max_capability_tier=2)
    chosen, verdicts = ladder.select(medium, now=NOW)
    assert chosen is None
    assert by_route(verdicts)["kr/mystery-model"].reason == "unknown_capability"
    # Bounded work that accepts any tier may still use it.
    chosen, _ = ladder.select(TaskRequirements(max_capability_tier=3), now=NOW)
    assert chosen is not None and chosen.route_id == "kr/mystery-model"


@pytest.mark.parametrize(
    ("route_id", "tier"),
    [
        ("cc/claude-opus-5-5", 0),
        ("kr/claude-opus-5.5", 0),
        ("cc/claude-fable-5-1", 0),
        ("cx/gpt-6-sol", 0),
        ("cx/gpt-6-astra", 0),
        ("cx/gpt-5.6-sol", 0),
        ("kr/claude-sonnet-5", 1),
        ("kiro/claude-sonnet-5-thinking", 1),
        ("cc/claude-haiku-4-5-20251001", 3),
    ],
)
def test_current_live_families_have_known_tiers(route_id: str, tier: int) -> None:
    """Real OmniRoute route ids in use must not fall into unknown capability."""
    from verdict.classifier import classify_known

    assert classify_known(route_id) == tier


def test_unknown_capability_ranks_after_known_sufficient(tmp_path: Path) -> None:
    """For bounded work an unknown route is usable, but never beats a known one."""
    rows = [row("kr/mystery-model", owned_by="kiro"), row("kr/claude-sonnet-5", owned_by="kiro")]
    ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
    chosen, _ = ladder.select(TaskRequirements(max_capability_tier=3), now=NOW)
    assert chosen is not None and chosen.route_id == "kr/claude-sonnet-5"


# ---------------------------------------------------------------------------
# BOD-292: selection-before-dispatch refresh hook
# ---------------------------------------------------------------------------


class TestSelectionRefreshHook:
    def test_hook_receives_candidate_ids_before_probing(self, tmp_path: Path) -> None:
        rows = [
            row("cc/claude-sonnet-5", owned_by="claude"),
            row("cc/claude-opus-5", owned_by="claude"),
        ]
        seen: list[tuple[list[str], datetime]] = []

        def hook(ids, now):  # type: ignore[no-untyped-def]
            seen.append((list(ids), now))

        ladder, _probe = make_ladder(tmp_path, rows, [conn("claude")], refresh_hook=hook)
        selected, _verdicts = ladder.select(REQ, now=NOW)
        # The hook fired once with the candidate ids and the select clock.
        assert len(seen) == 1
        assert set(seen[0][0]) <= {"cc/claude-sonnet-5", "cc/claude-opus-5"}
        assert seen[0][1] == NOW
        # Selection still works and still confirms a route.
        assert selected is not None

    def test_default_behaviour_unchanged_without_hook(self, tmp_path: Path) -> None:
        rows = [row("cc/claude-sonnet-5", owned_by="claude")]
        ladder_no_hook, _ = make_ladder(tmp_path, rows, [conn("claude")])
        selected_a, _verdicts_a = ladder_no_hook.select(REQ, now=NOW)

        ladder_hook, _ = make_ladder(
            tmp_path, rows, [conn("claude")], refresh_hook=lambda ids, now: None
        )
        selected_b, _verdicts_b = ladder_hook.select(REQ, now=NOW)
        # The hook is advisory; the selected route is identical.
        assert (selected_a is None) == (selected_b is None)
        if selected_a is not None and selected_b is not None:
            assert selected_a.route_id == selected_b.route_id

    def test_hook_failure_never_breaks_selection(self, tmp_path: Path) -> None:
        rows = [row("cc/claude-sonnet-5", owned_by="claude")]

        def boom(ids, now):  # type: ignore[no-untyped-def]
            raise RuntimeError("refresh unavailable")

        ladder, _ = make_ladder(tmp_path, rows, [conn("claude")], refresh_hook=boom)
        selected, _verdicts = ladder.select(REQ, now=NOW)
        # A hook exception is swallowed; selection still proceeds.
        assert selected is not None

    def test_refresh_failed_unavailable_ids_are_not_confirmed(self, tmp_path: Path) -> None:
        ids = ("cc/claude-sonnet-5", "cc/claude-opus-5", "cc/claude-haiku-4-5")
        rows = [row(rid, owned_by="claude") for rid in ids]

        def hook(_ids: list[str], _now: datetime) -> dict[str, str]:
            return {ids[0]: "FAILED", ids[1]: "unavailable"}

        ladder, probe = make_ladder(tmp_path, rows, [conn("claude")], refresh_hook=hook)
        chosen, verdicts = ladder.select(REQ, now=NOW)
        assert chosen is not None and chosen.route_id == ids[2]
        assert set(probe.calls).isdisjoint(ids[:2])
        by_id = by_route(verdicts)
        assert by_id[ids[0]].reason == "failed"
        assert by_id[ids[1]].reason == "unavailable"


@pytest.mark.parametrize("frontier", [False, True], ids=["worker", "planner"])
@pytest.mark.parametrize("category", ["quota_exhausted", "rate_limited"])
@pytest.mark.parametrize("scope", ["route", "provider"])
def test_pool_cooldown_blocks_aliases_until_expiry(tmp_path, frontier, category, scope):
    routes = ["cc/claude-haiku", "claude/claude-haiku", "no-think/cc/claude-haiku"]
    ladder, probe = make_ladder(
        tmp_path, [row(r, owned_by="claude") for r in routes], [conn("claude")]
    )
    ladder.record_failure(
        routes[0], FailureClassification(category, "REASSIGN", 60, scope), now=NOW
    )
    req = TaskRequirements(frontier_worthy=frontier)
    for alias in routes[1:]:
        verdict = by_route(ladder.evaluate(req, now=NOW))[alias]
        if scope == "provider":
            assert ladder.dispatch_blocker(alias, now=NOW) == "pool:claude"
            assert verdict.reason == "cooldown:pool"
            assert verdict.cooldown_scope == "pool:claude"
        else:
            # The classifier can identify a model-specific quota. It must not
            # escalate that explicit route scope into credential-pool failure.
            assert ladder.dispatch_blocker(alias, now=NOW) is None
            assert verdict.failed_stage is None
        expired = NOW + timedelta(seconds=61)
        assert ladder.dispatch_blocker(alias, now=expired) is None
        assert by_route(ladder.evaluate(req, now=expired))[alias].failed_stage is None
    assert not probe.calls


@pytest.mark.parametrize(
    "category", ["model_unavailable", "bad_request", "timeout", "malformed_response", "unknown"]
)
def test_route_scoped_quality_failure_does_not_cool_pool(tmp_path, category):
    """Review B1: one bad model id or 400 must not block healthy same-pool siblings."""
    routes = ["cc/claude-haiku", "claude/claude-haiku", "cc/claude-opus"]
    ladder, _ = make_ladder(tmp_path, [row(r, owned_by="claude") for r in routes], [conn("claude")])
    ladder.record_failure(
        routes[0], FailureClassification(category, "REASSIGN", 60, "route"), now=NOW
    )
    assert ladder.dispatch_blocker(routes[0], now=NOW) is not None
    for sibling in routes[1:]:
        assert ladder.dispatch_blocker(sibling, now=NOW) is None
        assert by_route(ladder.evaluate(REQ, now=NOW))[sibling].failed_stage is None


def test_pool_exclusion_drops_aliases_not_other_backend(tmp_path):
    routes = [
        "cc/claude-haiku",
        "claude/claude-haiku",
        "no-think/cc/claude-haiku",
        "kr/claude-haiku",
    ]
    ladder, _ = make_ladder(tmp_path, [row(r, owned_by="claude") for r in routes], [conn("claude")])
    req = TaskRequirements(exclude_pools=frozenset({"claude"}))
    verdicts = by_route(ladder.evaluate(req, now=NOW))
    assert all(verdicts[r].reason == "excluded_pool" for r in routes[:3])
    assert verdicts[routes[3]].failed_stage is None


@pytest.mark.parametrize("free_tier, expected", [(2, "gl/glm-5"), (3, "cc/claude-sonnet-5")])
def test_planner_respects_capability_floor_before_cheapest_tier(tmp_path, free_tier, expected):
    ladder, _ = make_ladder(
        tmp_path,
        [
            {**row("gl/glm-5", owned_by="glm"), "capability_tier": free_tier},
            {**row("cc/claude-sonnet-5", owned_by="claude"), "capability_tier": 1},
        ],
        [conn("glm", free_only=True), conn("claude")],
    )
    choice, _ = ladder.select(
        TaskRequirements(
            frontier_worthy=True,
            max_capability_tier=2,
            required_capabilities=frozenset({"reasoning"}),
        ),
        now=NOW,
    )
    assert choice is not None and choice.route_id == expected


def test_probe_account_failure_cools_credential_aliases(tmp_path):
    routes = ["cc/claude-haiku", "claude/claude-haiku"]
    ladder, _ = make_ladder(tmp_path, [row(r, owned_by="claude") for r in routes], [conn("claude")])
    ladder._record_health(
        routes[0], HealthResult(healthy=False, category="authentication"), NOW, provider="claude"
    )
    assert ladder.dispatch_blocker(routes[1], now=NOW) == "pool:claude"


def test_concurrent_state_writes_keep_every_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-341: select() runs on worker threads, so record_* calls can overlap.
    No call may fail, and every update must survive in memory and on disk.

    All threads write at once, and a slow os.replace keeps several snapshots in
    flight. Without serialization an older snapshot can land last and drop
    other threads' updates from the persisted file.
    """
    import json
    import os
    import random
    import threading
    import time

    from verdict.orchestration import eligibility as eligibility_module

    n, rounds = 8, 5
    ladder, _ = make_ladder(tmp_path, [row("p0/model")], [conn("p0")])
    real_replace = os.replace

    def slow_replace(src: Any, dst: Any) -> None:
        time.sleep(random.uniform(0, 0.02))
        real_replace(src, dst)

    monkeypatch.setattr(eligibility_module.os, "replace", slow_replace)
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def work(t: int) -> None:
        try:
            for k in range(rounds):
                barrier.wait()
                route = f"p{t}/model-{k}"
                ladder.record_failure(
                    route, FailureClassification("rate_limited", "REASSIGN", 60, "route"), now=NOW
                )
                ladder._record_health(route, HealthResult(healthy=True, category=""), NOW)
        except BaseException as exc:  # surfaced below; a thread must not swallow it
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(t,)) for t in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    expected = {f"p{t}/model-{k}" for t in range(n) for k in range(rounds)}
    on_disk = json.loads((tmp_path / "state.json").read_text())
    for state in (ladder._state, on_disk):
        assert {f"route:{r}" for r in expected} <= set(state["cooldowns"])
        assert expected <= set(state["health"])


def test_bod407_ladder_stale_cache_rate_limit_yields_to_live_quota(tmp_path: Path) -> None:
    """BOD-407: the ladder reads the same stale provider:kiro cache cooldown."""
    from verdict.orchestration.health_cache import HealthCache, ScopedCooldown

    cache = HealthCache(tmp_path / "health-cache.json")
    cache.record_cooldown(
        ScopedCooldown(
            key="provider:kiro",
            category="rate_limited",
            checked_at=NOW - timedelta(days=4),
            until=NOW + timedelta(days=15),
            provider_id="kiro",
        )
    )
    rows = [row("kiro/claude-haiku-4.5", owned_by="kiro")]
    tested = (NOW - timedelta(minutes=10)).isoformat()
    live = {**conn("kiro"), "quota_percent": 38.1, "lastTested": tested}
    ladder, _ = make_ladder(tmp_path, rows, [live], health_cache=cache)
    verdicts = by_route(ladder.evaluate(REQ, now=NOW))
    assert verdicts["kiro/claude-haiku-4.5"].reason != "cooldown:provider"
    # A cooldown recorded after the gateway's last test still blocks.
    fresh = HealthCache(tmp_path / "fresh-cache.json")
    fresh.record_cooldown(
        ScopedCooldown(
            key="provider:kiro",
            category="rate_limited",
            checked_at=NOW - timedelta(minutes=1),
            until=NOW + timedelta(minutes=5),
            provider_id="kiro",
        )
    )
    ladder, _ = make_ladder(tmp_path, rows, [live], health_cache=fresh)
    verdicts = by_route(ladder.evaluate(REQ, now=NOW))
    assert verdicts["kiro/claude-haiku-4.5"].reason == "cooldown:provider"
    # Unmeasured quota: the cooldown still blocks.
    ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")], health_cache=cache)
    verdicts = by_route(ladder.evaluate(REQ, now=NOW))
    assert verdicts["kiro/claude-haiku-4.5"].reason == "cooldown:provider"


def test_unknown_capability_escalating_reason_pins_at_ceiling_below_3(tmp_path: Path) -> None:
    """With escalation_max_tier=2 (ceiling below 3), an unknown-tier route must be excluded
    with reason 'unknown_capability_escalating', not 'unknown_capability'.

    Before the reorder in eligibility._assess, _effective_max_tier=min(3,2)=2 < 3 caused
    the 'unknown_capability' branch to fire first, hiding the escalation context in the
    reason.  After the fix the escalation check runs first for every active ceiling value.

    Failing-first: apply this test, confirm it fails under the original order, then apply
    the eligibility fix and confirm it passes.
    """
    rows = [row("kr/mystery-model", owned_by="kiro")]
    ladder, _ = make_ladder(tmp_path, rows, [conn("kiro")])
    # ceiling=2 is below 3, so the old code would fire 'unknown_capability' first
    req = TaskRequirements(max_capability_tier=3, escalation_max_tier=2)
    _, verdicts = ladder.select(req, now=NOW)
    mystery = by_route(verdicts)["kr/mystery-model"]
    assert mystery.failed_stage == EligibilityStage.TASK_ELIGIBLE
    assert mystery.reason == "unknown_capability_escalating", (
        f"expected 'unknown_capability_escalating' but got {mystery.reason!r}; "
        "eligibility._assess must check escalation_max_tier before _effective_max_tier"
    )


def test_escalation_capacity_excluded_rejects_metered_tier0_route(tmp_path: Path) -> None:
    """A tier-0 METERED route must be rejected with reason 'escalation_capacity_excluded'
    when escalation_capacity_classes restricts to {SUBSCRIPTION, FREE}.

    The capacity class filter fires AFTER the tier check passes (tier 0 <= ceiling 0).
    It must not apply when escalation_capacity_classes is None (default; non-escalated path).

    Failing-first: before the capacity class check was added to _assess, the METERED
    tier-0 route would pass and be selected through the escalation path.
    """
    # Tier-0 METERED route: apikey auth + positive pricing → METERED capacity.
    rows = [{**row("cx/gpt-6-sol", owned_by="codex"), "capability_tier": 0}]
    ladder, _ = make_ladder(tmp_path, rows, [conn("codex", auth="apikey", plan="pay")])

    # With escalation_capacity_classes restricting to SUBSCRIPTION/FREE:
    req_escalated = TaskRequirements(
        max_capability_tier=3,
        escalation_max_tier=0,
        escalation_capacity_classes=frozenset({CapacityClass.SUBSCRIPTION, CapacityClass.FREE}),
    )
    _, verdicts = ladder.select(req_escalated, now=NOW)
    metered_route = by_route(verdicts)["cx/gpt-6-sol"]
    assert metered_route.failed_stage == EligibilityStage.TASK_ELIGIBLE, (
        f"expected TASK_ELIGIBLE but got {metered_route.failed_stage!r}"
    )
    assert metered_route.reason == "escalation_capacity_excluded", (
        f"expected 'escalation_capacity_excluded' but got {metered_route.reason!r}; "
        "METERED routes must be excluded when escalation_capacity_classes is set"
    )

    # Without the restriction (default None), the METERED tier-0 route passes.
    req_normal = TaskRequirements(max_capability_tier=3, escalation_max_tier=0)
    _, verdicts_normal = ladder.select(req_normal, now=NOW)
    metered_normal = by_route(verdicts_normal)["cx/gpt-6-sol"]
    assert metered_normal.failed_stage is None, (
        "METERED tier-0 must pass when escalation_capacity_classes is None (normal path)"
    )


def test_escalation_capacity_limit_applies_to_the_top_tier_only(tmp_path: Path) -> None:
    rows = [{**row("cx/gpt-6-sol", owned_by="codex"), "capability_tier": 1}]
    ladder, _ = make_ladder(tmp_path, rows, [conn("codex", auth="apikey", plan="pay")])

    req = TaskRequirements(
        max_capability_tier=3,
        escalation_max_tier=1,
        escalation_capacity_classes=frozenset({CapacityClass.SUBSCRIPTION, CapacityClass.FREE}),
    )
    _, verdicts = ladder.select(req, now=NOW)

    assert by_route(verdicts)["cx/gpt-6-sol"].failed_stage is None


def test_escalation_capacity_allows_subscription_tier0_route(tmp_path: Path) -> None:
    """A tier-0 SUBSCRIPTION route must pass when escalation_capacity_classes
    includes SUBSCRIPTION.

    oauth auth_type produces SUBSCRIPTION capacity.  With escalation ceiling=0
    and capacity classes {SUBSCRIPTION, FREE}, the route must reach SELECTED.

    Failing-first: if the capacity check mistakenly blocked all routes, this
    would fail even for the subscription route that should be allowed.
    """
    rows = [{**row("cc/claude-opus-5", owned_by="claude"), "capability_tier": 0}]
    ladder, _ = make_ladder(tmp_path, rows, [conn("claude", auth="oauth")])

    req = TaskRequirements(
        max_capability_tier=3,
        escalation_max_tier=0,
        escalation_capacity_classes=frozenset({CapacityClass.SUBSCRIPTION, CapacityClass.FREE}),
    )
    chosen, verdicts = ladder.select(req, now=NOW)
    sub_route = by_route(verdicts)["cc/claude-opus-5"]
    assert sub_route.failed_stage is None, (
        f"subscription tier-0 must pass escalation capacity check; got {sub_route.reason!r}"
    )
    assert chosen is not None and chosen.route_id == "cc/claude-opus-5", (
        "subscription tier-0 must be selected when escalation_capacity_classes includes SUBSCRIPTION"
    )
