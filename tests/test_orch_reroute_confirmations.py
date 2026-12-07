"""Offline checks for a single durable worker-reroute confirmation batch."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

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


def test_claim_fsync_failure_releases_only_its_own_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch = _batch(tmp_path)
    claim = tmp_path / "reroute-confirmations.claim"
    real_fsync = os.fsync

    def fail_claim_fsync(fd: int) -> None:
        if not claim.exists():
            real_fsync(fd)
            return
        raise OSError("claim fsync failed")

    monkeypatch.setattr(os, "fsync", fail_claim_fsync)
    assert not batch.reserve(8, 11)
    assert batch.stop_reason == "reservation_unavailable"
    assert not claim.exists()


@pytest.mark.parametrize("failure", ["directory_open", "directory_fsync", "events_read", "audit"])
def test_pre_send_failure_leaves_no_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import stat

    def fail_audit(*args: Any, **kwargs: Any) -> None:
        raise OSError("fixture audit write failure")

    batch = _batch(tmp_path, **({"emit": fail_audit} if failure == "audit" else {}))
    claim = tmp_path / "reroute-confirmations.claim"
    real_open, real_fsync, real_read = os.open, os.fsync, EventLog.read

    def fail_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if failure == "directory_open" and path == tmp_path and flags & os.O_DIRECTORY:
            raise OSError("fixture directory open failure")
        return real_open(path, flags, *args, **kwargs)

    def fail_fsync(fd: int) -> None:
        if failure == "directory_fsync" and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("fixture directory fsync failure")
        real_fsync(fd)

    def fail_read(log: EventLog) -> Any:
        if failure == "events_read" and claim.exists():
            raise OSError("fixture event-log read failure")
        return real_read(log)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail_open)
        patch.setattr(os, "fsync", fail_fsync)
        patch.setattr(EventLog, "read", fail_read)
        assert not batch.reserve(8, 1)
    assert batch.stop_reason == "reservation_unavailable"
    assert batch.requests == 0
    assert not claim.exists()
    assert _batch(tmp_path).reserve(8, 1)


def test_failed_reservation_audit_keeps_a_replacement_claim(tmp_path: Path) -> None:
    claim = tmp_path / "reroute-confirmations.claim"
    first_claim = tmp_path / "first-claim"

    def replace_claim_and_fail(*args: Any, **kwargs: Any) -> None:
        claim.rename(first_claim)
        with claim.open("x") as replacement:
            replacement.write("contender")
        raise OSError("fixture audit write failure")

    batch = _batch(tmp_path, emit=replace_claim_and_fail)
    assert not batch.reserve(8, 1)
    assert claim.read_text() == "contender"
    assert not _batch(tmp_path).reserve(8, 1)


async def test_oversized_wire_chunk_is_rejected_without_waiting_for_the_next_chunk() -> None:
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"x" * 8193
            pytest.fail("read past an oversized raw transport chunk")

    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"},
                stream=Stream(),
            )

    out = await openai_reroute_probe("http://127.0.0.1:20128/v1", transport=Transport())(
        "cc/wanted", 5.0, 8192, lambda: False
    )
    assert out.result is not None and out.result.category == "response_byte_limit"
    assert out.response_bytes == 8193


async def test_cancellation_before_stream_completion_cannot_mint_health() -> None:
    cancelled = asyncio.Event()
    body = b'{"choices":[{"message":{"role":"assistant","content":"OK"}}]}'

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            cancelled.set()
            yield body

    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"},
            stream=Stream(),
        )

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler)
    )
    out = await probe("cc/wanted", 5.0, 8192, cancelled.is_set)
    assert out.result is None and out.stop_reason == "cancelled"
    assert out.response_bytes == len(body)


async def test_transport_cancels_an_inflight_send_before_headers() -> None:
    cancelled = asyncio.Event()
    stopped = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        cancelled.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()
        raise AssertionError("the request must be cancelled")

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler)
    )
    out = await asyncio.wait_for(probe("cc/wanted", 5.0, 8192, cancelled.is_set), timeout=1.0)
    assert out.stop_reason == "cancelled"
    assert stopped.is_set()


async def test_chunked_response_cannot_overrun_batch_byte_budget() -> None:
    class ChunkedTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.maximum_chunk = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert request.headers["content-type"] == "application/json"

            class Stream(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    yield b"x" * 4096
                    transport.maximum_chunk = 4096
                    yield b"y" * 4096

                async def aclose(self) -> None:
                    return None

            return httpx.Response(
                200,
                request=request,
                headers={"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"},
                stream=Stream(),
            )

        async def aclose(self) -> None:
            return None

    transport = ChunkedTransport()
    out = await openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=transport, clock=lambda: 0.0
    )("cc/wanted", 5.0, 4096, lambda: False)
    assert out.result is not None and out.result.category == "response_byte_limit"
    assert out.response_bytes == 4097
    assert transport.maximum_chunk == 4096


def test_transport_exception_is_accounted_without_retrying_route(tmp_path: Path) -> None:
    calls: list[str] = []

    async def raising_probe(route: str, *_args: Any) -> ProbeObservation:
        calls.append(route)
        raise RuntimeError("synthetic transport failure")

    batch = _batch(tmp_path, probe=raising_probe)
    assert batch.reserve(8, 2)
    assert batch.confirm("cc/a", "cc") is None
    assert batch.stop_reason == "transport_exception"
    assert batch.requests == 1 and calls == ["cc/a"]
    assert batch.confirm("cc/a", "cc") is None
    assert batch.confirm("cc/b", "cc") is None
    assert all(
        "synthetic transport failure" not in str(e.data)
        for e in EventLog(tmp_path / "events.jsonl").read()
    )
    batch.finish("exhausted", deferred_remaining=1)
    log = tmp_path / "events.jsonl"
    finished = EventLog(log).read()[-1].data
    assert finished["stop_reason"] == "transport_exception"
    assert finished["extra_probes"] == 1 and finished["providers"] == {"cc": 1}
    assert "synthetic transport failure" not in log.read_text()
    assert not _batch(tmp_path).reserve(8, 2)


async def test_async_transport_deadline_cancels_trickling_response() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            started.set()
            yield b"{"
            await asyncio.sleep(1.0)
            yield b"}"

        async def aclose(self) -> None:
            closed.set()

    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"},
            stream=SlowBody(),
        )

    result = await openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler)
    )("cc/wanted", 0.05, 4096, lambda: False)
    assert closed.is_set()
    assert result.response_bytes == 1
    assert started.is_set()
    assert result.result is None and result.stop_reason == "deadline"


def test_batch_debits_request_and_byte_limits(tmp_path: Path) -> None:
    sent: list[tuple[str, int]] = []

    async def probe(route: str, timeout: float, max_bytes: int, cancelled: Any) -> ProbeObservation:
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

    async def probe(*_: Any) -> ProbeObservation:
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

    async def handler(request: httpx.Request) -> httpx.Response:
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
    wrong = asyncio.run(probe("cc/other", 20.0, 4096, lambda: False))
    assert wrong.result is not None
    assert (wrong.result.healthy, wrong.result.category) == (False, "served_identity_mismatch")
    assert wrong.response_bytes == 0
    right = asyncio.run(probe("cc/wanted", 20.0, 4096, lambda: False))
    assert right.result is not None
    assert (right.result.healthy, right.result.category) == (False, "response_byte_limit")
    assert right.response_bytes == 4097  # over-report by 1 so batch records byte limit
    assert seen[0]["model"] == "cc/other" and seen[0]["max_tokens"] == 1


@pytest.mark.parametrize(
    ("status", "marker", "shape", "expected"),
    [
        (200, {"X-OmniRoute-Cache": "HIT"}, "answer", "omniroute_cache_hit"),
        (200, {"X-OmniRoute-Emergency-Fallback": "true"}, "answer", "omniroute_emergency_fallback"),
        (401, {}, "error", "authentication"),
        (402, {}, "error", "payment_required"),
        (403, {}, "error", "permission"),
        (429, {"Retry-After": "17"}, "error", "rate_limited"),
        (200, {}, "length", "healthy"),
        (200, {}, "refusal", "payment_required"),
    ],
)
async def test_transport_classifies_bounded_replies(
    status: int, marker: dict[str, str], shape: str, expected: str
) -> None:
    from tests.test_inband_credit_refusal import refusal_body

    headers = dict(marker)
    if status == 200:
        headers.update({"X-OmniRoute-Provider": "cc", "X-OmniRoute-Model": "wanted"})
    answer = {
        "model": "cc/wanted",
        "choices": [
            {
                "finish_reason": "length" if shape == "length" else "stop",
                "message": {"role": "assistant", "content": "" if shape == "length" else "OK"},
            }
        ],
    }
    body = (
        b"opaque upstream error"
        if shape == "error"
        else json.dumps(refusal_body() if shape == "refusal" else answer).encode()
    )

    async def handler(_: httpx.Request) -> httpx.Response:
        class Body(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield body

        return httpx.Response(status, headers=headers, stream=Body())

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler)
    )
    observation = await probe("cc/wanted", 2.0, 4096, lambda: False)
    assert observation.result is not None
    assert observation.result.healthy is (expected == "healthy")
    assert observation.result.category == expected
    if status != 200:
        assert observation.response_bytes == len(body)
        assert not observation.result.error_message
    if status == 429:
        assert observation.result.retry_after_seconds == 17


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd"])
async def test_transport_refuses_an_encoded_reply_without_recording_route_health(
    encoding: str,
) -> None:
    """The byte cap only bounds what is read if nothing inflates it; ask for identity."""
    import gzip

    seen: dict[str, str] = {}
    body = gzip.compress(b'{"choices": [{"message": {"content": "OK"}}]}' * 200)

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["accept-encoding"] = request.headers.get("accept-encoding", "")

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield body

        return httpx.Response(
            200,
            headers={
                "Content-Encoding": encoding,
                "X-OmniRoute-Provider": "cc",
                "X-OmniRoute-Model": "wanted",
            },
            stream=Body(),
        )

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler)
    )
    observation = await probe("cc/wanted", 2.0, 4096, lambda: False)
    assert seen["accept-encoding"] == "identity"
    assert observation.result is None, "an unreadable reply is not a verdict on the route"
    assert observation.stop_reason == "encoded_response"


def test_transport_stops_on_cancel_and_does_not_retry_or_redirect() -> None:
    calls = 0
    cancelled = False

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls, cancelled
        calls += 1
        cancelled = True
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:1/elsewhere"})

    probe = openai_reroute_probe(
        "http://127.0.0.1:20128/v1", transport=httpx.MockTransport(handler), clock=lambda: 0.0
    )
    out = asyncio.run(probe("cc/a", 20.0, 4096, lambda: cancelled))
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
    async def healthy(*_args: Any) -> ProbeObservation:
        return ProbeObservation(HealthResult(True, "healthy"), 32)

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


def _capped_ladder(tmp_path: Path, routes: list[str], probe: Any) -> Any:
    """A one-probe-per-select ladder over ``routes`` so the second route defers."""
    from tests.test_orch_eligibility import NOW, conn, row
    from verdict.admission import RuntimeEvidence, admit
    from verdict.orchestration.eligibility import EligibilityLadder

    rows = [row(route, owned_by="cc") for route in routes]
    connections = [conn("cc")]
    return EligibilityLadder(
        rows,
        connections,
        probe,
        tmp_path / "state.json",
        harness_visible=lambda _r: True,
        admitted=admit(rows, connections, RuntimeEvidence(), now=NOW),
        prefer_providers=("cc",),
        max_probes_per_select=1,
    )


def test_reroute_rechecks_cooldown_before_sending_a_deferred_route(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """A cooldown recorded after the first pass blocks the deferred send."""
    from tests.test_orch_eligibility import NOW, REQ
    from verdict.orchestration.credential_pools import pool_of

    billing_overlay_subscription([("cc", "oauth")])
    routes = [f"cc/r{i}" for i in range(2)]
    sent: list[str] = []

    async def healthy(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        return ProbeObservation(HealthResult(True, "healthy"), 32)

    ladder = _capped_ladder(tmp_path, routes, lambda _r: HealthResult(False, "rate_limited"))
    real_state = ladder._state
    batch = _batch(tmp_path, probe=healthy)
    original = ladder._continue_deferred_confirmation

    def cool_then_continue(*args: Any, **kwargs: Any) -> Any:
        with ladder._persist_lock:
            real_state["cooldowns"][f"pool:{pool_of(routes[1])}"] = {
                "until": "2999-01-01T00:00:00Z",
                "category": "rate_limited",
            }
            ladder._persist()
        return original(*args, **kwargs)

    ladder._continue_deferred_confirmation = cool_then_continue  # type: ignore[method-assign]
    chosen, verdicts = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0, "a cooled pool must not be sent to"
    assert all(v.reason != "selected" for v in verdicts)


def test_reroute_skips_a_deferred_route_that_became_metered(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """New billing evidence after the first pass keeps a now-metered route unsent."""
    from tests.test_orch_eligibility import NOW, REQ
    from verdict.orchestration.contracts import CapacityClass

    billing_overlay_subscription([("cc", "oauth")])
    routes = [f"cc/r{i}" for i in range(2)]
    sent: list[str] = []

    async def healthy(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        return ProbeObservation(HealthResult(True, "healthy"), 32)

    ladder = _capped_ladder(tmp_path, routes, lambda _r: HealthResult(False, "rate_limited"))
    batch = _batch(tmp_path, probe=healthy)
    original_capacity = ladder._capacity_class
    original_continue = ladder._continue_deferred_confirmation
    state = {"after_first_pass": False}

    def metered_once_deferred(*args: Any, **kwargs: Any) -> Any:
        capacity, label, evidence = original_capacity(*args, **kwargs)
        if (
            state["after_first_pass"]
            and kwargs.get("route_id", args[2] if len(args) > 2 else "") == routes[1]
        ):
            return CapacityClass.METERED, label, "billing_overlay_metered:new-evidence"
        return capacity, label, evidence

    def flip_then_continue(*args: Any, **kwargs: Any) -> Any:
        state["after_first_pass"] = True
        return original_continue(*args, **kwargs)

    ladder._capacity_class = metered_once_deferred  # type: ignore[method-assign]
    ladder._continue_deferred_confirmation = flip_then_continue  # type: ignore[method-assign]
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    assert sent == [] and batch.requests == 0, "a route that turned metered must not be probed"


def _ladder(
    tmp_path: Path,
    routes: list[str],
    *,
    owners: dict[str, str] | None = None,
    first_pass: Any = None,
    cache: Any = None,
    max_probes: int = 1,
) -> Any:
    from tests.test_orch_eligibility import NOW, conn, row
    from verdict.admission import RuntimeEvidence, admit
    from verdict.orchestration.eligibility import EligibilityLadder

    owners = owners or {}
    providers = sorted({owners.get(r, "cc") for r in routes})
    rows = [row(r, owned_by=owners.get(r, "cc")) for r in routes]
    connections = [conn(p) for p in providers]
    return EligibilityLadder(
        rows,
        connections,
        first_pass or (lambda _r: HealthResult(False, "rate_limited")),
        tmp_path / "state.json",
        harness_visible=lambda _r: True,
        admitted=admit(rows, connections, RuntimeEvidence(), now=NOW),
        prefer_providers=tuple(providers),
        max_probes_per_select=max_probes,
        health_cache=cache,
    )


def _recording_batch(tmp_path: Path, sent: list[str], *, healthy: bool = True) -> Any:
    async def probe(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        result = HealthResult(healthy, "healthy" if healthy else "server_error")
        return ProbeObservation(result, 32)

    return _batch(tmp_path, probe=probe)


def test_reroute_confirms_deferred_routes_in_ranked_order(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth")])
    routes = [f"cc/r{i}" for i in range(4)]
    sent: list[str] = []
    ladder = _ladder(tmp_path, routes)
    batch = _recording_batch(tmp_path, sent, healthy=False)
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is None
    # r0 took the first-pass probe; the rest were deferred in ranked (catalog) order.
    assert sent == ["cc/r1", "cc/r2", "cc/r3"]


def test_reroute_stops_sending_once_the_selection_is_cancelled(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth")])
    sent: list[str] = []
    batch_ref: dict[str, Any] = {}

    async def cancelling(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        batch_ref["b"].cancel()
        return ProbeObservation(HealthResult(False, "server_error"), 32)

    ladder = _ladder(tmp_path, [f"cc/r{i}" for i in range(5)])
    batch = _batch(tmp_path, probe=cancelling)
    batch_ref["b"] = batch
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert len(sent) == 1, "an inactive batch ends the loop before the next send"


def test_reroute_does_not_reserve_when_no_first_pass_probe_ran(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """With nothing deferred by a probe cap there is no reroute work and no reservation."""
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth")])
    sent: list[str] = []
    ladder = _ladder(tmp_path, ["cc/only"], max_probes=1)
    batch = _recording_batch(tmp_path, sent)
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert sent == [] and batch.requests == 0


def test_reroute_skips_providers_the_first_pass_blocked(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth"), ("gh", "oauth")])
    owners = {"cc/a": "cc", "cc/b": "cc", "gh/c": "gh"}
    sent: list[str] = []
    ladder = _ladder(
        tmp_path,
        list(owners),
        owners=owners,
        first_pass=lambda _r: HealthResult(False, "quota_exhausted"),
    )
    batch = _recording_batch(tmp_path, sent)
    ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    first = next(iter(sent), None)
    cc_sent = [r for r in sent if r.startswith("cc/")]
    assert cc_sent == [] or first is None or first.startswith("gh/"), (
        f"a provider whose quota the first pass exhausted is not probed again: {sent}"
    )


def test_reroute_finishes_the_batch_when_the_continuation_raises(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth")])
    ladder = _ladder(tmp_path, [f"cc/r{i}" for i in range(3)])
    batch = _recording_batch(tmp_path, [])

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("continuation failed")

    ladder._continue_deferred_confirmation = boom  # type: ignore[method-assign]
    assert batch.reserve(1, 2)  # a reserved batch must not be left claimed on a raise
    with pytest.raises(RuntimeError):
        ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert batch.stop_reason == "error", "the batch is finished, not left running"


def test_reroute_counts_every_extra_send_in_select_stats(
    tmp_path: Path, billing_overlay_subscription: Any
) -> None:
    """Failed extra sends count too, not just the one that finally succeeded."""
    from tests.test_orch_eligibility import NOW, REQ

    billing_overlay_subscription([("cc", "oauth")])
    routes = [f"cc/r{i}" for i in range(4)]
    sent: list[str] = []

    async def flaky(route: str, *_args: Any) -> ProbeObservation:
        sent.append(route)
        healthy = len(sent) == 3
        return ProbeObservation(HealthResult(healthy, "healthy" if healthy else "server_error"), 32)

    ladder = _capped_ladder(tmp_path, routes, lambda _r: HealthResult(False, "server_error"))
    batch = _batch(tmp_path, probe=flaky)
    chosen, _ = ladder.select_with_reroute(REQ, now=NOW, reroute=batch)
    assert chosen is not None
    assert batch.requests == 3, "two failures then a success are three sends"
    assert ladder.last_select_stats["probed"] == 1 + batch.requests


def test_fence_audit_does_not_wait_on_a_stalled_audit_writer(tmp_path: Path) -> None:
    import threading
    import time

    release = threading.Event()
    entered = threading.Event()

    def stalled_emit(*args: Any, **kwargs: Any) -> None:
        entered.set()
        release.wait(10)

    batch = _batch(tmp_path, emit=stalled_emit)
    writer = threading.Thread(target=lambda: batch.reserve(8, 11), daemon=True)
    writer.start()
    assert entered.wait(5), "the audit write must be in flight"
    started = time.monotonic()
    drained = batch.fence_audit()
    assert time.monotonic() - started < 2.0, "fencing must not hang behind the writer"
    assert drained is False, "an in-flight append is reported, not silently assumed drained"
    release.set()
    writer.join(5)
    assert batch.fence_audit() is True, "once the writer finishes the fence reports drained"


def test_exhausted_batch_records_the_real_reason_not_cancelled(tmp_path: Path) -> None:
    batch = _batch(tmp_path, probe=lambda *_: ProbeObservation(HealthResult(False, "x"), 1))
    assert batch.reserve(8, 1)
    batch.finish("exhausted", deferred_remaining=1)
    finished = EventLog(tmp_path / "events.jsonl").read()[-1].data
    assert finished["state"] == "FINISHED"
    assert finished["stop_reason"] == "exhausted"


def test_run_scoped_batch_refuses_a_second_node(tmp_path: Path) -> None:
    """One batch per run: a claim survives finish() and a fresh object."""

    async def probe(*_args: Any) -> ProbeObservation:
        return ProbeObservation(HealthResult(True, "healthy"), 1)

    first = _batch(tmp_path, probe=probe)
    assert first.reserve(8, 2)
    assert first.confirm("cc/a", "cc") is not None
    first.finish("selected")
    second = _batch(tmp_path, probe=probe)
    assert not second.reserve(8, 2)
    assert second.stop_reason == "reservation_spent"
