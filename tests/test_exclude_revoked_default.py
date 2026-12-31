import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tests import test_assigned_lane as lane
from tests import test_live_candidate_shortlist as live
from verdict import api
from verdict.intelligence import IntelligenceService, prepared_task_profile
from verdict.models import RoutingDecision
from verdict.orchestration.health_cache import HealthCache, ProbeResult
from verdict.proxy import UpstreamProxy
from verdict.relay import dispatch_scope


def _service(
    monkeypatch: pytest.MonkeyPatch, path: Path, probed: list[str], top_k: int
) -> IntelligenceService:
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(live, "NOW", now)
    # Context hydration indexes the working directory; do not parse the whole checkout.
    monkeypatch.chdir(path.parent)
    monkeypatch.setenv("VERDICT_HEALTH_CACHE", str(path))
    monkeypatch.setenv("VERDICT_HOME", str(path.parent))
    monkeypatch.setenv("VERDICT_OUTCOME_SHADOW_ROOTS", "")
    service = live._service(probed, top_k=top_k)
    service.require_execution_path_authority = False
    service.execute_offload = False
    transport = service.confirm_transport
    service.confirm_transport = None
    monkeypatch.setattr(
        service, "_load_admit_snapshot", lambda: (service.admit_snapshot, "", True, None)
    )
    monkeypatch.setattr(service, "_resolve_confirm_transport", lambda endpoint: transport)
    return service


@pytest.mark.parametrize("case", ["chat", "responses", "all", "top_k", "cached"])
def test_should_exclude(case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _check_selection(case, monkeypatch, tmp_path, exclude=True)


@pytest.mark.parametrize(
    "case",
    [
        "gateway",
        "provider",
        "profile",
        "protocol",
        "messages",
        "recovered",
        "expired",
        "execution_path",
    ],
)
def test_should_not_exclude(case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _check_selection(case, monkeypatch, tmp_path, exclude=False)


def _check_selection(
    case: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, exclude: bool
) -> None:
    path = tmp_path / "health.json"
    probed: list[str] = []
    service = _service(monkeypatch, path, probed, 1 if case == "top_k" else 2)
    now = live.NOW
    origin = "http://upstream.test/v1"
    context: dict[str, Any] = {
        "_dispatch_gateway_origin": origin,
        "_relay_protocol": {"responses": "openai.responses", "messages": "anthropic.messages"}.get(
            case, "openai.chat.completions"
        ),
        "tools_required": True,
        "task_family": "coding",
        "spend_policy": "free_only",
    }

    if case == "execution_path":
        context["execution_path_request"] = live._request(live.FAST)

    def select() -> RoutingDecision:
        result = service._offload_free_tier("fix code", 1, False, "", context=context)

        assert result is not None
        return result

    baseline = select().admit_receipt
    assert baseline is not None
    routes = baseline["admitted"]
    assert len(routes) == service.candidate_top_k
    cache = HealthCache(path)
    assert service.passports is not None
    service.passports = {
        rid: live._passport(rid, latency_ms=p.latency_p95 or 1.0, stale=True)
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
    assert receipt is not None
    removed = routes if case == "all" else routes[:1] if exclude else []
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

    elif exclude:
        survivor = expected[0]
        provider = survivor.split("/", 1)[0]
        assert decision.model == survivor
        assert decision.provider == provider
        (proof,) = decision.admission_proofs.values()
        assert proof.route_id == proof.model == survivor
        assert proof.provider == provider
        digest = prepared_task_profile("fix code", context, planner=service.planner)[1].digest
        assert proof.scope == dispatch_scope(
            gateway_origin=origin,
            provider=provider,
            model=survivor,
            route_id=survivor,
            profile_digest=digest,
        )


def test_worker_assignment_keeps_explicit_pin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    service = _service(monkeypatch, tmp_path / "health.json", [], 1)
    pinned = live.STRONG
    assignment = lane.verified(pinned)
    context = lane.lane_context(lane.body_for(pinned), assignment)
    from verdict import intelligence
    from verdict.admit_prove_confirm import gate_admit_prove_confirm as gate

    def unfiltered(*args: Any, **kwargs: Any) -> Any:
        assert kwargs.get("is_revoked") is None, "worker pin must not be default-filtered"
        return gate(*args, **kwargs)

    monkeypatch.setattr(intelligence, "gate_admit_prove_confirm", unfiltered)
    decision = service._offload_free_tier(
        "do the work", 1, False, "", context=context, assignment=assignment
    )
    assert decision is not None
    assert decision.decision == "selected", decision.reason
    assert decision.model == pinned


@pytest.mark.parametrize("race", [False, True], ids=["before_selection", "before_permit_commit"])
def test_default_api_does_not_refill_revoked_top_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    path = tmp_path / "health.json"
    service = _service(monkeypatch, path, [], 1)
    service.require_execution_path_authority = None
    service.profile = "development"
    service.metadata_snapshot = None
    service.metadata_store_path = None
    assert service.passports is not None
    service.passports = {rid: live._passport(rid, latency_ms=1.0) for rid in service.passports}
    sent: list[str] = []
    decisions: list[RoutingDecision] = []
    original = service.route

    async def route(*args: Any, **kwargs: Any) -> RoutingDecision:
        decision = await original(*args, **kwargs)
        decisions.append(decision)
        if len(decisions) == 1 and race:
            revoke(decision)
        return decision

    def revoke(decision: RoutingDecision) -> None:
        (proof,) = decision.admission_proofs.values()
        HealthCache(path).record_revocation(
            proof.scope,
            route_id=proof.route_id,
            event_id="revocation",
            source_revision=None,
            observed_at=datetime.now(timezone.utc),
        )

    async def send(req: httpx.Request) -> httpx.Response:
        model = json.loads(await req.aread())["model"]
        sent.append(model)
        return httpx.Response(200, json={"model": model, "choices": []})

    monkeypatch.setattr(service, "route", route)
    monkeypatch.setenv("LLMGATE_ALLOW_ANONYMOUS", "true")
    monkeypatch.setattr(api, "_build_intelligence", lambda: service)
    monkeypatch.setattr(
        api,
        "_build_proxy",
        lambda: UpstreamProxy("http://upstream.test/v1", transport=httpx.MockTransport(send)),
    )
    body = {
        "model": "default",
        "messages": [{"role": "user", "content": "Reply with just: ok"}],
        "spend_policy": "free_only",
    }
    with TestClient(api.app) as client:
        if not race:
            assert client.post("/v1/chat/completions", json=body).status_code == 200
            assert sent == [decisions[0].model]
            revoke(decisions[0])
            sent.clear()
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code != 200
        assert not sent
        assert bool(decisions[-1].admission_proofs) == race
