from datetime import datetime, timedelta, timezone

import pytest

from tests import test_live_candidate_shortlist as live
from verdict.orchestration.health_cache import HealthCache, ProbeResult
from verdict.relay import dispatch_scope


@pytest.mark.parametrize(
    "case",
    [
        "chat",
        "responses",
        "all",
        "top_k",
        "cached",
        "gateway",
        "provider",
        "profile",
        "protocol",
        "messages",
        "recovered",
        "expired",
    ],
)
def test_default_revocation(case, monkeypatch, tmp_path):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(live, "NOW", now)
    path = tmp_path / "health.json"
    monkeypatch.setenv("VERDICT_HEALTH_CACHE", str(path))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    monkeypatch.setenv("VERDICT_OUTCOME_SHADOW_ROOTS", "")
    probed = []
    service = live._service(probed, top_k=1 if case == "top_k" else 2)
    service.require_execution_path_authority = False
    service.execute_offload = False
    transport = service.confirm_transport
    service.confirm_transport = None
    monkeypatch.setattr(service, "_load_admit_snapshot", lambda: (live._snapshot(), "", True, None))
    monkeypatch.setattr(service, "_resolve_confirm_transport", lambda endpoint: transport)
    origin = "http://upstream.test/v1"
    context = {
        "_dispatch_gateway_origin": origin,
        "_relay_protocol": {"responses": "openai.responses", "messages": "anthropic.messages"}.get(
            case, "openai.chat.completions"
        ),
        "tools_required": True,
        "task_family": "coding",
        "spend_policy": "free_only",
    }

    def select():
        return service._offload_free_tier("fix code", 1, False, "", context=context)

    baseline = select().admit_receipt
    routes = baseline["admitted"]
    assert len(routes) == service.candidate_top_k
    cache = HealthCache(path)
    service.passports = {
        rid: live._passport(rid, latency_ms=p.latency_p95, stale=True)
        for rid, p in service.passports.items()
    }
    if case == "cached":
        service.passports = None
        for route in routes:
            cache.record(route, ProbeResult("ok", True, True), now - timedelta(seconds=30))
        cache.save()
    for route in routes if case == "all" else routes[:1]:
        scope = dispatch_scope(
            gateway_origin="http://other.test" if case == "gateway" else origin,
            provider="other" if case == "provider" else route.split("/")[0],
            model=route,
            route_id=route,
            profile_digest="other" if case == "profile" else baseline["task_profile_digest"],
            protocol="anthropic.messages" if case == "protocol" else None,
        )
        cache.record_revocation(
            scope,
            route_id=route,
            event_id=route,
            source_revision=None,
            observed_at=now - (timedelta(days=1) if case == "expired" else timedelta(seconds=10)),
        )
    if case == "recovered":
        cache.record(routes[0], ProbeResult("ok", True, True), now - timedelta(seconds=5))
        cache.save()
    probed.clear()
    decision = select()
    receipt = decision.admit_receipt
    removed = (
        routes
        if case == "all"
        else routes[:1]
        if case in {"chat", "responses", "cached", "top_k"}
        else []
    )
    expected = routes[len(removed) :]
    assert probed == ([] if case == "cached" else expected)
    assert receipt["admitted"] == expected
    assert receipt["chosen"] == (expected[0] if expected else None)
    assert [
        d["model"] for d in receipt["exclusions"] if d["reason"] == "dispatch_revoked"
    ] == removed
    if not expected:
        assert decision.decision == "denied"
        assert not decision.admission_proofs
