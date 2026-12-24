"""Defects that kept live acceptance red (OpenSpec change ``acceptance-red-fixes``).

Every test uses stub transports and temporary state; nothing calls a provider.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import verdict.api as api
from tests import test_serve_failure_feedback as feedback
from tests.test_inband_credit_refusal import _Response, answer_body, refusal_body
from verdict import acceptance, acceptance_toolcheck
from verdict.acceptance_toolcheck import UntrustedReplyError
from verdict.orchestration import selection
from verdict.orchestration.contracts import EligibilityStage, RouteVerdict, TaskRequirements
from verdict.orchestration.eligibility import EligibilityLadder
from verdict.orchestration.health_cache import (
    CATEGORY_OK,
    CATEGORY_PAYMENT,
    CATEGORY_TIMEOUT,
    HealthCache,
    ProbeResult,
    default_cache_path,
)
from verdict.prove_at_rest import AdmittedRoute, CycleStats, Prober, live_agentic_transport
from verdict.relay import relay_failure_feedback
from verdict.subagent_selection import HealthResult, LaunchCandidate, openai_health_probe

NOW = datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
REQ = TaskRequirements(required_capabilities=frozenset({"tools"}), coding=True)
REFUSER = "freeprov/paid-model"
SIBLING = "freeprov/sibling-model"


# -- D1: the ladder's health probe ---------------------------------------------


def _probe_result(body: dict[str, Any]) -> HealthResult:
    response = _Response(body)
    response.headers = Message()
    probe = openai_health_probe("http://gw/v1", opener=lambda request, *, timeout: response)
    candidate = LaunchCandidate(
        route_id=REFUSER,
        selector=f"omniroute/{REFUSER}",
        capabilities=frozenset({"tools"}),
        context_tokens=128_000,
        input_cost=0.0,
        output_cost=0.0,
        is_free=True,
        is_frontier=False,
        coding_score=1,
        reasoning_score=1,
    )
    return probe(candidate)


def test_health_probe_reports_the_captured_refusal_as_payment_required() -> None:
    """Catches: any non-empty text counted as healthy, so a refusing route was selected."""
    result = _probe_result(refusal_body(REFUSER))
    assert not result.healthy
    assert result.category == "payment_required"
    assert result.status_code == 200  # the 200 is what marks it route-scoped


def test_health_probe_still_passes_a_real_answer() -> None:
    assert _probe_result(answer_body(REFUSER)).healthy


def _ladder_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = [
        {
            "id": route,
            "owned_by": "freeprov",
            "capabilities": {"tool_calling": True, "chat": True},
            "context_length": 128000,
        }
        for route in (REFUSER, SIBLING)
    ]
    conn = {
        "provider": "freeprov",
        "authType": "apikey",
        "isActive": True,
        "testStatus": "ok",
        "backoffLevel": 0,
        "import_free_only": True,
    }
    return rows, [conn]


def test_ladder_does_not_select_a_refusing_route_and_keeps_its_sibling(tmp_path: Path) -> None:
    """Catches: payment_required from one route cooling the whole pool and provider."""
    cache = HealthCache(tmp_path / "health-cache.json")
    for route in (REFUSER, SIBLING):
        cache.record(
            route,
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            NOW,
        )
    results = {
        REFUSER: HealthResult(False, "payment_required", 200, error_message="inband_refusal"),
        SIBLING: HealthResult(True, "healthy", 200),
    }
    calls: list[str] = []

    def probe(route_id: str) -> HealthResult:
        calls.append(route_id)
        return results[route_id]

    rows, connections = _ladder_rows()
    ladder = EligibilityLadder(
        rows, connections, probe, tmp_path / "state.json", health_cache=cache
    )
    chosen, verdicts = ladder.select(REQ, now=NOW)

    assert REFUSER in calls, "the test must exercise the refusing route"
    assert chosen is not None and chosen.route_id == SIBLING
    refused = next(v for v in verdicts if v.route_id == REFUSER)
    assert refused.reason == "payment_required"
    state = json.loads((tmp_path / "state.json").read_text())
    assert f"route:{REFUSER}" in state["cooldowns"]
    assert not [key for key in state["cooldowns"] if key.startswith(("pool:", "provider:"))]
    assert not [key for key in state.get("not_free_overrides", {}) if key.startswith("pool:")]


# -- D2: forced reprobe and proof invalidation ----------------------------------


def _fresh_proof_cache(tmp_path: Path, *routes: str) -> HealthCache:
    cache = HealthCache(tmp_path / "health.json")
    for route in routes:
        cache.record(
            route,
            ProbeResult(
                category=CATEGORY_OK,
                chat_ok=True,
                tool_ok=True,
                probe_class="agentic",
                agentic_ok=True,
            ),
            NOW - timedelta(minutes=5),
        )
    cache.save()
    return cache


def _reprobe_prober(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    routes: list[AdmittedRoute],
    *,
    unproven: frozenset[str] = frozenset(),
    **kwargs: Any,
) -> tuple[Prober, list[str]]:
    sent: list[str] = []

    def fake_open(request: Any, *, timeout: float) -> _Response:
        sent.append(json.loads(request.data)["model"])
        return _Response(refusal_body())

    monkeypatch.setattr("verdict.prove_at_rest.open_no_redirect", fake_open)

    def no_chat(route_id: str, phase: str, timeout: float) -> Any:
        raise AssertionError("the agentic phase must not use the chat transport")

    proven = [r.route_id for r in routes if r.route_id not in unproven]
    cache = _fresh_proof_cache(tmp_path, *proven)
    prober = Prober(
        cache,
        lambda: routes,
        no_chat,
        agentic_transport=live_agentic_transport("http://gw", api_key="k"),
        clock=lambda: NOW,
        **kwargs,
    )
    return prober, sent


def test_fresh_proof_is_not_reprobed_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prober, sent = _reprobe_prober(tmp_path, monkeypatch, [AdmittedRoute("pa/m", "pa", "free")])
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert sent == [] and stats.reprobe is None


def test_reprobe_forces_a_route_with_fresh_proof_into_the_agentic_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches: no command could re-test a route whose 24 h proof was still fresh."""
    prober, sent = _reprobe_prober(
        tmp_path,
        monkeypatch,
        [AdmittedRoute("pa/m", "pa", "free")],
        reprobe_routes=frozenset({"pa/m"}),
    )
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert sent == ["pa/m"]
    assert stats.to_dict()["reprobe"] == {"queued": ["pa/m"], "skipped": {}}
    entry = HealthCache(prober.cache.path).entry("pa/m")
    assert entry is not None and not entry.agentic_ok and entry.category == CATEGORY_PAYMENT


def test_named_reprobe_routes_do_not_count_against_agentic_max_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches: an explicit reprobe list cut to the default route limit (seen live: CAPPED)."""
    routes = [AdmittedRoute(f"p{i}/m", f"p{i}", "free") for i in range(5)]
    named = frozenset({"p0/m", "p1/m", "p2/m"})
    prober, sent = _reprobe_prober(
        tmp_path,
        monkeypatch,
        routes,
        unproven=frozenset({"p3/m", "p4/m"}),  # the cycle's own candidates
        agentic_max_routes=1,
        reprobe_routes=named,
    )
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert named <= set(sent), "every named route is probed past agentic_max_routes"
    # The limit still holds for the routes the cycle picked itself: one of two.
    assert len(set(sent) - named) == 1 and len(sent) == 4
    assert stats.reprobe == {"queued": sorted(named), "skipped": {}}


def test_reprobe_only_forces_admitted_free_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches: a forced reprobe probing a paid or non-admitted route."""
    routes = [AdmittedRoute("pa/m", "pa", "free"), AdmittedRoute("pc/paid", "pc", "metered")]
    prober, sent = _reprobe_prober(
        tmp_path, monkeypatch, routes, reprobe_routes=frozenset({"pa/m", "pc/paid", "zz/unknown"})
    )
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert sent == ["pa/m"]
    assert stats.reprobe == {
        "queued": ["pa/m"],
        "skipped": {"pc/paid": "capacity:metered", "zz/unknown": "not_admitted"},
    }


def test_reprobe_respects_the_request_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches: named routes running past --max-requests (three requests per route)."""
    routes = [AdmittedRoute("pa/m", "pa", "free"), AdmittedRoute("pb/m", "pb", "free")]
    prober, sent = _reprobe_prober(
        tmp_path,
        monkeypatch,
        routes,
        max_requests=3,  # room for exactly one three-turn conversation
        reprobe_routes=frozenset({"pa/m", "pb/m"}),
    )
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert sent == ["pa/m"]
    assert stats.reprobe == {"queued": ["pa/m"], "skipped": {"pb/m": "request_cap"}}


def test_run_once_reserves_request_budget_for_forced_reprobe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = [AdmittedRoute(f"p{i}/m", f"p{i}", "free", pool=f"p{i}") for i in range(10)]
    target = "p0/m"
    screens: list[tuple[str, list[str]]] = []

    def screen(provider: str, model_ids: list[str], timeout: float) -> dict[str, dict[str, str]]:
        screens.append((provider, list(model_ids)))
        return {model_id: {"status": "ok"} for model_id in model_ids}

    prober, sent = _reprobe_prober(
        tmp_path,
        monkeypatch,
        routes,
        unproven=frozenset({target}),
        max_requests=15,
        agentic_max_routes=10,
        reprobe_routes=frozenset({target}),
        screen_transport=screen,
    )

    def spend_chat_budget(routes, started, stats):
        stats.requests = prober.max_requests - prober._reprobe_reserved
        prober._confirm_gateway_auth(stats)

    monkeypatch.setattr(prober, "_run_chat_phase", spend_chat_budget)
    stats = prober.run_once()

    assert stats.requests <= prober.max_requests
    assert screens == [("p0", [target])]
    assert stats.reprobe == {"queued": [target], "skipped": {}}
    assert sent == [target]


def test_prove_at_rest_once_passes_repeatable_reprobe_to_the_prober(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches: the flag parsed but never reaching the prober."""
    import argparse

    from verdict.commands import dispatch as dispatch_module
    from verdict.commands.parsers_runtime import register

    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="command"))
    argv = ["prove-at-rest", "once", "--allow-live-probe", "--json"]
    args = parser.parse_args([*argv, "--reprobe", "pa/m", "--reprobe", "pb/m"])
    assert args.reprobe == ["pa/m", "pb/m"]
    seen: dict[str, Any] = {}

    class Daemon:
        def run_once(self) -> CycleStats:
            return CycleStats(reprobe={"queued": ["pa/m", "pb/m"], "skipped": {}})

    def build(**kwargs: Any) -> Daemon:
        seen.update(kwargs)
        return Daemon()

    monkeypatch.setattr("verdict.prove_at_rest.build_live_daemon", build)
    dispatch_module.dispatch(parser, args)
    assert seen["reprobe_routes"] == ("pa/m", "pb/m")
    assert json.loads(capsys.readouterr().out)["reprobe"]["queued"] == ["pa/m", "pb/m"]


def test_relay_billing_negative_invalidates_the_agentic_proof(tmp_path: Path) -> None:
    """Catches: a refused route kept its fresh proof, so the ladder and identify skipped it."""
    cache = _fresh_proof_cache(tmp_path, "pa/m")
    feedback_result = relay_failure_feedback(cache, route_id="pa/m", status_code=402, now=NOW)
    assert feedback_result.recorded
    entry = HealthCache(cache.path).entry("pa/m")
    assert entry is not None and not entry.healthy
    assert not entry.agentic_ok and entry.agentic_checked_at is None
    assert entry.capacity_evidence == "billing_402_metered"


def test_a_timeout_still_keeps_the_agentic_proof(tmp_path: Path) -> None:
    """No answer is not a refusal: the invalidation must not widen to transient failures."""
    cache = _fresh_proof_cache(tmp_path, "pa/m")
    cache.record(
        "pa/m",
        ProbeResult(category=CATEGORY_TIMEOUT, chat_ok=False, tool_ok=False, failure_scope="route"),
        NOW,
    )
    entry = cache.entry("pa/m")
    assert entry is not None and entry.agentic_ok and entry.agentic_checked_at is not None


# -- D3: lease_held is its own reason -------------------------------------------


def _verdict(route_id: str, reason: str) -> RouteVerdict:
    return RouteVerdict(
        route_id=route_id,
        provider=route_id.split("/", 1)[0],
        reached=EligibilityStage.AVAILABLE,
        failed_stage=EligibilityStage.AVAILABLE,
        reason=reason,
    )


class _Selector:
    def __init__(self, verdicts: tuple[RouteVerdict, ...]) -> None:
        self._verdicts = verdicts

    def select(self, requirements: Any, *, now: datetime) -> tuple[None, tuple[RouteVerdict, ...]]:
        return None, self._verdicts


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        (("lease_held", "admission:payment_required"), ("lease_held", selection.LEASE_HELD_EXIT)),
        (("no_agentic_probe", "admission:payment_required"), ("no_eligible_route", 1)),
    ],
)
def test_selection_names_lease_held_apart_from_no_eligible_route(
    monkeypatch: pytest.MonkeyPatch, reasons: tuple[str, ...], expected: tuple[str, int]
) -> None:
    """Catches: a held refresh lease reported as no_eligible_route (exit 1)."""
    verdicts = tuple(_verdict(f"p{i}/m", reason) for i, reason in enumerate(reasons))
    monkeypatch.setattr(selection, "build_selector", lambda *a, **k: _Selector(verdicts))
    result = selection.select_route_for_task(REQ, gateway="http://gw", now=NOW)
    assert result.route is None
    assert selection.no_route_outcome(result, explicit_model=False) == expected
    assert selection.LEASE_HELD_EXIT not in {0, 1}


def test_acceptance_and_selection_agree_on_the_lease_contract() -> None:
    assert acceptance.LEASE_HELD_EXIT == selection.LEASE_HELD_EXIT
    assert acceptance.LEASE_HELD_REASON == selection.LEASE_HELD_REASON
    assert acceptance.LEASE_WAIT_SECONDS <= 600


LEASE_OUT = json.dumps({"model": None, "reason": "lease_held", "reasons": ["lease_held"]})
NO_ROUTE_OUT = json.dumps({"model": None, "reason": "no_eligible_route", "reasons": ["lease_held"]})


def _scripted(*replies: tuple[int, str, str]) -> tuple[Any, list[int]]:
    calls: list[int] = []

    def run(args: list[str], timeout: float, env: Any) -> tuple[int, str, str]:
        calls.append(len(calls))
        return replies[len(calls) - 1]

    return run, calls


def test_acceptance_waits_for_the_lease_and_retries_once() -> None:
    """Catches: an hourly run going red because a screen held the lease at that minute."""
    run, calls = _scripted((75, LEASE_OUT, ""), (0, "kr/model-a\n", ""))
    waits: list[float] = []
    check = acceptance._cli_check(
        "route",
        ["route", "--terse", "x"],
        5,
        acceptance.judge_route,
        "http://gw",
        _run_cli=run,
        _wait_for_lease=lambda: waits.append(1) or 12.5,
    )
    assert check.passed and len(calls) == 2 and len(waits) == 1
    first, second = check.detail["attempts"]
    assert first["exit_code"] == 75 and first["lease_wait_seconds"] == 12.5
    assert "lease_held" in first["reason"]
    assert second["attempt"] == 2 and second["exit_code"] == 0
    assert "refresh lease was held" in check.reason


def test_acceptance_fails_when_the_lease_is_still_held_after_one_retry() -> None:
    run, calls = _scripted((75, LEASE_OUT, ""), (75, LEASE_OUT, ""))
    check = acceptance._cli_check(
        "choose",
        ["choose"],
        5,
        acceptance.judge_choose,
        "http://gw",
        _run_cli=run,
        _wait_for_lease=lambda: 600.0,
    )
    assert not check.passed and len(calls) == 2  # bounded: exactly one retry
    assert len(check.detail["attempts"]) == 2


def test_acceptance_does_not_retry_plain_no_eligible_route() -> None:
    """Catches: the lease retry hiding a real no-route failure."""
    run, calls = _scripted((1, NO_ROUTE_OUT, ""))

    def never() -> float:
        raise AssertionError("no_eligible_route must not wait for the lease")

    check = acceptance._cli_check(
        "route",
        ["route"],
        5,
        acceptance.judge_route,
        "http://gw",
        _run_cli=run,
        _wait_for_lease=never,
    )
    assert not check.passed and len(calls) == 1
    assert "no_eligible_route" in check.reason and "attempts" not in check.detail


def test_lease_wait_is_bounded_when_the_lease_never_frees() -> None:
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    waited = acceptance.wait_for_refresh_lease(
        live=lambda: True, sleep=sleep, monotonic=lambda: clock[0]
    )
    assert waited == acceptance.LEASE_WAIT_SECONDS
    assert acceptance.wait_for_refresh_lease(live=lambda: False, sleep=sleep) < 1


# -- D5: relay failover after an in-band refusal ---------------------------------


def test_relay_fails_over_after_a_refusal_without_an_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches: one upstream call, then 402, although a second admitted free route answers.

    The acceptance serve check sends no idempotency key. A refusal produced no
    output, so the second POST cannot repeat an effect.
    """
    sent: list[str] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sent.append(model)
        if len(sent) == 1:
            return httpx.Response(200, json=refusal_body(model))
        return httpx.Response(200, json=answer_body(model))

    feedback._prepare(monkeypatch, transport)
    with TestClient(api.app) as client:
        response = client.post("/v1/chat/completions", json=feedback._request_body())
    assert len(sent) == 2 and sent[0] != sent[1]
    assert response.status_code == 200
    assert response.headers["x-verdict-model"] == sent[1]


def test_relay_does_not_retry_a_real_5xx_without_an_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal exception must not relax the idempotency rule for other failures."""
    sent: list[str] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["model"])
        return httpx.Response(503, json={"error": {"message": "server lost reply"}})

    feedback._prepare(monkeypatch, transport)
    with TestClient(api.app) as client:
        response = client.post("/v1/chat/completions", json=feedback._request_body())
    assert len(sent) == 1 and response.status_code == 503


# -- D6: acceptance rescreen hints ------------------------------------------------


def _acceptance_verdict(route: str, eligible: bool = True) -> dict[str, Any]:
    return {
        "route_id": route,
        "provider": route.split("/")[0],
        "capacity_class": "free",
        "reached": "TASK_ELIGIBLE" if eligible else "ENTITLED",
        "reason": "ranked" if eligible else "no_agentic_probe",
        "supports_tools": True,
        "agentic_capability": {"qualified": True},
    }


def _agentic_pass() -> ProbeResult:
    return ProbeResult(
        category=CATEGORY_OK, chat_ok=True, tool_ok=True, probe_class="agentic", agentic_ok=True
    )


def _seed_proof(route: str, at: datetime) -> None:
    """A route whose probe proof passed at ``at`` (a fresh cache object, saved)."""
    cache = HealthCache(default_cache_path())
    cache.record(route, _agentic_pass(), at)
    cache.save()


def _hold(route: str, *, at: datetime, source: str) -> None:
    """Make ``route`` recovering. Runs on its own cache object, before any other write."""
    HealthCache(default_cache_path()).record_agentic_failure([route], at=at, source=source)


def _tool_reply(body: dict[str, Any]) -> tuple[int, Any]:
    turn2 = any(m.get("role") == "tool" for m in body.get("messages", []))
    name = "write_file" if turn2 else "read_file"
    args = (
        {"path": "out.txt", "content": "VERDICT ACCEPTANCE PROBE 7"}
        if turn2
        else {"path": "notes.txt"}
    )
    call = {"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}
    return 200, {"choices": [{"message": {"content": "", "tool_calls": [call]}}]}


def _behaving_post(behaviour: dict[str, Any]) -> Any:
    """A fake gateway: per route ``model`` (no tool call), an HTTP status, or an exception."""

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        what = behaviour.get(body["model"])
        if isinstance(what, BaseException):
            raise what
        if what == "model":
            return 200, {"choices": [{"message": {"content": "no tool for you"}}]}
        if isinstance(what, int):
            return what, None
        return _tool_reply(body)

    return post


def _acceptance_run(
    monkeypatch: pytest.MonkeyPatch,
    routes: list[str],
    post: Any,
    *,
    extra_verdicts: list[dict[str, Any]] | None = None,
) -> Any:
    verdicts = [_acceptance_verdict(route) for route in routes] + (extra_verdicts or [])

    def run_cli(args: list[str], timeout: float, env: Any) -> tuple[int, str, str]:
        return 0, json.dumps({"verdicts": verdicts}), ""

    def gateway_get(base: str, key: Any, path: str, timeout: float = 60) -> Any:
        if "synced" in path:
            synced: dict[str, list[dict[str, str]]] = {}
            for route in routes:
                provider, _, model = route.partition("/")
                synced.setdefault(provider, []).append({"id": model})
            return synced
        if path == "/v1/models":
            return {"data": [{"id": route} for route in routes]}
        return {"connections": []}

    monkeypatch.setattr(acceptance, "gateway_get", gateway_get)
    monkeypatch.setattr(acceptance_toolcheck, "gateway_post", lambda *a, **k: post)
    return acceptance.eligibility_check("http://gw", None, seed="s", _run_cli=run_cli)


def _routes(count: int) -> list[str]:
    return [f"fakeprov/r{index}" for index in range(count)]


def _entry(route: str) -> Any:
    return HealthCache(default_cache_path()).entry(route)


def test_acceptance_failing_all_listed_produces_rescreen_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed route failing both attempts on a model reply is held and gets a rescreen hint.

    The failure is recorded as recovery only; the route's own proof fields do not move.
    """
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/failing-route"
    proved_at = datetime.now(timezone.utc) - timedelta(hours=1)
    _seed_proof(route, proved_at)

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality.get("rescreen_requested") == [route], (
        f"route failing both attempts must produce a rescreen hint; got {quality!r}"
    )
    assert quality["agentic_failure_recorded"] == [route]
    entry = _entry(route)
    assert entry is not None
    assert entry.agentic_recovering is True
    assert entry.agentic_pass_streak == 0
    assert entry.agentic_failure_source == "acceptance_independent_check"
    assert entry.agentic_ok is True
    assert entry.agentic_checked_at == proved_at
    assert route in HealthCache(default_cache_path()).rescreen_requests()


def test_acceptance_failure_with_no_entry_creates_the_minimal_recovering_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/never-probed"

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    assert check.detail["independent_check"]["agentic_failure_recorded"] == [route]
    entry = _entry(route)
    assert entry is not None and entry.agentic_recovering is True
    assert entry.agentic_ok is not True and entry.agentic_checked_at is None


def test_acceptance_run_with_only_account_outcomes_records_nothing_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 5: no measured routes means nothing to record, no guard, no error."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    routes = _routes(8)

    check = _acceptance_run(monkeypatch, routes, _behaving_post({r: 429 for r in routes}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert "recording_suppressed" not in quality
    assert "agentic_failure_recorded_error" not in quality
    assert quality.get("rescreen_requested", []) == []
    assert all(_entry(route) is None for route in routes)


def test_acceptance_account_outcome_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    routes = _routes(3)

    check = _acceptance_run(monkeypatch, routes, _behaving_post({routes[0]: 403}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert _entry(routes[0]) is None


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(UntrustedReplyError("omniroute_cache_hit"), id="cache-hit"),
        pytest.param(400, id="http-400"),
        pytest.param(404, id="http-404"),
        pytest.param(422, id="http-422"),
        pytest.param(500, id="http-500"),
        pytest.param(502, id="http-502"),
        pytest.param(ConnectionRefusedError("refused"), id="connection-error"),
    ],
)
def test_acceptance_failure_not_from_the_model_records_nothing_but_queues_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    proved_at = datetime.now(timezone.utc) - timedelta(hours=1)
    _seed_proof(route, proved_at)

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: outcome}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert quality["rescreen_requested"] == [route]
    entry = _entry(route)
    assert entry is not None and entry.agentic_recovering is False
    assert route in HealthCache(default_cache_path()).rescreen_requests()


def test_acceptance_mass_failure_is_suppressed_as_gateway_suspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3 failures of 8 measured routes (one model, two 502): record none, queue all hints."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    routes = _routes(8)
    post = _behaving_post({routes[0]: "model", routes[1]: 502, routes[2]: 502})

    check = _acceptance_run(monkeypatch, routes, post)

    quality = check.detail["independent_check"]
    assert quality["recording_suppressed"] == "gateway_suspect"
    assert quality["agentic_failure_recorded"] == []
    assert quality["rescreen_requested"] == sorted(routes[:3])
    assert all(_entry(route) is None for route in routes)


def test_acceptance_two_model_failures_of_eight_are_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    routes = _routes(8)

    check = _acceptance_run(
        monkeypatch, routes, _behaving_post({routes[3]: "model", routes[5]: "model"})
    )

    quality = check.detail["independent_check"]
    assert "recording_suppressed" not in quality
    assert quality["agentic_failure_recorded"] == [routes[3], routes[5]]
    recovering = [r for r in routes if (_entry(r) is not None and _entry(r).agentic_recovering)]
    assert recovering == [routes[3], routes[5]]


def test_acceptance_guard_denominator_excludes_account_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The numerator is every failed measured route; account routes are not measured."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    routes = _routes(8)
    behaviour: dict[str, Any] = {r: 429 for r in routes[3:]}
    behaviour |= {routes[0]: "model", routes[1]: "model", routes[2]: "model"}

    check = _acceptance_run(monkeypatch, routes, _behaving_post(behaviour))

    quality = check.detail["independent_check"]
    assert quality["recording_suppressed"] == "gateway_suspect"
    assert quality["agentic_failure_recorded"] == []


def test_acceptance_cache_error_does_not_fail_the_run_and_still_queues_the_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"

    def broken(self: HealthCache, routes: Any, *, at: datetime, source: str) -> list[str]:
        raise OSError("disk full")

    monkeypatch.setattr(HealthCache, "record_agentic_failure", broken)

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded_error"] == "OSError"
    assert quality["agentic_failure_recorded"] == []
    assert quality["rescreen_requested"] == [route]
    assert "precision" in quality


def test_acceptance_ignores_a_stale_failure_time_and_records_an_equal_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time recorded is the start of the final failing attempt (ties go to the failure)."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    started = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(acceptance_toolcheck, "_utcnow", lambda: started)
    stale, tied = "fakeprov/stale", "fakeprov/tied"
    _seed_proof(stale, started + timedelta(minutes=1))
    _seed_proof(tied, started)

    check = _acceptance_run(
        monkeypatch, [stale, tied], _behaving_post({stale: "model", tied: "model"})
    )

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == [tied]
    stale_entry, tied_entry = _entry(stale), _entry(tied)
    assert stale_entry is not None and stale_entry.agentic_recovering is False
    assert tied_entry is not None and tied_entry.agentic_recovering is True
    assert tied_entry.agentic_failure_at == started


def test_acceptance_precision_counts_the_failing_route_and_caught_counts_it_when_qualified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality["precision"] == 0.0
    assert quality["caught_by_acceptance"] == 1


@pytest.mark.parametrize("setup", ["no-entry", "stale-proof", "already-recovering"])
def test_caught_by_acceptance_skips_a_route_whose_proof_was_not_qualified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: str
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    now = datetime.now(timezone.utc)
    if setup == "stale-proof":
        _seed_proof(route, now - timedelta(hours=30))
    if setup == "already-recovering":
        _seed_proof(route, now - timedelta(hours=2))
        _hold(route, at=now - timedelta(hours=1), source="agentic_probe")

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality["caught_by_acceptance"] == 0
    assert quality["precision"] == 0.0


def test_caught_by_acceptance_ignores_failures_that_are_not_the_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: 502}))

    assert check.detail["independent_check"]["caught_by_acceptance"] == 0


def _held_run(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, str], capacities: dict[str, str]
) -> dict[str, Any]:
    """A clean run over one passing route, with ``held`` routes already in the cache."""
    now = datetime.now(timezone.utc)
    for route, source in held.items():
        _seed_proof(route, now - timedelta(hours=3))
        _hold(route, at=now - timedelta(hours=2), source=source)
    extra = [
        {**_acceptance_verdict(route, eligible=False), "capacity_class": capacity}
        for route, capacity in capacities.items()
    ]
    check = _acceptance_run(monkeypatch, ["fakeprov/ok"], _behaving_post({}), extra_verdicts=extra)
    quality: dict[str, Any] = check.detail["independent_check"]
    return quality


def test_held_by_acceptance_counts_free_and_unknown_routes_held_by_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    acceptance_source = "acceptance_independent_check"
    quality = _held_run(
        monkeypatch,
        {
            "free/held": acceptance_source,
            "unknown/held": acceptance_source,
            "gone/held": acceptance_source,  # absent from the verdicts: counts as UNKNOWN
            "free/probe-held": "agentic_probe",  # the latest failure was a probe failure
            "sub/held": acceptance_source,
            "metered/held": acceptance_source,
        },
        {
            "free/held": "free",
            "unknown/held": "unknown",
            "free/probe-held": "free",
            "sub/held": "subscription",
            "metered/held": "metered",
        },
    )
    assert quality["held_by_acceptance"] == 3


def test_held_by_acceptance_drops_a_route_after_a_later_probe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "free/held"
    now = datetime.now(timezone.utc)
    _seed_proof(route, now - timedelta(hours=5))
    _hold(route, at=now - timedelta(hours=4), source="acceptance_independent_check")
    _hold(route, at=now - timedelta(hours=3), source="agentic_probe")

    quality = _held_run(monkeypatch, {}, {route: "free"})

    assert quality["held_by_acceptance"] == 0


def test_held_by_acceptance_counts_the_failure_this_run_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    assert check.detail["independent_check"]["held_by_acceptance"] == 1


def test_acceptance_trend_pairs_this_run_with_the_previous_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    directory = tmp_path / "acceptance"
    directory.mkdir()
    previous = {
        "checks": [
            {
                "name": "eligibility",
                "detail": {
                    "independent_check": {"caught_by_acceptance": 2, "held_by_acceptance": 5}
                },
            }
        ]
    }
    (directory / "20261211T080000Z.json").write_text(json.dumps(previous))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    assert check.detail["recovery_trend"] == {
        "caught_by_acceptance": {"previous": 2, "current": 1},
        "held_by_acceptance": {"previous": 5, "current": 1},
    }


def test_acceptance_trend_has_no_previous_on_the_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))

    check = _acceptance_run(monkeypatch, ["fakeprov/r0"], _behaving_post({}))

    assert check.detail["recovery_trend"] == {
        "caught_by_acceptance": {"previous": None, "current": 0},
        "held_by_acceptance": {"previous": None, "current": 0},
    }


def test_acceptance_failing_one_attempt_then_passing_does_not_produce_rescreen_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug 1a negative: a route that passes on retry must not produce a rescreen hint."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))

    route = "fakeprov/flaky-route"

    def run_cli(args: list[str], timeout: float, env: Any) -> tuple[int, str, str]:
        return 0, json.dumps({"verdicts": [_acceptance_verdict(route)]}), ""

    def gateway_get(base: str, key: Any, path: str, timeout: float = 60) -> Any:
        if "synced" in path:
            return {"fakeprov": [{"id": "flaky-route"}]}
        if path == "/v1/models":
            return {"data": [{"id": route}]}
        return {"connections": []}

    _calls: dict[str, int] = {}

    def fail_once(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        route = body["model"]
        _calls[route] = _calls.get(route, 0) + 1
        if _calls[route] == 1:
            return 502, None
        # second attempt: answer with a passing tool call
        turn2 = any(m.get("role") == "tool" for m in body.get("messages", []))
        name = "write_file" if turn2 else "read_file"
        call_args = (
            {"path": "out.txt", "content": "VERDICT ACCEPTANCE PROBE 7"}
            if turn2
            else {"path": "notes.txt"}
        )
        tool_call = {"id": "c1", "function": {"name": name, "arguments": json.dumps(call_args)}}
        return 200, {"choices": [{"message": {"content": "", "tool_calls": [tool_call]}}]}

    monkeypatch.setattr(acceptance, "gateway_get", gateway_get)
    monkeypatch.setattr(acceptance_toolcheck, "gateway_post", lambda *a, **k: fail_once)

    check = acceptance.eligibility_check("http://gw", None, seed="s", _run_cli=run_cli)

    quality = check.detail["independent_check"]
    assert quality.get("rescreen_requested", []) == [], (
        "a route that passes on retry must not produce a rescreen hint"
    )

    from verdict.orchestration.health_cache import HealthCache, default_cache_path

    assert route not in HealthCache(default_cache_path()).rescreen_requests()


def _scripted_post(script: dict[str, list[Any]]) -> Any:
    """Per route, the n-th request gets the n-th entry: ``model``, a status, or an exception."""
    sent: dict[str, int] = {}

    def post(path: str, body: dict[str, Any]) -> tuple[int, Any]:
        route = body["model"]
        if any(m.get("role") == "tool" for m in body.get("messages", [])):
            return _tool_reply(body)
        index = sent[route] = sent.get(route, -1) + 1
        what = script[route][min(index, len(script[route]) - 1)]
        if isinstance(what, BaseException):
            raise what
        if what == "model":
            return 200, {"choices": [{"message": {"content": "no tool for you"}}]}
        return what, None

    return post


@pytest.mark.parametrize(
    "first",
    [UntrustedReplyError("omniroute_cache_hit"), 502, 404],
    ids=["cache-then-model", "502-then-model", "404-then-model"],
)
def test_a_non_model_first_attempt_records_nothing_and_does_not_count_as_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: Any
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _scripted_post({route: [first, "model"]}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert quality["rescreen_requested"] == [route]
    assert quality["caught_by_acceptance"] == 0
    entry = _entry(route)
    assert entry is not None and entry.agentic_recovering is False


def test_model_then_model_is_recorded_and_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))

    check = _acceptance_run(monkeypatch, [route], _scripted_post({route: ["model", "model"]}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == [route]
    assert quality["caught_by_acceptance"] == 1


def test_no_model_failure_to_record_opens_no_cache_for_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that has nothing to record makes no write call, so a bad cache cannot be named."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"

    def broken(self: HealthCache, routes: Any, *, at: datetime, source: str) -> list[str]:
        raise AssertionError("record_agentic_failure must not run with nothing to record")

    monkeypatch.setattr(HealthCache, "record_agentic_failure", broken)

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: 502}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert "agentic_failure_recorded_error" not in quality


def test_a_health_cache_that_cannot_be_read_gives_null_counts_and_names_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    default_cache_path().parent.mkdir(parents=True, exist_ok=True)
    default_cache_path().write_text("{not json")

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality["recovery_read_error"]
    assert quality["caught_by_acceptance"] is None
    assert quality["held_by_acceptance"] is None
    assert check.detail["recovery_trend"]["caught_by_acceptance"]["current"] is None


def test_a_bad_capacity_class_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review item 7: a malformed capacity_class is reported, never raised out of acceptance."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    now = datetime.now(timezone.utc)
    _seed_proof("odd/held", now - timedelta(hours=3))
    _hold("odd/held", at=now - timedelta(hours=2), source="acceptance_independent_check")

    quality = _held_run(monkeypatch, {}, {"odd/held": "fre"})

    assert quality["recovery_report_error"] == "ValueError"
    assert quality["caught_by_acceptance"] is None
    assert quality["held_by_acceptance"] is None
    assert "precision" in quality


def test_a_corrupt_cache_is_not_named_as_a_write_error_when_nothing_was_to_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    default_cache_path().parent.mkdir(parents=True, exist_ok=True)
    default_cache_path().write_text("{not json")

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: 502}))

    quality = check.detail["independent_check"]
    assert quality["agentic_failure_recorded"] == []
    assert "agentic_failure_recorded_error" not in quality


def test_a_read_failure_after_the_write_is_named_and_keeps_the_first_read_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First read fine, the read that counts held routes fails: null and named, not silent."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    route = "fakeprov/r0"
    _seed_proof(route, datetime.now(timezone.utc) - timedelta(hours=1))
    reads = {"count": 0}
    real = acceptance._read_health_cache

    def second_read_fails(*args: Any, **kwargs: Any) -> Any:
        reads["count"] += 1
        return real(*args, **kwargs) if reads["count"] == 1 else (None, "OSError")

    monkeypatch.setattr(acceptance, "_read_health_cache", second_read_fails)

    check = _acceptance_run(monkeypatch, [route], _behaving_post({route: "model"}))

    quality = check.detail["independent_check"]
    assert quality["caught_by_acceptance"] == 1  # the first read worked
    assert quality["held_by_acceptance"] is None
    assert "OSError" in quality["recovery_read_error"]
    assert check.detail["recovery_trend"]["held_by_acceptance"]["current"] is None


def test_both_read_failures_are_named_when_neither_read_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path))
    monkeypatch.setattr(acceptance, "_read_health_cache", lambda: (None, "OSError"))

    check = _acceptance_run(monkeypatch, ["fakeprov/r0"], _behaving_post({}))

    quality = check.detail["independent_check"]
    assert quality["caught_by_acceptance"] is None
    assert quality["held_by_acceptance"] is None
    assert quality["recovery_read_error"] == "OSError"


def test_screen_dispatches_only_remaining_hard_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = [AdmittedRoute(f"p0/m{i}", "p0", "free", pool="p0") for i in range(10)]
    screens: list[list[str]] = []

    def screen(provider: str, model_ids: list[str], timeout: float) -> dict[str, dict[str, str]]:
        screens.append(list(model_ids))
        return {model_id: {"status": "ok"} for model_id in model_ids} | {
            "p0/evil": {"status": "ok"}
        }

    prober, _ = _reprobe_prober(
        tmp_path,
        monkeypatch,
        routes,
        unproven=frozenset(routes),
        max_requests=10,
        agentic_max_routes=10,
        screen_transport=screen,
    )
    monkeypatch.setattr(prober.cache, "consume", lambda *args, **kwargs: True)
    prober._request_cap = 10
    stats = CycleStats()
    stats.requests = 6
    survivors = prober._screen(routes, stats, deadline=prober.monotonic() + 30)

    assert len(screens) == 1
    assert len(screens[0]) == 4
    assert stats.requests == 10
    assert len(survivors) == 4


def test_reprobe_failed_screen_is_not_a_request_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def screen(provider: str, model_ids: list[str], timeout: float) -> dict[str, dict[str, Any]]:
        return {m: {"status": "error", "statusCode": 404, "error": "private"} for m in model_ids}

    prober, sent = _reprobe_prober(
        tmp_path,
        monkeypatch,
        [AdmittedRoute("pa/m", "pa", "free")],
        max_requests=4,
        reprobe_routes=frozenset({"pa/m"}),
        screen_transport=screen,
    )
    stats = CycleStats()
    prober.run_agentic_probes(stats)
    assert stats.requests == stats.screened == 1
    assert sent == []
    assert stats.to_dict()["reprobe"] == {"queued": [], "skipped": {"pa/m": "screen_failed"}}
