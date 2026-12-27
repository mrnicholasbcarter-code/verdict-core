"""Test-only helper for carrying a successful qualification into a direct send."""

from __future__ import annotations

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
