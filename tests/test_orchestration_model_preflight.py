from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from verdict.orchestration import model_preflight
from verdict.orchestration.model_preflight import (
    PreflightContract,
    PreflightReceipt,
    PreflightResult,
    probe_route,
)


def contract() -> PreflightContract:
    return PreflightContract(
        operation="implement",
        executor="direct",
        mode="structured-tool",
        input_schema_digest="schema-v1",
        route_id="provider/route-a",
        model_id="model-a",
        input_shape={
            "dependencies": {"type": "array"},
            "attachments": {"type": "array"},
            "return_schema": {"type": "object"},
        },
    )


class Mechanism:
    def __init__(self, answer=None):
        self.answer = answer or {
            "ok": True,
            "route_id": "provider/route-a",
            "model_id": "model-a",
            "content_type": "application/json",
            "tool_name": "submit",
            "arguments": {"answer": "ok"},
        }
        self.calls = []

    def probe(self, value):
        self.calls.append(value)
        return self.answer


def clock():
    return datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)


def test_a_matching_tool_call_passes_and_records_only_safe_evidence():
    mech = Mechanism()
    result = probe_route(contract(), mech, clock)
    assert result.passed is True
    assert result.category == "qualified"
    assert result.route_id == "provider/route-a"
    assert result.observed_at == "2026-12-27T04:00:00Z"
    assert result.expires_at is not None
    assert mech.calls == [contract()]


def test_digest_binds_each_input_shape_field_executor_mode_and_route():
    value = contract()
    base = value.digest
    assert PreflightReceipt(contract=value, result=probe_route(value, Mechanism(), clock)).digest
    assert (
        replace(value, input_shape={**value.input_shape, "attachments": {"type": "null"}}).digest
        != base
    )
    assert replace(value, mode="different").digest != base
    assert replace(value, route_id="provider/route-b").digest != base
    with pytest.raises(AttributeError):
        result = probe_route(value, Mechanism(), clock)
        result.passed = False


@pytest.mark.parametrize(
    "override,category",
    [
        ({"ok": False}, "probe_contract_refused"),
        ({"status": 401}, "probe_auth_refused"),
        ({"status": 429, "retry_after": 37}, "probe_quota_refused"),
        ({"tool_name": None}, "probe_contract_refused"),
        ({"arguments": {"answer": "wrong"}}, "probe_contract_refused"),
        ({"content_type": "text/plain"}, "probe_contract_refused"),
        ({"model_id": "different"}, "probe_contract_refused"),
        ({"route_id": "other"}, "probe_contract_refused"),
    ],
)
def test_any_mismatch_or_known_auth_quota_refusal_is_never_a_pass(override, category):
    answer = {
        "ok": True,
        "route_id": "provider/route-a",
        "model_id": "model-a",
        "content_type": "application/json",
        "tool_name": "submit",
        "arguments": {"answer": "ok"},
        **override,
    }
    mech = type("M", (), {"probe": lambda self, contract: answer})()
    result = probe_route(contract(), mech, lambda: datetime(2026, 12, 27, 4, tzinfo=timezone.utc))
    assert result.passed is False
    assert result.category == category
    if category == "probe_quota_refused":
        assert result.retry_after == 37


def test_probe_exception_and_text_only_answer_fail_closed():
    class Boom:
        def probe(self, contract):
            raise RuntimeError("provider leaked secret-token")

    assert probe_route(contract(), Boom(), clock).category == "probe_exception"
    mech = Mechanism(
        {
            "ok": True,
            "route_id": "provider/route-a",
            "model_id": "model-a",
            "content_type": "application/json",
        }
    )
    result = probe_route(contract(), mech, clock)
    assert result.passed is False
    assert "required_tool_missing" in result.evidence
    assert "secret-token" not in repr(result)


def test_sync_probe_is_bounded_by_timeout(monkeypatch):
    release = threading.Event()

    class Slow:
        def probe(self, contract):
            release.wait(2.0)
            return {}

    monkeypatch.setattr(model_preflight, "_SYNC_PROBE_TIMEOUT_SECONDS", 0.01)
    started = time.monotonic()
    result = probe_route(contract(), Slow(), clock)
    elapsed = time.monotonic() - started
    release.set()
    assert result.category == "probe_exception"
    assert "TimeoutError" in result.evidence
    assert elapsed < 0.5


def test_receipt_is_bound_to_contract_route_and_time_window():
    c = contract()
    result = probe_route(c, Mechanism(), clock)
    receipt = PreflightReceipt(c, result)
    assert receipt.digest == PreflightReceipt(c, result).digest
    with pytest.raises(ValueError):
        PreflightReceipt(replace(c, route_id="other"), result)
    with pytest.raises(AttributeError):
        receipt.result = result
    assert result.expires_at is not None
    assert result.expires_at.endswith("Z")


def test_contract_freezes_caller_input_shape_mapping() -> None:
    nested = {"type": "object"}
    shape = {
        "dependencies": {"type": "array"},
        "attachments": {"type": "array"},
        "return_schema": nested,
    }
    value = PreflightContract(
        operation="implement",
        executor="direct",
        mode="structured-tool",
        input_schema_digest="schema-v1",
        route_id="provider/route-a",
        model_id="model-a",
        input_shape=shape,
    )
    digest = value.digest
    shape["attachments"]["type"] = "changed"
    nested["type"] = "changed"
    assert value.digest == digest
    with pytest.raises(TypeError):
        value.input_shape["attachments"]["type"] = "changed"


def test_contract_deep_freezes_nested_schema() -> None:
    nested = {"type": "object", "properties": {"answer": {"type": "string"}}}
    shape = {
        "dependencies": {"type": "array"},
        "attachments": {"type": "array"},
        "return_schema": nested,
    }
    value = PreflightContract(
        operation="implement",
        executor="direct",
        mode="structured-tool",
        input_schema_digest="schema-v1",
        route_id="provider/route-a",
        model_id="model-a",
        input_shape=shape,
    )
    digest = value.digest
    nested["properties"]["answer"]["type"] = "number"
    assert value.digest == digest
    with pytest.raises(TypeError):
        value.input_shape["return_schema"]["properties"]["answer"]["type"] = "number"


def test_qualified_contract_requires_matching_digest_and_fresh_expiry() -> None:
    from verdict.orchestration.model_preflight import (
        contract_already_qualified,
        reset_qualified_contract,
        use_qualified_contract,
    )

    one = contract()
    other = replace(one, route_id="provider/route-b")
    result = PreflightResult(
        "qualified",
        True,
        ("ok",),
        one.route_id,
        "2020-01-01T00:00:00Z",
        "2020-01-01T00:05:00Z",
        contract_digest=one.digest,
    )
    token = use_qualified_contract(one, result)
    try:
        assert contract_already_qualified(one) is False
        assert contract_already_qualified(other) is False
    finally:
        reset_qualified_contract(token)
    fresh = replace(
        result,
        observed_at="2099-01-01T00:00:00Z",
        expires_at="2099-01-01T00:05:00Z",
        contract_digest=one.digest,
    )
    token = use_qualified_contract(one, fresh)
    try:
        assert contract_already_qualified(one) is True
        assert contract_already_qualified(other) is False
    finally:
        reset_qualified_contract(token)


def test_probe_route_async_mechanism_is_bounded(monkeypatch) -> None:
    import asyncio

    from verdict.orchestration import model_preflight

    class Slow:
        async def probe(self, _contract):
            await asyncio.sleep(10)

    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, *, timeout):
        if timeout == 30.0:
            awaitable.close()
            raise asyncio.TimeoutError
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)
    result = model_preflight.probe_route(contract(), Slow())
    assert result.passed is False
    assert result.category == "probe_exception"
