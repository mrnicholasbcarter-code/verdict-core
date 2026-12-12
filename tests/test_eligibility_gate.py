"""Integration + invariant tests for issue #57 / #72 / #73 eligibility gate.

These tests prove the AC:
- Candidate filtering occurs before ranking in every route path (router, Gate,
  IntelligenceService) and no ranker can reintroduce an excluded candidate.
- Protected work fails closed when runtime truth is absent.
- The explain endpoint surfaces the complete pre-ranking eligible set and
  per-candidate exclusions from the same authority the router uses.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import verdict.intelligence as intel
from verdict.availability import AvailabilityCandidate, AvailabilityReport, AvailabilityState
from verdict.availability_cache import AvailabilityCache
from verdict.eligibility import EligibilityGate, EligibilityVerdict
from verdict.intelligence import IntelligenceService
from verdict.models import ModelInfo, ProviderConfig, RoutingDecision
from verdict.router import select_best_eligible_model, select_best_model


def _candidate(model_id: str, state: str, tier: int = 2) -> AvailabilityCandidate:
    return AvailabilityCandidate(
        model=ModelInfo(id=model_id, provider=model_id.split("/", 1)[0], capability_tier=tier),
        state=AvailabilityState(state),
        reasons=(f"probe:{state}",),
        source="verdict:probe",
    )


def _report(*states: tuple[str, str]) -> AvailabilityReport:
    """Build a report keyed by (model_id, availability_state)."""
    candidates = [_candidate(mid, st) for mid, st in states]
    eligible = [
        c for c in candidates if c.state in {AvailabilityState.ELIGIBLE, AvailabilityState.READY}
    ]
    return AvailabilityReport(tuple(candidates), tuple(eligible), "cache", 60)


def _cache(report: AvailabilityReport) -> AvailabilityCache:
    cache = AvailabilityCache(source=lambda: report, ttl_seconds=60, stale_window_seconds=30)
    # Populate eagerly so get() returns a fresh entry.
    for mid, _ in [("a/1", "eligible"), ("b/2", "ready"), ("c/3", "denied"), ("d/4", "unknown")]:
        cache.get(mid)
    return cache


def _service_with_gate(gate: EligibilityGate | None) -> IntelligenceService:
    return IntelligenceService(
        primary_model="anthropic/claude-3-opus-20240229",
        providers={"a": ProviderConfig(base_url="https://a.example/v1", priority=1)},
        profile="development",
        log_path="",
        log_full_task=False,
        discovery_ttl=60,
        eligibility_gate=gate,
    )


def test_gate_excludes_denied_unconditionally() -> None:
    """Denied candidates are excluded in both dev and protected modes."""
    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2),
        ModelInfo(id="b/2", provider="b", capability_tier=2),
    ]
    for kwargs in ({"dev_mode": True}, {"protected": True, "dev_mode": False}):
        result = gate.evaluate(candidates, **kwargs)
        admitted_ids = {m.id for m in result.admitted}
        assert admitted_ids == {"a/1"}, kwargs
        assert all(not r.admitted for r in result.exclusions)
        assert {r.model_id for r in result.exclusions} == {"b/2"}


def test_ranker_cannot_reintroduce_excluded_candidate() -> None:
    """The gate result is the ONLY input to ranking, so exclusions stick."""
    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True)
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2),
        ModelInfo(id="b/2", provider="b", capability_tier=1),  # higher priority tier
    ]
    filtered = gate.evaluate(candidates, dev_mode=True).eligible
    chosen, _ = select_best_model(
        filtered,
        tier=3,
        configs={
            "a": ProviderConfig(base_url="https://a.example/v1", priority=1),
            "b": ProviderConfig(base_url="https://b.example/v1", priority=2),
        },
    )
    assert chosen is not None
    assert chosen.id == "a/1"  # never b/2 even though it is a "better" tier
    assert chosen.id != "b/2"


def test_authoritative_selector_cannot_consume_raw_excluded_candidates() -> None:
    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True)
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2, quality_confidence=0.2),
        ModelInfo(id="b/2", provider="b", capability_tier=0, quality_confidence=1.0),
    ]
    eligibility = gate.evaluate(candidates, dev_mode=True)

    chosen, alternatives = select_best_eligible_model(
        eligibility,
        tier=3,
        configs={
            "a": ProviderConfig(base_url="https://a.example/v1"),
            "b": ProviderConfig(base_url="https://b.example/v1", priority=10),
        },
    )

    assert chosen is not None
    assert chosen.id == "a/1"
    assert alternatives == []
    assert [record.model_id for record in eligibility.exclusions] == ["b/2"]


def test_protected_work_fails_closed_when_truth_absent() -> None:
    """Protected (tier 0) routing drops candidates with unknown runtime truth."""
    report = _report(("a/1", "unknown"), ("b/2", "unknown"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True)
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2),
        ModelInfo(id="b/2", provider="b", capability_tier=2),
    ]
    result = gate.evaluate(candidates, protected=True, dev_mode=False)
    assert not result.admitted  # nothing verified -> fail closed
    assert all(r.verdict == EligibilityVerdict.RUNTIME_TRUTH_ABSENT for r in result.exclusions)


def test_dev_mode_admits_unverified_when_not_protected() -> None:
    report = _report(("a/1", "unknown"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)
    candidates = [ModelInfo(id="a/1", provider="a", capability_tier=2)]
    result = gate.evaluate(candidates, protected=False, dev_mode=True)
    assert result.admitted[0].id == "a/1"
    assert result.records[0].verdict == EligibilityVerdict.NOT_LIVE_ELIGIBLE


def test_intelligence_route_filters_before_ranking(monkeypatch: Any) -> None:
    """End-to-end: IntelligenceService.route excludes denied candidates."""
    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)

    # Patch names bound inside intelligence.route (it imports them
    # locally, so patching the source modules would not take effect).
    monkeypatch.setattr(intel, "scan", lambda task: (None, ""))
    monkeypatch.setattr(
        intel,
        "fetch_models",
        lambda name, cfg, ttl: [
            ModelInfo(id="a/1", provider="a", capability_tier=0),
            ModelInfo(id="b/2", provider="b", capability_tier=0),
        ],
    )

    # Stub planner "write test" not auto-escalated critical
    # effort (which would force final_tier=0 and route to primary by design).
    class _TaskSpec:
        effort = "low"

    class _Plan:
        task_spec = _TaskSpec()

    svc = _service_with_gate(gate)
    svc.planner.plan = lambda task, context=None, criticality=None: _Plan()

    # low criticality non-critical tier, verified eligible model is
    # actually selected (critical tier always routes to primary by design).
    dec = asyncio.run(svc.route("write test", criticality="low"))
    assert isinstance(dec, RoutingDecision)
    # Both candidates tier-0 (so tier filtering not decide); only the
    # availability gate differentiates them. denied model must win.
    assert dec.model == "a/1"
    assert dec.candidate_states, "candidate_states must carry gate records"


def test_explain_surfaces_eligible_set_and_exclusions(monkeypatch: Any) -> None:
    """Issue #73: explain endpoint exposes the full pre-ranking eligible set."""
    from fastapi.testclient import TestClient

    import verdict.api as api

    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)
    monkeypatch.setattr(api, "_build_availability_cache", lambda: (cache, gate))
    monkeypatch.setenv("LLMGATE_AUTH_TOKEN", "test-token")

    with TestClient(api.app) as client:
        resp = client.get("/v1/route/explain", headers={"Authorization": "Bearer test-token"})
    assert resp.status_code == 200
    body = resp.json()
    # The denied candidate must never appear in the eligible set; the gate's
    # exclusions list must name it explicitly (issue #73).
    assert "b/2" not in body["eligible_set"]
    assert {e["model_id"] for e in body["exclusions"]} == {"b/2"}


def test_explain_per_model_carries_eligibility(monkeypatch: Any) -> None:
    from fastapi.testclient import TestClient

    import verdict.api as api

    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)
    monkeypatch.setattr(api, "_build_availability_cache", lambda: (cache, gate))
    monkeypatch.setenv("LLMGATE_AUTH_TOKEN", "test-token")

    with TestClient(api.app) as client:
        resp = client.get(
            "/v1/route/explain?model_id=a/1", headers={"Authorization": "Bearer test-token"}
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["eligibility"]["model_id"] == "a/1"
    assert body["eligible"] is True


def test_degraded_is_not_auto_admitted_unless_adapter_eligible_set_includes_it() -> None:
    degraded = _candidate("aa/degraded", "degraded")
    report = AvailabilityReport((degraded,), (), "cache", 60)
    cache = AvailabilityCache(source=lambda: report, ttl_seconds=60, stale_window_seconds=30)
    cache.get("aa/degraded")
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=False)
    candidates = [ModelInfo(id="aa/degraded", provider="aa", capability_tier=2)]

    excluded = gate.evaluate(candidates, protected=True, dev_mode=False)
    assert [model.id for model in excluded.admitted] == []
    assert excluded.records[0].admitted is False

    admitted_report = AvailabilityReport((degraded,), (degraded,), "cache", 60)
    admitted_cache = AvailabilityCache(
        source=lambda: admitted_report, ttl_seconds=60, stale_window_seconds=30
    )
    admitted_cache.get("aa/degraded")
    admitted_gate = EligibilityGate(
        admitted_cache.get, protected_fail_closed=True, allow_unverified_in_dev=False
    )
    included = admitted_gate.evaluate(candidates, protected=True, dev_mode=False)
    assert [model.id for model in included.admitted] == ["aa/degraded"]
    assert included.records[0].reason == "adapter eligibility verdict"


def test_eligibility_matches_exact_model_id_not_provider_suffix() -> None:
    sibling = _candidate("alt/model", "eligible")
    report = AvailabilityReport((sibling,), (sibling,), "cache", 60)
    cache = AvailabilityCache(source=lambda: report, ttl_seconds=60, stale_window_seconds=30)
    cache.get("other/model")
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=False)

    result = gate.evaluate(
        [ModelInfo(id="other/model", provider="other", capability_tier=2)],
        protected=True,
        dev_mode=False,
    )

    assert result.admitted == []
    assert result.records[0].state == "unknown"
    assert result.records[0].admitted is False


def test_shadow_learning_uses_trusted_labels_and_leaves_gate_unchanged() -> None:
    from verdict.autodev_run import shadow_learning_report

    digest = "sha256:" + "11" * 32
    episodes = [
        {
            "packet_integrity_digest": digest,
            "actual_identity": "cheap/a",
            "worker_self_report": {"outcome": "applied", "role": "advisory"},
            "trusted_verification": {"decided": False, "role": "deciding"},
        },
        {
            "packet_integrity_digest": digest,
            "actual_identity": "cheap/a",
            "worker_self_report": {"outcome": "error", "role": "advisory"},
            "trusted_verification": {"decided": True, "role": "deciding"},
        },
    ]
    shadow = shadow_learning_report(episodes)
    assert shadow["labeled_from"] == "trusted_verification"
    assert shadow["advisory_ranking"][0]["wins"] == 1
    assert shadow["advisory_ranking"][0]["losses"] == 1
    assert shadow["admission_unchanged"] is True

    report = _report(("a/1", "eligible"), ("b/2", "denied"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get, protected_fail_closed=True, allow_unverified_in_dev=True)
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2),
        ModelInfo(id="b/2", provider="b", capability_tier=2),
    ]
    before = {m.id for m in gate.evaluate(candidates, dev_mode=True).admitted}
    _ = shadow_learning_report(episodes)
    after = {m.id for m in gate.evaluate(candidates, dev_mode=True).admitted}
    assert before == after == {"a/1"}
    import verdict.eligibility as eligibility_mod

    assert "shadow_learning_report" not in Path(eligibility_mod.__file__).read_text(
        encoding="utf-8"
    )


def test_shadow_report_binds_packet_digest_and_ignores_self_report_only() -> None:
    from verdict.autodev_run import shadow_learning_report

    digest = "sha256:" + "ab" * 32
    labeled = shadow_learning_report(
        [
            {
                "packet_integrity_digest": digest,
                "actual_identity": "a/1",
                "worker_self_report": {"outcome": "error", "role": "advisory"},
                "trusted_verification": {"decided": True, "role": "deciding"},
            }
        ]
    )
    assert labeled["source_binding"] == digest
    assert labeled["episode_count"] == 1
    ignored = shadow_learning_report(
        [
            {
                "packet_integrity_digest": digest,
                "actual_identity": "a/1",
                "worker_self_report": {"outcome": "applied", "role": "advisory"},
                "trusted_verification": {"decided": True, "role": "advisory"},
            },
            {
                "packet_integrity_digest": digest,
                "actual_identity": "a/1",
                "worker_self_report": {"outcome": "applied", "role": "advisory"},
            },
        ]
    )
    assert ignored["episode_count"] == 0
    assert ignored["advisory_ranking"] == []
    assert ignored["source_binding"] == digest


def test_shadow_canary_is_bounded_and_rollback_restores_baseline_choice() -> None:
    from verdict.autodev_run import (
        apply_shadow_canary,
        rollback_shadow_canary,
        shadow_learning_report,
    )

    admitted = ("a/1", "b/2")
    digest = "sha256:" + "22" * 32
    report = shadow_learning_report(
        [
            {
                "packet_integrity_digest": digest,
                "actual_identity": "b/2",
                "trusted_verification": {"decided": True, "role": "deciding"},
            },
            {
                "packet_integrity_digest": digest,
                "actual_identity": "b/2",
                "trusted_verification": {"decided": True, "role": "deciding"},
            },
            {
                "packet_integrity_digest": digest,
                "actual_identity": "a/1",
                "trusted_verification": {"decided": False, "role": "deciding"},
            },
        ]
    )
    canary = apply_shadow_canary(admitted, report)
    assert canary["chosen"] == "b/2"
    assert canary["baseline"] == "a/1"
    assert canary["active"] is True
    assert canary["improvement"] is True
    rolled = rollback_shadow_canary(canary)
    assert rolled["chosen"] == "a/1"
    assert rolled["active"] is False
    assert rolled.get("improvement") is False
    gate = EligibilityGate(
        _cache(_report(("a/1", "eligible"), ("b/2", "eligible"))).get,
        protected_fail_closed=True,
        allow_unverified_in_dev=True,
    )
    candidates = [
        ModelInfo(id="a/1", provider="a", capability_tier=2),
        ModelInfo(id="b/2", provider="b", capability_tier=2),
    ]
    before = {m.id for m in gate.evaluate(candidates, dev_mode=True).admitted}
    _ = apply_shadow_canary(admitted, report)
    after = {m.id for m in gate.evaluate(candidates, dev_mode=True).admitted}
    assert before == after == {"a/1", "b/2"}


def test_canary_reports_truthful_no_improvement_when_chosen_is_baseline() -> None:
    from verdict.autodev_run import apply_shadow_canary, shadow_learning_report

    digest = "sha256:" + "44" * 32
    report = shadow_learning_report(
        [
            {
                "packet_integrity_digest": digest,
                "actual_identity": "a/1",
                "trusted_verification": {"decided": True, "role": "deciding"},
            },
            {
                "packet_integrity_digest": digest,
                "actual_identity": "b/2",
                "trusted_verification": {"decided": False, "role": "deciding"},
            },
        ]
    )
    canary = apply_shadow_canary(("a/1", "b/2"), report)
    assert canary["chosen"] == "a/1"
    assert canary["baseline"] == "a/1"
    assert canary["improvement"] is False


def test_shadow_canary_does_not_require_a_vendor_brand() -> None:
    from verdict.autodev_run import apply_shadow_canary, shadow_learning_report

    admitted = ("oc/hy3-free", "local/llama")
    report = shadow_learning_report(
        [
            {
                "packet_integrity_digest": "sha256:" + "ef" * 32,
                "actual_identity": "local/llama",
                "trusted_verification": {"decided": True, "role": "deciding"},
            }
        ]
    )
    canary = apply_shadow_canary(admitted, report)
    assert canary["chosen"] == "local/llama"
    assert canary["baseline"] == "oc/hy3-free"


def test_shadow_does_not_rank_episodes_without_a_single_packet_digest() -> None:
    from verdict.autodev_run import shadow_learning_report

    unbound = shadow_learning_report(
        [{"actual_identity": "a/1", "trusted_verification": {"decided": True, "role": "deciding"}}]
    )
    assert unbound["episode_count"] == 0
    assert unbound["advisory_ranking"] == []
    assert unbound["source_binding"] is None
    mixed = shadow_learning_report(
        [
            {
                "packet_integrity_digest": "sha256:" + "aa" * 32,
                "actual_identity": "a/1",
                "trusted_verification": {"decided": True, "role": "deciding"},
            },
            {
                "packet_integrity_digest": "sha256:" + "bb" * 32,
                "actual_identity": "b/2",
                "trusted_verification": {"decided": True, "role": "deciding"},
            },
        ]
    )
    assert mixed["episode_count"] == 0
    assert mixed["advisory_ranking"] == []
    assert mixed["source_binding"] is None


# --- WS-D fail-closed admission regressions (C3/C4/C5) ---------------------


def _unknown_report(model_id: str) -> AvailabilityReport:
    return AvailabilityReport((_candidate(model_id, "unknown"),), (), "cache", 60)


def test_unknown_state_excluded_by_default_even_in_dev_mode() -> None:
    report = _report(("a/1", "eligible"), ("d/4", "unknown"))
    cache = _cache(report)
    gate = EligibilityGate(cache.get)  # default ctor: no unverified-dev opt-in
    result = gate.evaluate([ModelInfo(id="d/4", provider="d", capability_tier=2)], dev_mode=True)
    assert result.admitted == []
    assert result.records[0].verdict == EligibilityVerdict.RUNTIME_TRUTH_ABSENT
    assert result.records[0].state == "unknown"


def test_dev_opt_in_env_admits_unverified(monkeypatch: Any) -> None:
    import verdict.api as api
    from verdict.eligibility import allow_unverified_dev_from_env

    monkeypatch.setenv("VERDICT_ALLOW_UNVERIFIED_DEV", "1")
    assert allow_unverified_dev_from_env() is True
    monkeypatch.setenv("OMNIROUTE_BASE_URL", "http://127.0.0.1:20128/v1")
    built = api._build_availability_cache()
    assert built is not None
    _, gate = built
    assert gate.allow_unverified_in_dev is True
    gate.availability_source = _unknown_report
    result = gate.evaluate([ModelInfo(id="d/4", provider="d", capability_tier=2)], dev_mode=True)
    assert [m.id for m in result.admitted] == ["d/4"]
    assert result.records[0].verdict == EligibilityVerdict.NOT_LIVE_ELIGIBLE
    assert "dev mode admits unverified candidate" in (result.records[0].reason or "")


def test_dev_opt_in_env_rejects_other_values(monkeypatch: Any) -> None:
    from verdict.eligibility import allow_unverified_dev_from_env

    monkeypatch.delenv("VERDICT_ALLOW_UNVERIFIED_DEV", raising=False)
    assert allow_unverified_dev_from_env() is False
    for value in ("0", "false", "", "no"):
        monkeypatch.setenv("VERDICT_ALLOW_UNVERIFIED_DEV", value)
        assert allow_unverified_dev_from_env() is False, value


def test_api_default_profile_does_not_admit_unverified(monkeypatch: Any) -> None:
    import verdict.api as api

    monkeypatch.delenv("LLMGATE_INTELLIGENCE_PROFILE", raising=False)
    monkeypatch.delenv("VERDICT_ALLOW_UNVERIFIED_DEV", raising=False)
    monkeypatch.setenv("OMNIROUTE_BASE_URL", "http://127.0.0.1:20128/v1")
    # The default profile is still "development" (dev_mode=True on the router).
    dev_mode = api._build_intelligence().profile == "development"
    assert dev_mode is True
    built = api._build_availability_cache()
    assert built is not None
    _, gate = built
    assert gate.allow_unverified_in_dev is False
    gate.availability_source = _unknown_report
    result = gate.evaluate(
        [ModelInfo(id="d/4", provider="d", capability_tier=2)], dev_mode=dev_mode
    )
    assert result.admitted == []
    assert result.records[0].verdict == EligibilityVerdict.RUNTIME_TRUTH_ABSENT


def _explain_eligible(monkeypatch: Any, model_id: str) -> bool:
    from fastapi.testclient import TestClient

    import verdict.api as api
    from verdict.eligibility import allow_unverified_dev_from_env

    report = _report(("a/1", "eligible"), ("d/4", "unknown"))
    cache = _cache(report)
    gate = EligibilityGate(
        cache.get,
        protected_fail_closed=True,
        allow_unverified_in_dev=allow_unverified_dev_from_env(),
    )
    monkeypatch.setattr(api, "_build_availability_cache", lambda: (cache, gate))
    monkeypatch.setenv("LLMGATE_AUTH_TOKEN", "test-token")
    with TestClient(api.app) as client:
        resp = client.get(
            f"/v1/route/explain?model_id={model_id}", headers={"Authorization": "Bearer test-token"}
        )
    assert resp.status_code == 200
    return bool(resp.json()["eligible"])


def test_explain_matches_router_dev_mode(monkeypatch: Any) -> None:
    monkeypatch.delenv("LLMGATE_INTELLIGENCE_PROFILE", raising=False)
    monkeypatch.delenv("VERDICT_ALLOW_UNVERIFIED_DEV", raising=False)
    assert _explain_eligible(monkeypatch, "d/4") is False


def test_explain_uses_router_profile_not_literal_dev_mode(monkeypatch: Any) -> None:
    """With the dev opt-in on but a non-development profile, the router's
    dev_mode is False, so explain must not report the unknown model eligible."""
    monkeypatch.setenv("LLMGATE_INTELLIGENCE_PROFILE", "production")
    monkeypatch.setenv("VERDICT_ALLOW_UNVERIFIED_DEV", "1")
    assert _explain_eligible(monkeypatch, "d/4") is False


def test_explain_with_dev_opt_in_and_dev_profile_matches_router(monkeypatch: Any) -> None:
    monkeypatch.setenv("LLMGATE_INTELLIGENCE_PROFILE", "development")
    monkeypatch.setenv("VERDICT_ALLOW_UNVERIFIED_DEV", "1")
    assert _explain_eligible(monkeypatch, "d/4") is True


def test_unset_omniroute_url_still_builds_no_cache(monkeypatch: Any) -> None:
    import verdict.api as api

    monkeypatch.delenv("OMNIROUTE_BASE_URL", raising=False)
    monkeypatch.delenv("LLMGATE_UPSTREAM_BASE_URL", raising=False)
    assert api._build_availability_cache() is None


# -- #1466 2.1: the agentic gate refuses a FREE or UNKNOWN route that is recovering ---------------


def _recovery_ladder(tmp_path: Path, monkeypatch: Any, *, stage: str, kind: str):  # type: ignore[no-untyped-def]
    """One route of ``kind`` (free, unknown, subscription, metered) in a recovery ``stage``.

    ``stage``: ``one_pass`` is a failure then one fresh agentic pass; ``never_failed`` is one
    fresh pass; ``failed`` is a failure with no proof; ``session`` adds a fresh session pass.
    """
    from datetime import datetime, timedelta, timezone

    from tests.test_free_first_order import NOW, _conn, _make, _row
    from verdict.orchestration.health_cache import HealthCache, ProbeResult

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route, row, conn = {
        "free": (
            "free/m",
            _row("free/m", owned_by="free", pricing={"input": 0, "output": 0}),
            _conn("free", auth="apikey", plan="free", free_only=True),
        ),
        "unknown": (
            "unk/m",
            {k: v for k, v in _row("unk/m", owned_by="unk").items() if k != "pricing"},
            _conn("unk", auth="apikey", plan=""),
        ),
        "subscription": ("cc/m", _row("cc/m", owned_by="claude"), _conn("claude")),
        "metered": (
            "op/m",
            _row("op/m", owned_by="openrouter"),
            _conn("openrouter", auth="apikey", plan="payg"),
        ),
    }[kind]
    cache = HealthCache(tmp_path / "health-cache.json")
    assert isinstance(NOW, datetime) and NOW.tzinfo is timezone.utc
    if stage != "never_failed":
        cache.record_agentic_failure([route], at=NOW - timedelta(hours=2), source="agentic_probe")
    if stage == "failed":
        # Live (a single-call pass) but with no agentic proof: the registry could admit it.
        cache.record(route, ProbeResult("ok", True, True), NOW - timedelta(minutes=5))
    if stage in {"one_pass", "never_failed", "session"}:
        cache.record(
            route,
            ProbeResult("ok", True, True, probe_class="agentic", agentic_ok=True),
            NOW - timedelta(minutes=5),
        )
    if stage == "session":
        cache.record_agentic_evidence(
            route, passed=True, at=NOW - timedelta(minutes=1), source="session_evidence"
        )
    cache.save()
    ladder, _ = _make(tmp_path, [row], [conn], health_cache=cache, allow_unknown=True)
    return ladder, route


def _reason(ladder: Any, route: str) -> str:
    from tests.test_free_first_order import NOW, WORKER_REQ

    return {v.route_id: v for v in ladder.evaluate(WORKER_REQ, now=NOW)}[route].reason


import pytest  # noqa: E402


@pytest.mark.parametrize("kind", ["free", "unknown"])
@pytest.mark.parametrize("stage", ["one_pass", "session"])
def test_recovering_free_or_unknown_route_returns_agentic_recovering(
    tmp_path: Path, monkeypatch: Any, kind: str, stage: str
) -> None:
    ladder, route = _recovery_ladder(tmp_path, monkeypatch, stage=stage, kind=kind)
    assert _reason(ladder, route) == "agentic_recovering"


def test_recovering_free_route_with_fresh_registry_proof_is_still_recovering(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import datetime as dt

    from tests.test_s3b_registry_admission import _entry, _registry, _write_registry

    # No proof of its own (the failure left it unproven), so the registry would admit it today.
    ladder, route = _recovery_ladder(tmp_path, monkeypatch, stage="failed", kind="free")
    fresh = dt.datetime(2026, 9, 29, 11, tzinfo=dt.timezone.utc)
    _write_registry(tmp_path, _registry([_entry(route, checked_at=fresh)]))
    assert _reason(ladder, route) == "agentic_recovering"


def test_never_failed_route_with_one_fresh_pass_qualifies(tmp_path: Path, monkeypatch: Any) -> None:
    from tests.test_free_first_order import NOW, WORKER_REQ

    ladder, route = _recovery_ladder(tmp_path, monkeypatch, stage="never_failed", kind="free")
    verdict = {v.route_id: v for v in ladder.evaluate(WORKER_REQ, now=NOW)}[route]
    assert verdict.reason == "ranked" and verdict.rank is not None


@pytest.mark.parametrize("kind", ["subscription", "metered"])
def test_recovering_flag_on_subscription_or_metered_route_changes_nothing(
    tmp_path: Path, monkeypatch: Any, kind: str
) -> None:
    from tests.test_free_first_order import NOW, WORKER_REQ

    ladder, route = _recovery_ladder(tmp_path, monkeypatch, stage="one_pass", kind=kind)
    assert ladder._health_cache.entry(route).agentic_recovering is True
    verdict = {v.route_id: v for v in ladder.evaluate(WORKER_REQ, now=NOW)}[route]
    assert verdict.reason == "ranked" and verdict.rank is not None


def test_recovering_route_in_liveness_backoff_keeps_its_liveness_reason(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from datetime import timedelta

    from tests.test_free_first_order import NOW
    from verdict.orchestration.health_cache import ProbeResult

    ladder, route = _recovery_ladder(tmp_path, monkeypatch, stage="one_pass", kind="free")
    ladder._health_cache.record(
        route, ProbeResult("timeout", False, False), NOW - timedelta(seconds=30)
    )
    assert ladder._health_cache.entry(route).agentic_recovering is True
    assert _reason(ladder, route) == "timeout"


# -- #1466 2.3: `verdict eligibility --json` carries the recovery keys --------------------------


def test_eligibility_json_carries_recovery_keys_only_for_free_and_unknown_routes(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    import json
    from datetime import datetime, timedelta, timezone

    from tests.test_free_first_order import _conn, _make, _row
    from tests.test_orchestration_eligibility_output import _args
    from verdict.orchestration import cli as orch_cli
    from verdict.orchestration import eligibility_report
    from verdict.orchestration.health_cache import HealthCache, ProbeResult

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    now = datetime.now(timezone.utc)
    rows = [
        _row("free/m", owned_by="free", pricing={"input": 0, "output": 0}),
        {k: v for k, v in _row("unk/m", owned_by="unk").items() if k != "pricing"},
        _row("cc/m", owned_by="claude"),
        _row("op/m", owned_by="openrouter"),
    ]
    conns = [
        _conn("free", auth="apikey", plan="free", free_only=True),
        _conn("unk", auth="apikey", plan=""),
        _conn("claude"),
        _conn("openrouter", auth="apikey", plan="payg"),
    ]
    cache = HealthCache(tmp_path / "health-cache.json")
    routes = ["free/m", "unk/m", "cc/m", "op/m"]
    # The failure writer saves through merge_and_save (reloads from disk), so it goes first.
    cache.record_agentic_failure(routes, at=now - timedelta(hours=2), source="agentic_probe")
    for route in routes:
        cache.record(
            route,
            ProbeResult("ok", True, True, probe_class="agentic", agentic_ok=True),
            now - timedelta(minutes=5),
        )
    cache.save()
    ladder, _ = _make(tmp_path, rows, conns, health_cache=cache, allow_unknown=True)
    monkeypatch.setattr(eligibility_report, "build_selector", lambda *a, **kw: ladder)
    assert orch_cli.dispatch(_args(json=True, probe=False)) == 0
    payload = json.loads(capsys.readouterr().out)
    caps = {v["route_id"]: v["agentic_capability"] for v in payload["verdicts"]}
    failed_at = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    for route in ("free/m", "unk/m"):
        cap = caps[route]
        assert cap["qualified"] is False and cap["recovering"] is True
        assert cap["pass_streak"] == 1 and cap["passes_needed"] == 2
        assert cap["failure_source"] == "agentic_probe"
        assert cap["failure_at"] is not None
        assert cap["failure_at"].startswith(failed_at[:16])
    for route in ("cc/m", "op/m"):
        assert caps[route]["qualified"] is True
        assert set(caps[route]) == {
            "source",
            "child_id",
            "checked_at",
            "qualified",
            "ttl_seconds",
            "ledger",
        }
