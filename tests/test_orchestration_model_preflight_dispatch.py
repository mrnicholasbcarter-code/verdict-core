"""A worker is not called until its actual route and tool contract qualify."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import pytest

from verdict.orchestration import controller_operations as operations
from verdict.orchestration.contracts import WorkerTerminal
from verdict.orchestration.model_preflight import PreflightResult
from verdict.worker_assignment import verify_assignment

_ASSIGNMENT_KEY = b"k" * 32


def _allow_qualified(monkeypatch, route_id="provider/route-a"):
    monkeypatch.setattr(
        "verdict.orchestration.model_preflight.contract_already_qualified",
        lambda contract: contract.route_id == route_id,
    )


def _terminal(route: str) -> WorkerTerminal:
    return WorkerTerminal(ok=True, output="work", model=route, executor_kind="live")


class SpyExecutor:
    preflight_test_double = False

    def __init__(self):
        self.calls: list[tuple[str, str, bool]] = []
        self.run = AsyncMock(side_effect=self._run)

    async def _run(self, prompt: str, **kwargs: Any) -> WorkerTerminal:
        self.calls.append((prompt, kwargs["route_id"], kwargs.get("tools", True)))
        return _terminal(kwargs["route_id"])


def _qualifies(contract, mechanism=None, clock=None):
    return PreflightResult(
        "qualified",
        True,
        ("structured_tool_call", "arguments_valid"),
        contract.route_id,
        "2099-12-27T04:02:00Z",
        "2099-12-27T04:07:00Z",
        contract_digest=contract.digest,
    )


def test_no_worker_dispatch_without_a_matching_pass(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()
    calls = []

    def fake_probe(contract, mechanism, clock):
        calls.append(contract)
        return _qualifies(contract)

    async def fake_qualify(executor, *, route_id, prompt, tools, node_id=None):
        from verdict.orchestration.model_preflight import contract_for_executor

        contract = contract_for_executor(
            executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools, node_id=node_id
        )
        return fake_probe(contract, None, None)

    monkeypatch.setattr(
        "verdict.orchestration.model_preflight.qualify_before_dispatch", fake_qualify
    )

    async def run():
        from verdict.orchestration.model_preflight import (
            contract_for_executor,
            qualify_before_dispatch,
            reset_qualified_contract,
            use_qualified_contract,
        )

        prompt = "implement only my owned file with structured tool output"
        contract = contract_for_executor(
            spy, route_id="provider/route-a", phase="worker", prompt="", tools=True
        )
        qualified = await qualify_before_dispatch(
            spy, route_id="provider/route-a", prompt="", tools=True
        )
        token = use_qualified_contract(contract, qualified)
        try:
            return await operations.bounded_executor_call(
                spy,
                prompt,
                route_id="provider/route-a",
                cwd=tmp_path,
                timeout_seconds=2.0,
                run_dir=None,
                phase="worker",
                attempt_id="node-1",
            )
        finally:
            reset_qualified_contract(token)

    terminal = asyncio.run(run())
    assert len(calls) == 1
    assert calls[0].route_id == "provider/route-a"
    assert calls[0].mode == "structured-tool"
    assert len(spy.calls) == 1
    assert terminal.ok is True


def test_route_contract_refusal_never_dispatches_to_the_worker(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()
    seen = []

    def refuse(contract, mechanism, clock):
        seen.append(contract)
        from datetime import datetime, timezone

        from verdict.orchestration.model_preflight import _fail

        return _fail(
            contract,
            "probe_contract_refused",
            datetime.now(timezone.utc),
            ["required_tool_missing"],
        )

    async def async_refuse(executor, *, route_id, prompt, tools):
        from verdict.orchestration.model_preflight import contract_for_executor

        contract = contract_for_executor(
            executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools
        )
        return refuse(contract, None, None)

    monkeypatch.setattr(
        "verdict.orchestration.model_preflight.qualify_before_dispatch", async_refuse
    )

    async def run():
        from verdict.orchestration.model_preflight import qualify_before_dispatch

        refused = await qualify_before_dispatch(
            spy, route_id="provider/route-a", prompt="implement only my owned file", tools=True
        )
        assert refused.passed is False
        return await operations.bounded_executor_call(
            spy,
            "implement only my owned file",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="worker",
            attempt_id="node-1",
        )

    terminal = asyncio.run(run())
    assert spy.run.await_count == 0
    assert terminal.ok is False
    assert terminal.error == "preflight_refused"
    assert len(seen) == 1


def test_non_worker_call_cannot_be_dispatched_with_the_worker_contract(monkeypatch, tmp_path: Path):
    spy = SpyExecutor()

    async def async_qualify(executor, *, route_id, prompt, tools):
        from verdict.orchestration.model_preflight import contract_for_executor

        contract = contract_for_executor(
            executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools
        )
        return _qualifies(contract)

    monkeypatch.setattr(
        "verdict.orchestration.model_preflight.qualify_before_dispatch", async_qualify
    )
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "plain structured answer",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="planner",
            attempt_id="plan-1",
        )
    )
    assert spy.run.await_count == 1
    assert terminal.ok is True


def test_default_live_route_without_proof_is_never_dispatched(tmp_path: Path):
    spy = SpyExecutor()
    terminal = asyncio.run(
        operations.bounded_executor_call(
            spy,
            "implement owned file",
            route_id="provider/route-a",
            cwd=tmp_path,
            timeout_seconds=2.0,
            run_dir=None,
            phase="worker",
            attempt_id="node-1",
        )
    )
    assert terminal.ok is False
    assert terminal.error == "preflight_refused"
    assert spy.run.await_count == 0


def test_preflight_refusal_is_route_failure_and_verification_failure_is_preserved():
    from datetime import datetime, timezone

    from verdict.orchestration.recovery import FailureIntelligence

    classifier = FailureIntelligence()
    now = datetime.now(timezone.utc)
    refused = classifier.classify(
        WorkerTerminal(ok=False, error="preflight_refused", model="provider/route-a"), now=now
    )
    verification = classifier.classify(
        WorkerTerminal(
            ok=False, error="verification_failed: test assertion", model="provider/route-a"
        ),
        now=now,
    )
    assert refused.action == "REROUTE"
    assert verification.action == "CORRECT_IMPLEMENTATION"


def test_same_executor_and_prompt_changes_obtain_distinct_contracts():
    from verdict.orchestration.model_preflight import contract_for_executor

    exe = type("E", (), {"__str__": lambda self: "fake"})()
    one = contract_for_executor(
        exe, route_id="p/model", phase="worker", prompt="OWNED_FILES: a.py", tools=True
    )
    two = contract_for_executor(
        exe, route_id="p/model", phase="worker", prompt="OWNED_FILES: b.py", tools=True
    )
    assert one.digest != two.digest
    assert (
        one.digest
        == contract_for_executor(
            exe, route_id="p/model", phase="worker", prompt="OWNED_FILES: a.py", tools=True
        ).digest
    )


@pytest.mark.parametrize("phase", ["worker", "planner"])
def test_contract_digest_tracks_worker_route_and_phase(monkeypatch, tmp_path: Path, phase: str):
    spy = SpyExecutor()
    got = []

    def save(contract, mechanism=None, clock=None):
        got.append(contract)
        return _qualifies(contract)

    async def async_save(executor, *, route_id, prompt, tools):
        from verdict.orchestration.model_preflight import contract_for_executor

        return save(
            contract_for_executor(
                executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools
            )
        )

    monkeypatch.setattr("verdict.orchestration.model_preflight.qualify_before_dispatch", async_save)

    async def run():
        from verdict.orchestration.model_preflight import (
            contract_for_executor,
            reset_qualified_contract,
            use_qualified_contract,
        )

        token = None
        if phase == "worker":
            result = await async_save(
                spy, route_id="provider/route-b", prompt="some prompt", tools=True
            )
            contract = contract_for_executor(
                spy, route_id="provider/route-b", phase="worker", prompt="some prompt", tools=True
            )
            token = use_qualified_contract(contract, result)
        try:
            await operations.bounded_executor_call(
                spy,
                "some prompt",
                route_id="provider/route-b",
                cwd=tmp_path,
                timeout_seconds=2.0,
                run_dir=None,
                phase=phase,
                attempt_id="x1",
            )
        finally:
            if token is not None:
                reset_qualified_contract(token)

    asyncio.run(run())
    assert got == [] if phase != "worker" else len(got) == 1
    if got:
        assert got[0].route_id == "provider/route-b"
        assert got[0].operation == "implement"


def test_live_direct_mechanism_uses_the_executor_transport_and_a_nonwriting_probe(
    monkeypatch, tmp_path: Path
):
    """A probe is a real route-bound model request, not a static 'healthy' flag."""
    from verdict.orchestration.executors import DirectGatewayExecutor
    from verdict.orchestration.model_preflight import contract_for_executor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    calls = []

    class Response:
        status_code = 200
        headers: ClassVar[dict] = {
            "content-type": "application/json",
            "x-omniroute-provider": "cc",
            "x-omniroute-model": "test",
        }

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "model": "cc/test",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "FILE: probe.txt\n```text\nRESULT: DONE\n```"},
                    }
                ],
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, *, json, headers):
            calls.append((url, json, headers))
            return Response()

    monkeypatch.setattr("httpx.AsyncClient", lambda **kw: Client())
    mech = exe.preflight_mechanism()
    contract = contract_for_executor(
        exe,
        route_id="cc/test",
        phase="worker",
        prompt="OWNED_FILES: a.py\nmake the change",
        tools=True,
    )
    result = asyncio.run(mech.probe(contract))
    assert calls
    assert calls[0][0].endswith("/v1/chat/completions")
    assert calls[0][1]["model"] == "cc/test"
    assert "tools" not in calls[0][1]
    assert "FILE: probe.txt" in result.get("text", "")


@pytest.mark.asyncio
async def test_direct_executor_does_not_send_worker_when_route_probe_lacks_tool(tmp_path: Path):
    from verdict.orchestration.executors import DirectGatewayExecutor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    calls = []

    class Response:
        status_code = 200
        headers: ClassVar[dict] = {}
        text = '{"model":"cc/test","choices":[{"message":{"content":"OK"},"finish_reason":"stop"}]}'

        def json(self):
            return {
                "model": "cc/test",
                "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, *, json, headers):
            calls.append(json)
            return Response()

    exe.preflight_mechanism = lambda: type(
        "M", (), {"probe": lambda self, contract: Response().json()}
    )()
    import httpx

    old = httpx.AsyncClient
    httpx.AsyncClient = lambda **kw: Client()
    try:
        terminal = await operations.bounded_executor_call(
            exe,
            "implement\nOWNED_FILES: a.py",
            route_id="cc/test",
            cwd=tmp_path,
            timeout_seconds=5,
            run_dir=None,
            phase="worker",
            attempt_id="attempt-1",
        )
    finally:
        httpx.AsyncClient = old
    assert terminal.ok is False and terminal.error == "preflight_refused"
    assert calls == []


@pytest.mark.asyncio
async def test_real_executor_tool_less_probe_never_reaches_work(monkeypatch, tmp_path: Path):
    import httpx

    from verdict.orchestration.executors import DirectGatewayExecutor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    requests = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            requests.append(kwargs["json"])
            return httpx.Response(
                200,
                json={
                    "model": "cc/test",
                    "choices": [{"finish_reason": "stop", "message": {"content": ""}}],
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    from verdict.orchestration.model_preflight import qualify_before_dispatch

    result = await qualify_before_dispatch(
        exe, route_id="cc/test", prompt="implement\nOWNED_FILES: a.py", tools=True
    )
    assert result.passed is False
    assert len(requests) == 1
    assert "tools" not in requests[0]
    assert not (tmp_path / "a.py").exists()


@pytest.mark.asyncio
async def test_real_executor_passes_dispatch_only_after_matching_tool_probe(
    monkeypatch, tmp_path: Path
):
    import httpx

    from verdict.orchestration.executors import DirectGatewayExecutor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    requests = []

    class Response:
        headers: ClassVar[dict] = {
            "content-type": "application/json",
            "x-omniroute-provider": "cc",
            "x-omniroute-model": "test",
        }
        status_code = 200
        text = ""

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, json, headers):
            requests.append(json)
            return Response(
                {
                    "model": "cc/test",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "FILE: probe.txt\n```text\nRESULT: DONE\n```"},
                        }
                    ],
                }
            )

        def stream(self, *args, **kwargs):
            requests.append({"stream": kwargs.get("json", {})})

            class Stream(Response):
                def __init__(self):
                    super().__init__({})
                    self.headers = httpx.Headers(
                        {
                            "content-type": "application/json",
                            "x-omniroute-provider": "cc",
                            "x-omniroute-model": "test",
                        }
                    )
                    self.status_code = 200
                    self.request = httpx.Request("POST", "http://fake:20128/v1/chat/completions")

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def aiter_lines(self):
                    event = {
                        "model": "cc/test",
                        "choices": [
                            {"delta": {"content": "RESULT: DONE"}, "finish_reason": "stop"}
                        ],
                    }
                    yield "data: " + __import__("json").dumps(event)
                    yield "data: [DONE]"

            return Stream()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    from verdict.orchestration.model_preflight import (
        contract_for_executor,
        qualify_before_dispatch,
        reset_qualified_contract,
        use_qualified_contract,
    )

    contract = contract_for_executor(exe, route_id="cc/test", phase="worker", prompt="", tools=True)
    qualified = await qualify_before_dispatch(exe, route_id="cc/test", prompt="", tools=True)
    assert qualified.passed, qualified
    token = use_qualified_contract(contract, qualified)
    try:
        terminal = await operations.bounded_executor_call(
            exe,
            "implement\nOWNED_FILES: a.py",
            route_id="cc/test",
            cwd=tmp_path,
            timeout_seconds=5,
            run_dir=None,
            phase="worker",
            attempt_id="attempt-1",
        )
    finally:
        reset_qualified_contract(token)
    assert terminal.output == "RESULT: DONE"
    assert len(requests) == 2
    assert "tools" not in requests[0]
    assert not (tmp_path / "a.py").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served_headers", "expected_ok"),
    [
        ({"x-omniroute-provider": "cc", "x-omniroute-model": "test"}, True),
        ({"x-omniroute-provider": "other", "x-omniroute-model": "test"}, False),
        ({}, False),
    ],
)
async def test_opencode_probe_accepts_only_matching_served_identity(
    monkeypatch, served_headers, expected_ok
):
    import httpx

    from verdict.orchestration.executor_opencode import OpenCodeExecutor
    from verdict.orchestration.model_preflight import contract_for_executor

    exe = OpenCodeExecutor(
        serve_base_url="http://serve.local",
        serve_token_provider=lambda: "test-serve-token",
        key_provider=lambda: _ASSIGNMENT_KEY,
    )

    class Response:
        status_code = 200
        headers: ClassVar[dict] = {**served_headers, "content-type": "application/json"}

        def json(self):
            return {
                "model": "cc/test",
                "choices": [
                    {"message": {"tool_calls": [{"function": {"name": "edit", "arguments": "{}"}}]}}
                ],
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    contract = contract_for_executor(
        exe, route_id="cc/test", phase="worker", prompt="implement", tools=True
    )
    result = await exe.preflight_mechanism().probe(contract)
    assert result["ok"] is expected_ok


@pytest.mark.asyncio
async def test_default_opencode_executor_has_a_real_bounded_probe(monkeypatch):
    import httpx

    from verdict.orchestration.executor_opencode import OpenCodeExecutor

    exe = OpenCodeExecutor(
        serve_base_url="http://serve.local",
        serve_token_provider=lambda: "test-serve-token",
        key_provider=lambda: _ASSIGNMENT_KEY,
    )
    calls = []

    class Response:
        status_code = 200
        headers: ClassVar[dict] = {
            "content-type": "application/json",
            "x-omniroute-provider": "cc",
            "x-omniroute-model": "test",
        }

        def json(self):
            return {
                "model": "cc/test",
                "choices": [
                    {"message": {"tool_calls": [{"function": {"name": "edit", "arguments": "{}"}}]}}
                ],
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    mechanism = exe.preflight_mechanism()
    from verdict.orchestration.model_preflight import contract_for_executor

    contract = contract_for_executor(
        exe, route_id="cc/test", phase="worker", prompt="implement", tools=True
    )
    result = await mechanism.probe(contract)
    assert calls[0][0] == "http://serve.local:80/v1/chat/completions"
    bearer = calls[0][1]["headers"]["Authorization"].removeprefix("Bearer ")
    assigned = verify_assignment(bearer, _ASSIGNMENT_KEY, now=datetime.now(timezone.utc))
    assert assigned.route_id == "cc/test"
    assert assigned.run_id == "verdict-preflight"  # never counted as a worker's request
    assert calls[0][1]["json"]["tool_choice"] == "auto"
    assert calls[0][1]["json"]["max_tokens"] == 512
    assert result["tool_name"] == "edit"


@pytest.mark.asyncio
async def test_runtime_qualifies_once_and_reuses_for_bounded_dispatch(monkeypatch, tmp_path: Path):
    """A selected route gets one qualification, not a second paid probe per attempt."""
    from verdict.orchestration import model_preflight
    from verdict.orchestration.executors import DirectGatewayExecutor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    calls = []

    class Mech:
        async def probe(self, contract):
            calls.append(contract.route_id)
            return {
                "ok": True,
                "route_id": contract.route_id,
                "model_id": contract.model_id,
                "content_type": "application/json",
                "text": "FILE: probe.txt\n```text\nok\n```",
            }

    exe.preflight_mechanism = lambda: Mech()
    contract = model_preflight.contract_for_executor(
        exe, route_id="cc/test", phase="worker", prompt="same", tools=True
    )
    result = await model_preflight.qualify_before_dispatch(
        exe, route_id="cc/test", prompt="same", tools=True
    )
    token = model_preflight.use_qualified_contract(contract, result)
    try:
        assert model_preflight.contract_already_qualified(contract) is True
    finally:
        model_preflight.reset_qualified_contract(token)
    assert calls == ["cc/test"]


@pytest.mark.asyncio
async def test_direct_probe_rejects_mismatched_served_identity(monkeypatch):
    import httpx

    from verdict.orchestration.executors import DirectGatewayExecutor
    from verdict.orchestration.model_preflight import contract_for_executor

    exe = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "x-omniroute-provider": "other",
                    "x-omniroute-model": "test",
                },
                json={
                    "model": "cc/test",
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "type": "function",
                                        "function": {
                                            "name": "submit",
                                            "arguments": '{"answer":"ok"}',
                                        },
                                    }
                                ]
                            }
                        }
                    ],
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    contract = contract_for_executor(exe, route_id="cc/test", phase="worker", prompt="", tools=True)
    result = await exe.preflight_mechanism().probe(contract)
    assert result.get("ok") is not True


@pytest.mark.asyncio
async def test_async_probe_timeout_is_a_refusal(monkeypatch):
    from verdict.orchestration import model_preflight

    class SlowMechanism:
        async def probe(self, contract):
            import asyncio

            await asyncio.sleep(10)

    class Live:
        preflight_test_double = False

        def preflight_mechanism(self):
            return SlowMechanism()

    import asyncio

    real_wait_for = asyncio.wait_for

    async def immediate_timeout(awaitable, timeout):
        if timeout == 30.0:
            awaitable.close()
            raise asyncio.TimeoutError
        return await real_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", immediate_timeout)
    result = await model_preflight.qualify_before_dispatch(
        Live(), route_id="cc/test", prompt="", tools=True
    )
    assert result.passed is False
    assert result.category == "probe_exception"


@pytest.mark.asyncio
async def test_concurrent_qualification_of_same_contract_runs_one_probe() -> None:
    import asyncio

    from verdict.orchestration.model_preflight import qualify_before_dispatch

    calls = 0

    class Mechanism:
        async def probe(self, contract):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            if contract.mode == "text-file-result":
                return {
                    "ok": True,
                    "route_id": contract.route_id,
                    "model_id": contract.model_id,
                    "content_type": "application/json",
                    "text": "RESULT: DONE",
                }
            return {
                "ok": True,
                "route_id": contract.route_id,
                "model_id": contract.model_id,
                "content_type": "application/json",
                "tool_name": "submit",
                "arguments": {"answer": "ok"},
            }

    class Live:
        preflight_test_double = False

        def preflight_mechanism(self):
            return Mechanism()

    executor = Live()
    one, two = await asyncio.gather(
        qualify_before_dispatch(executor, route_id="cc/test", prompt="", tools=True),
        qualify_before_dispatch(executor, route_id="cc/test", prompt="", tools=True),
    )
    assert calls == 1
    assert one.passed and two.passed


def test_mixed_executor_contract_uses_mapped_node_executor() -> None:
    from verdict.orchestration.executor_opencode import OpenCodeExecutor
    from verdict.orchestration.executors import DirectGatewayExecutor, MixedExecutor
    from verdict.orchestration.model_preflight import contract_for_executor

    direct = DirectGatewayExecutor(base_url="http://fake:20128", api_key="k")
    opencode = OpenCodeExecutor(
        serve_base_url="http://serve.local", serve_token_provider=lambda: "token"
    )
    mixed = MixedExecutor({"node-1": direct}, default=opencode)
    c1 = contract_for_executor(
        mixed, route_id="cc/test", phase="worker", prompt="", tools=True, node_id="node-1"
    )
    c2 = contract_for_executor(
        mixed, route_id="cc/test", phase="worker", prompt="", tools=True, node_id="node-2"
    )
    assert c1.executor == "DirectGatewayExecutor"
    assert c1.mode == "text-file-result"
    assert c2.executor == "OpenCodeExecutor"
    assert c2.mode == "edit-tool"


def test_prime_and_acp_executors_expose_preflight_mechanisms() -> None:
    from verdict.orchestration.acp_executor import ACPExecutor
    from verdict.orchestration.executors import PrimeHeadlessExecutor

    assert PrimeHeadlessExecutor().preflight_mechanism() is not None
    assert ACPExecutor(serve_base_url="http://serve.local").preflight_mechanism() is not None


@pytest.mark.asyncio
async def test_prime_preflight_joins_canonical_v1_base_without_duplication(monkeypatch):
    import httpx

    from verdict.orchestration.executors import PrimeHeadlessExecutor
    from verdict.orchestration.model_preflight import contract_for_executor

    exe = PrimeHeadlessExecutor()
    seen = []

    class Launch:
        name = "/tmp/fake-launch"

        def cleanup(self):
            return None

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            seen.append(url)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "x-omniroute-provider": "cc",
                    "x-omniroute-model": "test",
                },
                json={
                    "model": "cc/test",
                    "choices": [
                        {
                            "message": {
                                "tool_calls": [
                                    {
                                        "function": {
                                            "name": "edit",
                                            "arguments": '{"path":"probe.txt","content":"ok"}',
                                        }
                                    }
                                ]
                            }
                        }
                    ],
                },
            )

    exe._prepare_launch = lambda: Launch()
    exe._launch_origin = lambda _path: "http://gateway.local:20128/v1"
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: Client())
    contract = contract_for_executor(exe, route_id="cc/test", phase="worker", prompt="", tools=True)
    result = await exe.preflight_mechanism().probe(contract)
    assert seen == ["http://gateway.local:20128/v1/chat/completions"]
    assert result["ok"] is True


@pytest.mark.asyncio
async def test_a_cancelled_probe_owner_does_not_refuse_the_waiting_node():
    from verdict.orchestration.model_preflight import qualify_before_dispatch

    started = 0

    class Mechanism:
        async def probe(self, contract):
            nonlocal started
            started += 1
            # Every real probe waits on the network, so the second waiter can join the takeover.
            await asyncio.sleep(10 if started == 1 else 0.05)
            return {"status": 429, "retry_after": 7}

    class Live:
        preflight_test_double = False

        def preflight_mechanism(self):
            return Mechanism()

    ex = Live()

    def ask():
        return asyncio.create_task(
            qualify_before_dispatch(ex, route_id="cc/x", prompt="", tools=True)
        )

    first = ask()
    await asyncio.sleep(0)
    waiters = [ask(), ask()]
    await asyncio.sleep(0.01)
    first.cancel()
    results = await asyncio.gather(first, *waiters, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert [r.category for r in results[1:]] == ["probe_quota_refused"] * 2
    assert started == 2  # one waiter took the probe over and the other shared it


@pytest.mark.asyncio
async def test_concurrent_qualification_never_shares_proof_between_executors() -> None:
    import asyncio

    from verdict.orchestration.model_preflight import qualify_before_dispatch

    class Live:
        preflight_test_double = False

        def __init__(self, *, ok: bool) -> None:
            self.ok = ok

        def preflight_mechanism(self) -> Any:
            return self

        async def probe(self, contract: Any) -> dict[str, Any]:
            await asyncio.sleep(0.02)
            if not self.ok:
                return {"status": 401}
            return {
                "ok": True,
                "route_id": contract.route_id,
                "model_id": contract.model_id,
                "content_type": "application/json",
                "tool_name": "submit",
                "arguments": {"answer": "ok"},
            }

    good, bad = await asyncio.gather(
        qualify_before_dispatch(Live(ok=True), route_id="cc/test", prompt="", tools=True),
        qualify_before_dispatch(Live(ok=False), route_id="cc/test", prompt="", tools=True),
    )
    assert good.passed
    assert not bad.passed and bad.category == "probe_auth_refused"


@pytest.mark.parametrize("executor_name", ["opencode", "acp"])
def test_the_probe_reaches_the_selected_route_through_the_real_serve_app(
    monkeypatch, tmp_path: Path, executor_name: str
) -> None:
    """Serve ignores ``model`` without an assignment, so an unsigned probe tests another route."""
    import json

    import httpx
    from fastapi.testclient import TestClient

    import verdict.api as api
    from tests.test_serve_route_pinning import _configure, _WorkerPinningIntelligence
    from verdict.models import CONTEXT_WORKER_ASSIGNMENT
    from verdict.orchestration import model_preflight
    from verdict.orchestration.acp_executor import ACPExecutor
    from verdict.orchestration.executor_opencode import OpenCodeExecutor
    from verdict.proxy import UpstreamProxy

    class Intelligence(_WorkerPinningIntelligence):
        picked = "cc/own-pick"

        async def route(self, task, criticality="medium", context=None, *, request_id=None):
            assigned = (context or {}).get(CONTEXT_WORKER_ASSIGNMENT)
            self.picked = assigned.route_id if assigned else "cc/own-pick"
            return await super().route(task, criticality, context, request_id=request_id)

        def _selected(self):
            return self.picked

        def _alternatives(self):
            return []

    sent: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        sent.append(model)
        provider, local = model.split("/", 1)
        call = {"name": "edit", "arguments": '{"path":"probe.txt","content":"ok"}'}
        return httpx.Response(
            200,
            headers={"x-omniroute-provider": provider, "x-omniroute-model": local},
            json={
                "id": "1",
                "model": model,
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "c", "type": "function", "function": call}],
                        },
                    }
                ],
            },
        )

    _configure(monkeypatch, tmp_path, Intelligence())
    transport = httpx.MockTransport(upstream)
    monkeypatch.setattr(
        api,
        "_build_proxy",
        lambda: UpstreamProxy("http://upstream.test/v1", api_key="k", transport=transport),
    )
    executor = (
        OpenCodeExecutor(serve_base_url="http://serve.local")
        if executor_name == "opencode"
        else ACPExecutor(serve_base_url="http://serve.local")
    )
    with TestClient(api.app) as serve:

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, *, headers, json):
                return await asyncio.to_thread(
                    serve.post, "/v1/chat/completions", headers=headers, json=json
                )

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",  # the relay's own client is the one built with a transport
            lambda **kwargs: real_client(**kwargs) if "transport" in kwargs else Client(),
        )
        result = asyncio.run(
            model_preflight.qualify_before_dispatch(
                executor, route_id="cx/wanted", prompt="", tools=True
            )
        )
    assert sent == ["cx/wanted"]
    assert result.passed, result


@pytest.mark.asyncio
async def test_a_missing_signing_key_is_a_setup_fault_not_a_route_failure() -> None:
    from verdict.orchestration.executor_opencode import OpenCodeExecutor
    from verdict.orchestration.model_preflight import SETUP_FAULT, qualify_before_dispatch

    def no_key() -> bytes:
        raise RuntimeError("secret-looking detail")

    result = await qualify_before_dispatch(
        OpenCodeExecutor(serve_base_url="http://serve.local", key_provider=no_key),
        route_id="cc/x",
        prompt="",
        tools=True,
    )
    assert result.category == SETUP_FAULT
    assert result.evidence[0].startswith("harness_configuration: ")
    assert "secret-looking" not in result.evidence[0]


@pytest.mark.asyncio
async def test_a_real_mapped_executor_is_probed_when_the_default_is_a_double() -> None:
    from verdict.orchestration.executors import (
        DirectGatewayExecutor,
        MixedExecutor,
        ScriptedExecutor,
    )
    from verdict.orchestration.model_preflight import qualify_before_dispatch

    async def script(prompt, route, cwd):
        return _terminal(route)

    mixed = MixedExecutor(
        node_map={"n": DirectGatewayExecutor("http://127.0.0.1:1", api_key="k")},
        default=ScriptedExecutor(script),
    )
    real = await qualify_before_dispatch(mixed, route_id="cc/x", prompt="", tools=True, node_id="n")
    double = await qualify_before_dispatch(
        mixed, route_id="cc/x", prompt="", tools=True, node_id="other"
    )
    assert real.passed is False
    assert double.evidence == ("test_double",)


@pytest.mark.asyncio
async def test_a_dated_model_name_passes_when_the_gateway_names_the_route(monkeypatch) -> None:
    """The worker accepts this reply, so refusing it in the probe would lose a usable route."""
    import httpx

    from verdict.orchestration.executors import DirectGatewayExecutor
    from verdict.orchestration.model_preflight import qualify_before_dispatch

    def reply(request: httpx.Request) -> httpx.Response:
        text = "FILE: probe.txt\n```\nok\n```"
        return httpx.Response(
            200,
            headers={"x-omniroute-provider": "cc", "x-omniroute-model": "sonnet"},
            json={
                "model": "sonnet-20260101",
                "choices": [{"finish_reason": "stop", "message": {"content": text}}],
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(reply))
    )
    result = await qualify_before_dispatch(
        DirectGatewayExecutor("http://gateway.test", api_key="k"),
        route_id="cc/sonnet",
        prompt="",
        tools=True,
    )
    assert result.passed, result


def test_proof_about_to_expire_is_renewed_before_the_worktree_work() -> None:
    import time

    from verdict.orchestration import model_preflight as preflight

    contract = preflight.contract_for_executor(
        object(), route_id="cc/s0", phase="worker", prompt="", tools=True
    )
    token = preflight._qualified_contract.set((contract.digest, "cc/s0", time.time() + 30))
    try:
        assert preflight.contract_already_qualified(contract)
        assert not preflight.contract_already_qualified(contract, preflight.DISPATCH_MARGIN_SECONDS)
    finally:
        preflight.reset_qualified_contract(token)


def test_a_refused_http_status_is_recorded() -> None:
    from types import SimpleNamespace

    from verdict.orchestration import model_preflight as preflight

    contract = preflight.contract_for_executor(
        object(), route_id="cc/s0", phase="worker", prompt="", tools=True
    )
    answer = preflight.read_tool_reply(
        contract, SimpleNamespace(status_code=502, headers={}, text="bad gateway")
    )
    result = preflight.probe_route(contract, SimpleNamespace(probe=lambda _: answer))
    assert (result.category, result.evidence) == ("probe_contract_refused", ("http_502",))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [503, 429])
@pytest.mark.parametrize("kind", ["direct", "prime"])
async def test_a_probe_shed_by_the_gateway_is_reported_as_busy(
    monkeypatch, tmp_path, kind, status
) -> None:
    from types import SimpleNamespace

    import httpx

    from verdict.orchestration import model_preflight as preflight
    from verdict.orchestration.executors import DirectGatewayExecutor, _PrimePreflight

    body = {"error": {"code": "chat_admission_busy", "message": "busy"}}
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status, json=body, headers={"retry-after": "4"})
    )
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    executor = DirectGatewayExecutor("http://gateway.invalid", "test-key")
    prime = _prime(tmp_path, "http://gateway.invalid/v1")
    mechanism = executor.preflight_mechanism() if kind == "direct" else _PrimePreflight(prime)
    contract = preflight.contract_for_executor(
        executor, route_id="cc/s0", phase="worker", prompt="", tools=True
    )
    answer = await mechanism.probe(contract)
    result = preflight.probe_route(contract, SimpleNamespace(probe=lambda _: answer))
    assert (result.category, result.retry_after) == ("probe_gateway_busy", 4)


def _prime(tmp_path: Path, base_url: str) -> Any:
    """A real Prime executor over a private agent directory that names ``base_url``."""
    import json

    from verdict.orchestration.executors import PRIME_AGENT_DIR_ENV, PrimeHeadlessExecutor

    agent_dir = tmp_path / "prime-agent"
    agent_dir.mkdir(exist_ok=True)
    models = {"providers": {"omniroute": {"baseUrl": base_url, "api": "openai"}}}
    (agent_dir / "models.json").write_text(json.dumps(models))
    return PrimeHeadlessExecutor(env={PRIME_AGENT_DIR_ENV: str(agent_dir)})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["other", "gone"])
async def test_prime_never_probes_an_address_the_dispatch_check_did_not_approve(
    monkeypatch: Any, tmp_path: Path, change: str
) -> None:
    import httpx

    from verdict.orchestration import model_preflight as preflight

    sent: list[str] = []
    transport = httpx.MockTransport(lambda r: sent.append(str(r.url)) or httpx.Response(500))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    executor = _prime(tmp_path, "http://bound.test/v1")
    where = {"route_id": "cc/s0", "cwd": tmp_path}
    assert executor.gateway_origin_for("a", **where) == "http://bound.test/v1"
    executor.release_origin_pin("a", **where)
    if change == "other":
        _prime(tmp_path, "http://other.test/v1")
    else:
        (tmp_path / "prime-agent" / "models.json").unlink()
    result = await preflight.qualify_before_dispatch(
        executor, route_id="cc/s0", prompt="", tools=True
    )
    assert (result.category, sent) == (preflight.SETUP_FAULT, [])


@pytest.mark.asyncio
async def test_a_refused_address_is_not_approved_for_a_siblings_probe(
    monkeypatch: Any, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    import httpx

    from verdict.orchestration import model_preflight as preflight
    from verdict.orchestration.runtime import DagRuntime

    sent: list[str] = []
    transport = httpx.MockTransport(lambda r: sent.append(str(r.url)) or httpx.Response(500))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    runtime = object.__new__(DagRuntime)
    runtime.executor = _prime(tmp_path, "http://bound.test/v1")
    runtime.dispatch_authority = SimpleNamespace(
        gateway_origin="http://bound.test", worker_serve_origin=None
    )
    assert runtime._origin_problem("a", "cc/s0", tmp_path, release=True) is None
    _prime(tmp_path, "http://other.test/v1")
    assert runtime._origin_problem("b", "cc/s0", tmp_path, release=True) is not None
    result = await preflight.qualify_before_dispatch(
        runtime.executor, route_id="cc/s0", prompt="", tools=True
    )
    assert (result.category, sent) == (preflight.SETUP_FAULT, [])


@pytest.mark.parametrize("value", ["9" * 400, "²", "-1", "soon"])
def test_an_unusable_retry_after_never_breaks_the_wait(value: str) -> None:
    from types import SimpleNamespace

    from verdict.orchestration import model_preflight as preflight

    reply = SimpleNamespace(
        status_code=503, headers={"retry-after": value}, text="chat_admission_busy"
    )
    contract = preflight.contract_for_executor(
        object(), route_id="cc/s0", phase="worker", prompt="", tools=True
    )
    answer = preflight.read_error_reply(reply)
    result = preflight.probe_route(contract, SimpleNamespace(probe=lambda _: answer))
    assert result.category == preflight.GATEWAY_BUSY
    assert preflight.busy_wait_seconds(result) in (15.0, 60.0)
