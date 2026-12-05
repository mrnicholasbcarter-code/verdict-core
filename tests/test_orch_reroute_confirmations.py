"""Offline checks for a single durable worker-reroute confirmation batch."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from verdict.orchestration.receipt import EventLog
from verdict.orchestration.reroute_confirmation import (
    ProbeObservation,
    RerouteConfirmations,
    openai_reroute_probe,
)
from verdict.subagent_selection import HealthResult


def _batch(run_dir: Path, **kwargs: Any) -> RerouteConfirmations:
    events = EventLog(run_dir / "events.jsonl")
    return RerouteConfirmations(
        run_dir,
        "worker",
        kwargs.pop("emit", events.emit),
        remaining_seconds=kwargs.pop("remaining_seconds", lambda: 60.0),
        cancelled=kwargs.pop("cancelled", lambda: False),
        **kwargs,
    )


def test_reroute_reservation_has_one_winner_and_survives_resume(tmp_path: Path) -> None:
    first, second = (_batch(tmp_path) for _ in range(2))
    with ThreadPoolExecutor(2) as pool:
        won = list(pool.map(lambda batch: batch.reserve(8, 11), (first, second)))
    assert sorted(won) == [False, True]
    assert not _batch(tmp_path).reserve(8, 11)
    events = EventLog(tmp_path / "events.jsonl").read()
    assert [(e.node_id, e.data["state"]) for e in events] == [("worker", "RESERVED")]


def test_failed_reservation_audit_neither_authorizes_nor_burns_the_batch(tmp_path: Path) -> None:
    def failed_audit(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("fixture write failure")

    batch = _batch(tmp_path, emit=failed_audit, probe=lambda *_: None)
    assert not batch.reserve(8, 11)  # nothing sent
    assert batch.stop_reason == "reservation_unavailable"
    # The claim was released: a later, healthy reservation still gets the batch.
    healthy = _batch(tmp_path, probe=lambda *_: ProbeObservation(HealthResult(True, ""), 1))
    assert healthy.reserve(8, 11)


def test_batch_debits_request_and_byte_limits(tmp_path: Path) -> None:
    sent: list[tuple[str, int]] = []

    def probe(route: str, timeout: float, max_bytes: int, cancelled: Any) -> ProbeObservation:
        assert 0 < timeout <= 60.0
        assert not cancelled()
        sent.append((route, max_bytes))
        return ProbeObservation(HealthResult(False, "upstream"), 131_072)

    batch = _batch(tmp_path, probe=probe)
    assert batch.reserve(8, 11)
    for i in range(8):
        assert batch.confirm(f"cc/{i}", "cc") == HealthResult(False, "upstream")
    assert batch.confirm("cc/8", "cc") is None
    assert batch.requests == 8
    assert batch.response_bytes == 1_048_576
    assert sent == [(f"cc/{i}", 1_048_576 - i * 131_072) for i in range(8)]
    batch.finish("exhausted")
    outcome = EventLog(tmp_path / "events.jsonl").read()[-1].data
    assert outcome["first_pass_probes"] == 8
    assert outcome["extra_probes"] == 8
    assert outcome["providers"] == {"cc": 8}
    assert outcome["stop_reason"] == "request_limit"


def test_byte_exhaustion_stops_before_request_ceiling(tmp_path: Path) -> None:
    calls = 0

    def probe(*_: Any) -> ProbeObservation:
        nonlocal calls
        calls += 1
        return ProbeObservation(None, 1_048_576, "response_byte_limit")

    batch = _batch(tmp_path, probe=probe)
    assert batch.reserve(8, 1)
    assert batch.confirm("cc/a", "cc") is None
    assert batch.stop_reason == "response_byte_limit"
    assert batch.confirm("cc/b", "cc") is None
    assert batch.requests == 1 and calls == 1


def test_transport_requires_exact_served_route_and_bounds_wire_bytes() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={
                "X-OmniRoute-Provider": "cc",
                "X-OmniRoute-Model": "wanted",
                "Content-Length": "999999",
            },
            content=b"x" * 2048,
        )

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler), clock=lambda: 0.0
    )
    wrong = probe("cc/other", 20.0, 4096, lambda: False)
    assert wrong.result is not None
    assert (wrong.result.healthy, wrong.result.category) == (False, "served_identity_mismatch")
    assert wrong.response_bytes == 0
    right = probe("cc/wanted", 20.0, 4096, lambda: False)
    assert right.result is not None
    assert (right.result.healthy, right.result.category) == (False, "response_byte_limit")
    assert right.response_bytes == 4097  # over-report by 1 so batch records byte limit
    assert seen[0]["model"] == "cc/other" and seen[0]["max_tokens"] == 1


def test_transport_stops_on_cancel_and_does_not_retry_or_redirect() -> None:
    calls = 0
    cancelled = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls, cancelled
        calls += 1
        cancelled = True
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:1/elsewhere"})

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler), clock=lambda: 0.0
    )
    out = probe("cc/a", 20.0, 4096, lambda: cancelled)
    assert calls == 1
    assert out.result is None and out.response_bytes == 0


def test_cancelled_or_expired_authority_does_not_send(tmp_path: Path) -> None:
    def forbidden_probe(*_: Any) -> ProbeObservation:
        raise AssertionError("no send is authorized")

    for reason in ("cancelled", "deadline"):
        state: dict[str, Any] = {"cancelled": False, "remaining": 30.0}
        batch = _batch(
            tmp_path / reason,
            remaining_seconds=lambda s=state: float(s["remaining"]),
            cancelled=lambda s=state: bool(s["cancelled"]),
            probe=forbidden_probe,
        )
        assert batch.reserve(8, 1)
        if reason == "cancelled":
            state["cancelled"] = True
        else:
            state["remaining"] = 0.0
        assert batch.confirm("cc/a", "cc") is None
        assert batch.stop_reason == reason
        assert batch.requests == 0


def test_ladder_continues_past_the_first_pass_cap_for_a_reroute(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """The reroute batch confirms the one candidate the first pass had to defer."""
    from tests.test_orch_eligibility import NOW, REQ, conn, row
    from verdict.admission import RuntimeEvidence, admit
    from verdict.orchestration.eligibility import EligibilityLadder

    billing_overlay_subscription([("cc", "oauth")])
    routes = [f"cc/r{i}" for i in range(2)]
    rows = [row(route, owned_by="cc") for route in routes]
    connections = [conn("cc")]
    ladder = EligibilityLadder(
        rows,
        connections,
        lambda _route: HealthResult(False, "rate_limited"),
        tmp_path / "state.json",
        harness_visible=lambda _r: True,
        admitted=admit(rows, connections, RuntimeEvidence(), now=NOW),
        prefer_providers=("cc",),
        max_probes_per_select=1,
    )
    no_batch = ladder.select(REQ, now=NOW)
    assert no_batch[0] is None, "without authority a capped miss stays a miss"
    by_no_batch = {v.route_id: v for v in no_batch[1]}
    assert any(v.reason == "probe_budget_exhausted" for v in by_no_batch.values())

    # A fresh ladder over the same routes so the first pass starts clean; the
    # point under test is the continuation, not reusing a cooled health cache.
    healthy = lambda *_a: ProbeObservation(HealthResult(True, "healthy"), 32)  # noqa: E731
    batch = _batch(tmp_path, probe=healthy)
    rerun = EligibilityLadder(
        rows,
        connections,
        lambda _route: HealthResult(False, "rate_limited"),
        tmp_path / "state2.json",
        harness_visible=lambda _r: True,
        admitted=admit(rows, connections, RuntimeEvidence(), now=NOW),
        prefer_providers=("cc",),
        max_probes_per_select=1,
    )
    chosen, verdicts = rerun.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is not None and chosen.route_id in routes
    assert batch.requests == 1 and batch.stop_reason == "selected"
    assert {v.route_id: v for v in verdicts}[chosen.route_id].reason == "selected"


def test_exhausted_batch_records_the_real_reason_not_cancelled(tmp_path: Path) -> None:
    batch = _batch(tmp_path, probe=lambda *_: ProbeObservation(HealthResult(False, "x"), 1))
    assert batch.reserve(8, 1)
    batch.finish("exhausted", deferred_remaining=1)
    finished = EventLog(tmp_path / "events.jsonl").read()[-1].data
    assert finished["state"] == "FINISHED"
    assert finished["stop_reason"] == "exhausted"


def test_run_scoped_batch_refuses_a_second_node(tmp_path: Path) -> None:
    """One batch per run: a claim survives finish() and a fresh object."""
    probe = lambda *_: ProbeObservation(HealthResult(True, "healthy"), 1)  # noqa: E731
    first = _batch(tmp_path, probe=probe)
    assert first.reserve(8, 2)
    assert first.confirm("cc/a", "cc") is not None
    first.finish("selected")
    second = _batch(tmp_path, probe=probe)
    assert not second.reserve(8, 2)
    assert second.stop_reason == "reservation_spent"
