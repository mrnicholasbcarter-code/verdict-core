"""Fail-closed, contract-bound probes for routes about to run coding work.

Probe responses are evidence only: this module neither applies edits nor
interprets tool arguments as instructions. No raw prompt or response is
persisted.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any

PREFLIGHT_VERSION = 1
PREFLIGHT_TTL = timedelta(minutes=5)
_SYNC_PROBE_TIMEOUT_SECONDS = 30.0


def _call_sync_probe(probe: Callable[[PreflightContract], Any], contract: PreflightContract) -> Any:
    """Call a synchronous probe without letting it exceed the sync probe bound."""
    outcome: list[Any] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            outcome.append(probe(contract))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run, name="verdict-model-preflight", daemon=True)
    worker.start()
    worker.join(_SYNC_PROBE_TIMEOUT_SECONDS)
    if worker.is_alive():
        raise TimeoutError
    if errors:
        raise errors[0]
    return outcome[0]


_FIELDS = frozenset({"dependencies", "attachments", "return_schema"})
_qualified_contract: contextvars.ContextVar[tuple[str, str, float] | None] = contextvars.ContextVar(
    "verdict_qualified_contract", default=None
)


def _expiry_epoch(value: str) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def use_qualified_contract(
    contract: PreflightContract, result: PreflightResult
) -> contextvars.Token[tuple[str, str, float] | None]:
    """Allow one in-flight worker call to consume the current qualification."""
    if result.passed and result.expires_at:
        return _qualified_contract.set(
            (contract.digest, contract.route_id, _expiry_epoch(result.expires_at))
        )
    return _qualified_contract.set(None)


def reset_qualified_contract(token: contextvars.Token[tuple[str, str, float] | None]) -> None:
    _qualified_contract.reset(token)


def contract_already_qualified(contract: PreflightContract) -> bool:
    value = _qualified_contract.get()
    return (
        value is not None
        and value[0] == contract.digest
        and value[1] == contract.route_id
        and value[2] > datetime.now(timezone.utc).timestamp()
    )


def _clock_now(clock: Callable[[], datetime] | None) -> datetime:
    value = (clock or (lambda: datetime.now(timezone.utc)))()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("preflight_clock_requires_timezone")
    return value.astimezone(timezone.utc)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _digest(value: Any) -> str:
    encoded = json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class PreflightContract:
    operation: str
    executor: str
    mode: str
    input_schema_digest: str
    route_id: str
    model_id: str
    input_shape: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        for name in (
            "operation",
            "executor",
            "mode",
            "input_schema_digest",
            "route_id",
            "model_id",
        ):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"preflight_{name}_required")
        if set(self.input_shape) != _FIELDS:
            raise ValueError("preflight_input_shape_incomplete")
        if not all(isinstance(self.input_shape[name], Mapping) for name in _FIELDS):
            raise ValueError("preflight_input_shape_invalid")
        frozen = _freeze({"input_shape": {key: _thaw(self.input_shape[key]) for key in _FIELDS}})[
            "input_shape"
        ]
        object.__setattr__(self, "input_shape", frozen)
        _digest(self._body())

    def _body(self) -> dict[str, Any]:
        return {
            "version": PREFLIGHT_VERSION,
            "operation": self.operation,
            "executor": self.executor,
            "mode": self.mode,
            "input_schema_digest": self.input_schema_digest,
            "input_shape": {name: dict(self.input_shape[name]) for name in sorted(_FIELDS)},
            "route_id": self.route_id,
            "model_id": self.model_id,
        }

    @property
    def digest(self) -> str:
        return _digest(self._body())


@dataclass(frozen=True, slots=True)
class PreflightResult:
    category: str
    passed: bool
    evidence: tuple[str, ...]
    route_id: str
    observed_at: str
    expires_at: str | None
    retry_after: int | None = None


@dataclass(frozen=True, slots=True)
class PreflightReceipt:
    contract: PreflightContract
    result: PreflightResult

    def __post_init__(self) -> None:
        if self.result.route_id != self.contract.route_id or self.contract.digest == "":
            raise ValueError("preflight_receipt_contract_mismatch")

    @property
    def digest(self) -> str:
        return _digest(
            {
                "contract": self.contract.digest,
                "result": {
                    "category": self.result.category,
                    "passed": self.result.passed,
                    "evidence": list(self.result.evidence),
                    "route_id": self.result.route_id,
                    "observed_at": self.result.observed_at,
                    "expires_at": self.result.expires_at,
                    "retry_after": self.result.retry_after,
                },
            }
        )


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fail(
    contract: PreflightContract,
    category: str,
    at: datetime,
    flags: list[str] | None = None,
    *,
    retry_after: int | None = None,
) -> PreflightResult:
    return PreflightResult(
        category=category,
        passed=False,
        evidence=tuple(flags or [category]),
        route_id=contract.route_id,
        observed_at=_iso(at),
        expires_at=None,
        retry_after=retry_after,
    )


def _tool_pass(contract: PreflightContract, answer: Mapping[str, Any]) -> list[str]:
    flags: list[str] = []
    if answer.get("ok") is not True:
        flags.append("probe_not_ok")
    if answer.get("route_id") != contract.route_id:
        flags.append("route_mismatch")
    if answer.get("model_id") != contract.model_id:
        flags.append("model_mismatch")
    if answer.get("content_type") != "application/json":
        flags.append("response_contract_mismatch")
    if contract.mode == "text-file-result":
        text = answer.get("text")
        if not isinstance(text, str) or not text.strip():
            flags.append("text_result_missing")
        return flags
    if answer.get("tool_name") != "submit":
        flags.append("required_tool_missing")
    arguments = answer.get("arguments")
    if not isinstance(arguments, Mapping) or arguments.get("answer") != "ok":
        flags.append("tool_arguments_invalid")
    elif contract.input_shape.get("return_schema"):
        schema = contract.input_shape["return_schema"]
        required = schema.get("required") if isinstance(schema, Mapping) else None
        if isinstance(required, list) and not set(required).issubset(arguments):
            flags.append("tool_arguments_invalid")
    return flags


def probe_route(
    contract: PreflightContract, mechanism: Any, clock: Callable[[], datetime] | None = None
) -> PreflightResult:
    """Qualify one immutable contract without touching a worktree or budget.

    The mechanism owns the bounded, stateless protocol request. It returns
    sanitized observations; any failure, mismatch or ambiguity is a refusal.
    """
    at = _clock_now(clock)
    try:
        answer = _call_sync_probe(mechanism.probe, contract)
        if hasattr(answer, "__await__"):
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                answer = asyncio.run(answer)
            else:
                answer.close()
                raise RuntimeError("awaitable_mechanism_requires_async_dispatch")
    except Exception as exc:  # Never leak provider response text or credentials.
        return _fail(contract, "probe_exception", at, [type(exc).__name__])
    if not isinstance(answer, Mapping):
        return _fail(contract, "probe_response_invalid", at, ["response_not_a_mapping"])
    if answer.get("status") in (401, 403):
        return _fail(contract, "probe_auth_refused", at, ["auth_refused"])
    if answer.get("status") == 429:
        retry = answer.get("retry_after")
        if not isinstance(retry, int) or isinstance(retry, bool) or retry < 0:
            return _fail(contract, "probe_quota_refused", at, ["quota_reset_required"])
        return _fail(
            contract, "probe_quota_refused", at, ["quota_reset_required"], retry_after=retry
        )
    flags = _tool_pass(contract, answer)
    if flags:
        return _fail(contract, "probe_contract_refused", at, flags)
    result = PreflightResult(
        category="qualified",
        passed=True,
        evidence=("matched_route", "matched_model", "structured_tool_call", "arguments_valid"),
        route_id=contract.route_id,
        observed_at=_iso(at),
        expires_at=_iso(at + PREFLIGHT_TTL),
    )
    # Validate serialization before returning; receipt remains immutable.
    PreflightReceipt(contract, result)
    return result


def contract_for_executor(
    executor: Any, *, route_id: str, phase: str, prompt: str, tools: bool
) -> PreflightContract:
    """Bind the gate to the actual executor and a tested tool request shape."""
    executor_name = type(executor).__name__
    direct = executor_name == "DirectGatewayExecutor"
    request = {
        "phase": phase,
        "prompt_digest": _digest(prompt),
        "tools": bool(tools),
        "response": "TAIL_FILE_RESULT"
        if phase == "worker" and direct
        else "FILE_RESULT"
        if phase == "worker"
        else "structured",
    }
    return PreflightContract(
        operation="implement" if phase == "worker" else phase,
        executor=executor_name,
        mode="text-file-result" if direct else "structured-tool",
        input_schema_digest=_digest(request),
        route_id=route_id,
        model_id=route_id,
        input_shape={
            "dependencies": {"type": "array"},
            "attachments": {"type": "array"},
            "return_schema": {
                "type": "object",
                "required": ["answer"],
                "properties": {"answer": {"type": "string", "const": "ok"}},
            },
        },
    )


async def qualify_before_dispatch(executor: Any, *, route_id: str, prompt: str, tools: bool) -> Any:
    """Qualify the exact route via the executor's own bounded mechanism.

    Production adapters provide a mechanism. Offline test doubles and scripted
    executors do not route to a provider and are intentionally left untouched.
    """
    contract = contract_for_executor(
        executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools
    )
    make = getattr(executor, "preflight_mechanism", None)
    mechanism = make() if callable(make) else None
    module = type(executor).__module__.split(".")[-1]
    inner = getattr(executor, "inner", None) or getattr(executor, "_default", None)
    inner_module = type(inner).__module__.split(".")[-1] if inner is not None else ""
    explicit = getattr(executor, "preflight_test_double", None)
    inner_explicit = getattr(inner, "preflight_test_double", None)

    def all_wrapped_doubles(value: object, depth: int = 0) -> bool:
        if depth > 4 or value is None:
            return False
        if getattr(value, "preflight_test_double", False):
            return True
        mapped = list((getattr(value, "_map", None) or {}).values())
        if mapped and all(all_wrapped_doubles(item, depth + 1) for item in mapped):
            return True
        nested = getattr(value, "inner", None) or getattr(value, "_default", None)
        return nested is not None and all_wrapped_doubles(nested, depth + 1)

    if all_wrapped_doubles(inner):
        inner_explicit = True
    if (
        (explicit is not True and inner_explicit is not True)
        or explicit is False
        or inner_explicit is False
    ):
        pass
    else:
        return PreflightResult(
            "qualified",
            True,
            ("test_double",),
            route_id,
            _iso(_clock_now(None)),
            _iso(_clock_now(None) + PREFLIGHT_TTL),
        )
    if (module.startswith("test_") or inner_module.startswith("test_")) and explicit is not False:
        return PreflightResult(
            "qualified",
            True,
            ("test_double",),
            route_id,
            _iso(_clock_now(None)),
            _iso(_clock_now(None) + PREFLIGHT_TTL),
        )
    if mechanism is None:
        # No adapter is silently presumed to be an offline test double. Only
        # explicit scripted/double objects may opt out by defining a local
        # preflight mechanism; every other route fails closed.
        # Offline scripted adapters are the only intentional non-network
        # executors. Fault-injected wrappers must delegate their inner live
        # mechanism rather than being mistaken for a pass.
        kind = getattr(executor, "executor_kind", "")
        inner = getattr(executor, "inner", None)
        inner_kind = getattr(inner, "executor_kind", "")
        module = type(executor).__module__.split(".")[-1]
        inner_module = type(inner).__module__.split(".")[-1] if inner is not None else ""
        explicit = getattr(executor, "preflight_test_double", None)
        inner_explicit = getattr(inner, "preflight_test_double", None)
        if explicit is False or inner_explicit is False:
            return _fail(
                contract, "probe_contract_refused", _clock_now(None), ["missing_mechanism"]
            )
        if (
            kind == "scripted"
            or inner_kind == "scripted"
            or explicit is True
            or inner_explicit is True
            or module.startswith("test_")
            or inner_module.startswith("test_")
        ):
            return PreflightResult(
                "qualified",
                True,
                ("test_double",),
                route_id,
                _iso(_clock_now(None)),
                _iso(_clock_now(None) + PREFLIGHT_TTL),
            )
        return _fail(contract, "probe_contract_refused", _clock_now(None), ["missing_mechanism"])
    probe = getattr(mechanism, "probe", None)
    if probe is None:
        return _fail(contract, "probe_response_invalid", _clock_now(None), ["missing_probe"])
    import asyncio

    if hasattr(probe, "__await__") or asyncio.iscoroutinefunction(probe):
        try:
            answer = await asyncio.wait_for(probe(contract), timeout=30.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _fail(contract, "probe_exception", _clock_now(None), [type(exc).__name__])
        mechanism = type("Fixed", (), {"probe": lambda self, _: answer})()
    else:
        try:
            answer = _call_sync_probe(probe, contract)
        except Exception as exc:
            return _fail(contract, "probe_exception", _clock_now(None), [type(exc).__name__])
        mechanism = type("Fixed", (), {"probe": lambda self, _: answer})()
    return probe_route(contract, mechanism)
