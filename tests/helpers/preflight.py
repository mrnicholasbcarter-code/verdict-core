"""Test-only helper for carrying a successful qualification into a direct send."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any


async def qualify_and_allow(
    executor: Any, *, route_id: str, prompt: str = ""
) -> tuple[Any, Any, Any]:
    from verdict.orchestration.model_preflight import (
        contract_for_executor,
        qualify_before_dispatch,
        reset_qualified_contract,
        use_qualified_contract,
    )

    contract = contract_for_executor(
        executor, route_id=route_id, phase="worker", prompt=prompt, tools=True
    )
    result = await qualify_before_dispatch(executor, route_id=route_id, prompt=prompt, tools=True)
    token = use_qualified_contract(contract, result)
    return result, token, reset_qualified_contract


@contextmanager
def qualified_context(
    executor: Any, *, route_id: str, prompt: str = "", node_id: str | None = None
):
    """Inject a fresh qualification for tests calling runtime internals directly."""
    from verdict.orchestration.model_preflight import (
        PreflightResult,
        contract_for_executor,
        reset_qualified_contract,
        use_qualified_contract,
    )

    contract = contract_for_executor(
        executor, route_id=route_id, phase="worker", prompt=prompt, tools=True, node_id=node_id
    )
    result = PreflightResult(
        "qualified",
        True,
        ("test_fixture",),
        route_id,
        "2099-01-01T00:00:00Z",
        "2099-01-05T00:00:00Z",
        contract_digest=contract.digest,
    )
    token = use_qualified_contract(contract, result)
    try:
        yield
    finally:
        reset_qualified_contract(token)
