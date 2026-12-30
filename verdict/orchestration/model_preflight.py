"""Fail-closed, contract-bound probes for routes about to run coding work.

Probe responses are evidence only: this module neither applies edits nor
interprets tool arguments as instructions. No raw prompt or response is
persisted.
"""

from __future__ import annotations

import asyncio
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
#: Proof must outlive the worktree and permit work between the last check and the send.
DISPATCH_MARGIN_SECONDS = 60.0
#: The gateway shed the probe before it reached a provider. No route is at fault.
GATEWAY_BUSY = "probe_gateway_busy"
_SYNC_PROBE_TIMEOUT_SECONDS = 30.0
#: Same ceiling as ``discovery.toolprobe``: room for a reasoning model to answer, bounded spend.
PROBE_MAX_TOKENS = 512
#: This machine is not set up to run the executor. No route is at fault.
SETUP_FAULT = "harness_configuration"


def tool_probe_body(route_id: str) -> dict[str, Any]:
    """The request the serve and Prime probes send: one declared tool, chosen by the model.

    ``tool_choice`` is ``auto`` because workers never force a tool and some providers refuse it.
    """
    return {
        "model": route_id,
        "messages": [
            {
                "role": "user",
                "content": "Call the edit tool once with path 'probe.txt' and content 'ok'.",
            }
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "edit",
                    "description": "Write content to a file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                        "required": ["path", "content"],
                    },
                },
            }
        ],
        "tool_choice": "auto",
        "max_tokens": PROBE_MAX_TOKENS,
        "stream": False,
    }


def read_error_reply(response: Any) -> dict[str, Any]:
    """Reduce a non-200 reply to what the gate acts on: status, busy gateway and retry time."""
    from verdict.orchestration.recovery import is_gateway_busy

    retry = getattr(response, "headers", {}).get("retry-after")
    return {
        "status": getattr(response, "status_code", 0),
        "gateway_busy": is_gateway_busy(str(getattr(response, "text", ""))),
        "retry_after": min(int(retry[:9]), 86400)
        if isinstance(retry, str) and retry.isascii() and retry.isdigit()
        else None,
    }


def busy_wait_seconds(result: PreflightResult) -> float:
    """How long to leave a busy gateway alone, as a shed worker call would."""
    return min(float(result.retry_after or 15), 60.0)


def read_tool_reply(contract: PreflightContract, response: Any) -> dict[str, Any]:
    """Reduce an HTTP reply to the fields the gate checks.

    The gateway's served-identity headers name the model that ran, as they do for a worker's
    reply. The body's ``model`` is a provider's display name and is not compared.
    """
    from verdict.served_identity import check_served, served_identity_from_headers

    status = getattr(response, "status_code", 0)
    headers = getattr(response, "headers", {})
    if status != 200:
        return read_error_reply(response)
    refused = {"ok": False, "route_id": contract.route_id, "model_id": "", "status": status}
    if check_served(contract.route_id, served_identity_from_headers(headers)).status != "verified":
        return refused
    if not str(headers.get("content-type", "")).startswith("application/json"):
        return refused
    try:
        message = response.json()["choices"][0]["message"]
        call = message["tool_calls"][0]["function"]
        arguments = json.loads(call["arguments"])
    except (ValueError, TypeError, KeyError, IndexError):
        return refused
    if call.get("name") != "edit" or not isinstance(arguments, dict):
        return refused
    return {
        "ok": True,
        "route_id": contract.route_id,
        "model_id": contract.model_id,
        "content_type": "application/json",
        "tool_name": "edit",
        "arguments": arguments,
    }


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
# Keyed by contract and executor instance: two executors of one type may use
# different gateways or credentials, so one's proof says nothing about the other.
_preflight_inflight: dict[tuple[str, int], asyncio.Future[PreflightResult]] = {}
_ABANDONED = ("cancelled",)


def _expiry_epoch(value: str) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def use_qualified_contract(
    contract: PreflightContract, result: PreflightResult
) -> contextvars.Token[tuple[str, str, float] | None]:
    """Allow one in-flight worker call to consume its verified qualification."""
    if not result.passed or not result.expires_at or result.contract_digest != contract.digest:
        return _qualified_contract.set(None)
    if result.route_id != contract.route_id:
        return _qualified_contract.set(None)
    try:
        PreflightReceipt(contract, result)
    except ValueError:
        return _qualified_contract.set(None)
    expires = _expiry_epoch(result.expires_at)
    if expires <= _clock_now(None).timestamp():
        return _qualified_contract.set(None)
    return _qualified_contract.set((contract.digest, contract.route_id, expires))


def reset_qualified_contract(token: contextvars.Token[tuple[str, str, float] | None]) -> None:
    _qualified_contract.reset(token)


def contract_already_qualified(contract: PreflightContract, margin_seconds: float = 0.0) -> bool:
    value = _qualified_contract.get()
    return (
        value is not None
        and value[0] == contract.digest
        and value[1] == contract.route_id
        and value[2] - margin_seconds > datetime.now(timezone.utc).timestamp()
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
    contract_digest: str = ""


@dataclass(frozen=True, slots=True)
class PreflightReceipt:
    contract: PreflightContract
    result: PreflightResult

    def __post_init__(self) -> None:
        if (
            self.result.route_id != self.contract.route_id
            or self.contract.digest == ""
            or self.result.contract_digest != self.contract.digest
        ):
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
        contract_digest=contract.digest,
    )


def _tool_pass(contract: PreflightContract, answer: Mapping[str, Any]) -> list[str]:
    flags: list[str] = []
    if answer.get("ok") is not True:
        flags.append("probe_not_ok")
    if answer.get("route_id") != contract.route_id:
        flags.append("route_mismatch")
    model_id = answer.get("model_id")
    provider_local = contract.model_id.split("/", 1)[-1]
    if model_id not in {contract.model_id, provider_local}:
        flags.append("model_mismatch")
    if answer.get("content_type") != "application/json":
        flags.append("response_contract_mismatch")
    if contract.mode == "text-file-result":
        text = answer.get("text")
        if not isinstance(text, str) or not text.strip():
            flags.append("text_result_missing")
            return flags
        from verdict.orchestration.executors import DirectGatewayExecutor

        try:
            files = DirectGatewayExecutor._extract_files(text)
        except ValueError:
            files = None
        if not files or "probe.txt" not in files:
            flags.append("file_block_contract_mismatch")
        return flags
    if contract.mode == "edit-tool":
        if answer.get("tool_name") != "edit":
            flags.append("required_tool_missing")
        arguments = answer.get("arguments")
        if (
            not isinstance(arguments, Mapping)
            or not isinstance(arguments.get("path"), str)
            or not arguments["path"].strip()
            or not isinstance(arguments.get("content"), str)
        ):
            flags.append("tool_arguments_invalid")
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
                answer = asyncio.run(asyncio.wait_for(answer, timeout=30.0))
            else:
                answer.close()
                raise RuntimeError("awaitable_mechanism_requires_async_dispatch")
    except Exception as exc:  # Never leak provider response text or credentials.
        return _fail(contract, "probe_exception", at, [type(exc).__name__])
    if not isinstance(answer, Mapping):
        return _fail(contract, "probe_response_invalid", at, ["response_not_a_mapping"])
    fault = answer.get("setup_fault")
    if isinstance(fault, str) and fault:
        return _fail(contract, SETUP_FAULT, at, [fault])
    if answer.get("gateway_busy") is True:
        retry = answer.get("retry_after")
        return _fail(contract, GATEWAY_BUSY, at, retry_after=retry if type(retry) is int else None)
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
    status = answer.get("status")
    if flags and type(status) is int and status not in (0, 200):
        flags = [f"http_{status}"]
    if flags:
        return _fail(contract, "probe_contract_refused", at, flags)
    result = PreflightResult(
        category="qualified",
        passed=True,
        evidence=("matched_route", "matched_model", "structured_tool_call", "arguments_valid"),
        route_id=contract.route_id,
        observed_at=_iso(at),
        expires_at=_iso(at + PREFLIGHT_TTL),
        contract_digest=contract.digest,
    )
    # Validate serialization before returning; receipt remains immutable.
    PreflightReceipt(contract, result)
    return result


def _effective_executor(executor: Any, node_id: str | None = None) -> Any:
    """Follow transparent wrappers to the executor that actually sends."""
    seen: set[int] = set()
    current = executor
    while id(current) not in seen:
        seen.add(id(current))
        nested = getattr(current, "inner", None)
        if nested is not None:
            current = nested
            continue
        mapping = getattr(current, "_map", None)
        if isinstance(mapping, Mapping) and node_id is not None and node_id in mapping:
            current = mapping[node_id]
            continue
        default = getattr(current, "_default", None)
        if default is not None:
            current = default
            continue
        break
    return current


def _effective_mode(executor: Any, phase: str, node_id: str | None = None) -> str:
    effective = _effective_executor(executor, node_id)
    if phase != "worker":
        return "structured-tool"
    if hasattr(effective, "_serve_base_url") or type(effective).__name__ == "PrimeHeadlessExecutor":
        return "edit-tool"
    if type(effective).__name__ == "DirectGatewayExecutor":
        return "text-file-result"
    return "structured-tool"


def contract_for_executor(
    executor: Any,
    *,
    route_id: str,
    phase: str,
    prompt: str,
    tools: bool,
    node_id: str | None = None,
) -> PreflightContract:
    """Bind the gate to the executor that actually performs the worker send."""
    effective = _effective_executor(executor, node_id)
    mode = _effective_mode(effective, phase, node_id)
    request = {
        "phase": phase,
        "prompt_digest": _digest(prompt),
        "tools": bool(tools),
        "mode": mode,
        "response": "FILE_RESULT" if phase == "worker" else "structured",
    }
    return PreflightContract(
        operation="implement" if phase == "worker" else phase,
        executor=type(effective).__name__,
        mode=mode,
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
                **({"expected_file": "FILE: probe.txt"} if mode == "text-file-result" else {}),
            },
        },
    )


def _is_test_double(executor: Any, depth: int = 0) -> bool:
    if depth > 4 or executor is None:
        return False
    if getattr(executor, "preflight_test_double", None) is False:
        return False
    if getattr(executor, "preflight_test_double", False):
        return True
    if getattr(executor, "executor_kind", "") == "scripted":
        return True
    module = type(executor).__module__.split(".")[-1]
    if module.startswith("test_"):
        return True
    mapped = list((getattr(executor, "_map", None) or {}).values())
    if mapped and all(_is_test_double(item, depth + 1) for item in mapped):
        default = getattr(executor, "_default", None)
        return default is None or _is_test_double(default, depth + 1)
    nested = getattr(executor, "inner", None) or getattr(executor, "_default", None)
    return nested is not None and _is_test_double(nested, depth + 1)


async def qualify_before_dispatch(
    executor: Any, *, route_id: str, prompt: str, tools: bool, node_id: str | None = None
) -> Any:
    """Qualify one actual executor route without dispatching or writing files."""
    contract = contract_for_executor(
        executor, route_id=route_id, phase="worker", prompt=prompt, tools=tools, node_id=node_id
    )
    effective = _effective_executor(executor, node_id)
    # A stand-in elsewhere in a map must not exempt the real executor this node uses.
    if getattr(executor, "preflight_test_double", None) is True or _is_test_double(effective):
        return PreflightResult(
            "qualified",
            True,
            ("test_double",),
            route_id,
            _iso(_clock_now(None)),
            _iso(_clock_now(None) + PREFLIGHT_TTL),
            contract_digest=contract.digest,
        )
    flight = (contract.digest, id(effective))
    while (existing := _preflight_inflight.get(flight)) is not None:
        shared = await asyncio.shield(existing)
        if shared.evidence != _ABANDONED:
            return shared
        # The node that owned the probe was cancelled. That says nothing about the route.
    loop = asyncio.get_running_loop()
    pending: asyncio.Future[PreflightResult] = loop.create_future()
    _preflight_inflight[flight] = pending
    try:
        make = getattr(effective, "preflight_mechanism", None)
        mechanism = make() if callable(make) else None
        if mechanism is None:
            result = _fail(
                contract, "probe_contract_refused", _clock_now(None), ["missing_mechanism"]
            )
        else:
            probe = getattr(mechanism, "probe", None)
            if probe is None:
                result = _fail(
                    contract, "probe_response_invalid", _clock_now(None), ["missing_probe"]
                )
            else:
                try:
                    if hasattr(probe, "__await__") or asyncio.iscoroutinefunction(probe):
                        answer = await asyncio.wait_for(probe(contract), timeout=30.0)
                    else:
                        answer = await asyncio.to_thread(_call_sync_probe, probe, contract)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    result = _fail(
                        contract, "probe_exception", _clock_now(None), [type(exc).__name__]
                    )
                else:
                    fixed = type("Fixed", (), {"probe": lambda self, _: answer})()
                    result = probe_route(contract, fixed)
        if not pending.done():
            pending.set_result(result)
        return result
    except BaseException:
        if not pending.done():
            pending.set_result(
                _fail(contract, "probe_exception", _clock_now(None), list(_ABANDONED))
            )
        raise
    finally:
        _preflight_inflight.pop(flight, None)
