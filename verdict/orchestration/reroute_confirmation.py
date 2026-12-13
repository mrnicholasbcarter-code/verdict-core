"""Authority and accounting for one opt-in confirmation batch per run."""

import asyncio
import contextlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Coroutine, Generator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from verdict.http_safety import (
    omniroute_evidence_headers,
    omniroute_response_anomalies,
    untrusted_response_reason,
)
from verdict.orchestration.contracts import OrchestrationError, RunEvent
from verdict.orchestration.provider_catalog import is_catalog_stale_error, is_inband_billing_refusal
from verdict.orchestration.receipt import EventLog
from verdict.served_identity import check_served, served_identity_from_headers
from verdict.subagent_selection import (
    HealthResult,
    _empty_but_alive_flags,
    _has_inference_output,
    _retry_after_headers,
    classify_probe_status,
)

_MAX_REQUESTS = 8
_MAX_BYTES = 1_048_576
_MAX_SECONDS = 120.0
_PHASE = "reroute_confirmations"
_FENCE_WAIT_SECONDS = 0.05
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProbeObservation:
    result: HealthResult | None
    response_bytes: int
    stop_reason: str = ""


BoundedProbe = Callable[
    [str, float, int, Callable[[], bool]], Coroutine[Any, Any, ProbeObservation]
]


# Canonical phrases the ladder's classifiers already match. A probe emits one of
# these, never the upstream wording, so nothing from a provider payload persists.
_CATALOG_STALE_FLAG = "not available in the active live catalog"
_KEY_LIMIT_FLAG = "key limit exceeded"


def _sanitized_flag(body: str) -> str:
    """Reduce an upstream error body to a fixed flag, or ``""`` when it has none."""
    if is_catalog_stale_error(body):
        return _CATALOG_STALE_FLAG
    lowered = body.lower()
    if "key limit" in lowered or "total limit" in lowered:
        return _KEY_LIMIT_FLAG
    return ""


def _reroute_audit(events: list[RunEvent]) -> list[RunEvent]:
    return [e for e in events if e.type == "controller" and e.data.get("phase") == _PHASE]


class _ReservationSpentError(Exception):
    pass


class RerouteConfirmations:
    """An exclusive, non-refundable run claim and a bounded sequence of sends.

    The selector calls this synchronously in its worker thread. The runtime may
    signal cancellation from the event-loop thread without discarding accounting.
    """

    def __init__(
        self,
        run_dir: Path,
        node_id: str,
        emit: Callable[..., Any],
        *,
        remaining_seconds: Callable[[], float],
        cancelled: Callable[[], bool],
        probe: BoundedProbe | None = None,
    ) -> None:
        self._probe = probe
        self._run_dir = run_dir
        self._node_id = node_id
        self._emit = emit
        self._run_remaining = remaining_seconds
        self._cancelled = cancelled
        self._closed = threading.Event()
        self._cancel_signal = threading.Event()
        self._lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._audit_fenced = threading.Event()
        self._reserved = False
        self._deadline = 0.0
        self._first_pass = 0
        self._deferred = 0
        self._attempted: set[str] = set()
        self._providers: dict[str, int] = {}
        self.requests = 0
        self.response_bytes = 0
        self.stop_reason = ""

    def _remaining(self) -> float:
        run_remaining = self._run_remaining()
        return (
            min(run_remaining, self._deadline - time.monotonic())
            if math.isfinite(run_remaining)
            else 0.0
        )

    def cancel(self) -> None:
        self._cancel_signal.set()

    def fence_audit(self) -> bool:
        """Stop further audit appends without waiting on a stalled writer.

        ``_audit`` holds ``_audit_lock`` for the whole event write, so an
        unbounded acquire here would hang the cancelling event loop behind a
        stalled writer. The fence flag is set first and unconditionally, so no
        new audit can start. A bounded acquire then tells the caller whether an
        in-flight append was also drained: ``True`` means none can follow the
        terminal event; ``False`` means one is still stalled and the caller must
        record the cleanup as unknown.
        """
        self._audit_fenced.set()
        if not self._audit_lock.acquire(timeout=_FENCE_WAIT_SECONDS):
            return False
        self._audit_lock.release()
        return True

    def selection_active(self) -> bool:
        return not (self._cancel_signal.is_set() or self._cancelled()) and self._run_remaining() > 0

    def _is_cancelled(self) -> bool:
        return self._closed.is_set() or self._cancel_signal.is_set() or self._cancelled()

    def _stop_for_authority(self) -> str:
        if self._is_cancelled():
            return "cancelled"
        if self._remaining() <= 0:
            return "deadline"
        return ""

    @property
    def reserved(self) -> bool:
        """True once this batch took the run's single non-renewable reservation."""
        return self._reserved

    def inactive_reason(self) -> str:
        """Why selection is inactive: ``cancelled``, ``deadline``, or ``""`` if it is live.

        Unlike ``stop_reason`` this reads the live run signals, so it is correct for
        a batch that never reserved. The batch's own confirmation window is left
        out on purpose: it starts at ``reserve`` and a node's later rounds outlive
        it, so a spent window says nothing about why this round found no route.
        """
        if self._cancel_signal.is_set() or self._cancelled():
            return "cancelled"
        if self._run_remaining() <= 0:
            return "deadline"
        return ""

    def _audit(self, state: str, **fields: Any) -> None:
        with self._audit_lock:
            if self._audit_fenced.is_set():
                raise OrchestrationError("reroute audit closed")
            self._emit("controller", self._node_id, phase=_PHASE, state=state, **fields)

    @contextlib.contextmanager
    def _claim(self, expected: dict[str, Any]) -> Generator[None, None, None]:
        # Only the O_EXCL winner can clean up, and only before a durable
        # reservation. Keep its fd open so its inode cannot be reused.
        path = self._run_dir / "reroute-confirmations.claim"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise _ReservationSpentError from exc
        try:
            os.fsync(fd)
            directory = os.open(self._run_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            # Another thread may be appending: ignore only its unfinished last line.
            # A corrupt complete record still raises and blocks the reservation.
            reader = EventLog(self._run_dir / "events.jsonl", repair=False)
            before = reader.read_complete()
            if _reroute_audit(before):
                raise _ReservationSpentError
            yield
            audits = _reroute_audit(reader.read_complete())
            if len(audits) != 1:
                raise OrchestrationError("expected exactly one reroute reservation")
            event = audits[0]
            if (
                event.node_id != self._node_id
                or event.seq <= (before[-1].seq if before else 0)
                or event.data != expected
                or any(type(event.data[key]) is not type(value) for key, value in expected.items())
            ):
                raise OrchestrationError("reroute reservation does not match request")
        except BaseException:
            with contextlib.suppress(OSError):
                if os.path.samestat(os.fstat(fd), path.lstat()):
                    path.unlink()
            raise
        finally:
            os.close(fd)

    def reserve(self, first_pass_probes: int, deferred_count: int) -> bool:
        with self._lock:
            if self._reserved or self.stop_reason:
                return False
            if first_pass_probes <= 0 or deferred_count <= 0:
                return False
            self._deadline = time.monotonic() + _MAX_SECONDS
            self.stop_reason = self._stop_for_authority()
            if self.stop_reason:
                return False
            try:
                fields = {
                    "first_pass_probes": first_pass_probes,
                    "deferred_count": deferred_count,
                    "max_requests": _MAX_REQUESTS,
                    "max_output_tokens": 1,
                    "max_response_bytes": _MAX_BYTES,
                    "max_duration_seconds": max(0.0, self._remaining()),
                }
                with self._claim({"phase": _PHASE, "state": "RESERVED", **fields}):
                    self._audit("RESERVED", **fields)
            except _ReservationSpentError:
                self.stop_reason = "reservation_spent"
                return False
            except (OSError, OrchestrationError, ValueError):
                self.stop_reason = "reservation_unavailable"
                return False
            self._first_pass = first_pass_probes
            self._deferred = deferred_count
            self._reserved = True
            return True

    def confirm(self, route_id: str, provider: str) -> HealthResult | None:
        probe = self._probe
        if probe is None:
            return None
        with self._lock:
            if not self._reserved or self.stop_reason or route_id in self._attempted:
                return None
            self.stop_reason = self._stop_for_authority()
            if not self.stop_reason and self.requests >= _MAX_REQUESTS:
                self.stop_reason = "request_limit"
            if not self.stop_reason and self.response_bytes >= _MAX_BYTES:
                self.stop_reason = "response_byte_limit"
            if self.stop_reason:
                return None
            max_bytes = _MAX_BYTES - self.response_bytes
            try:
                self._audit(
                    "SEND_RESERVED", provider=provider, route_id=route_id, index=self.requests + 1
                )
            except (OSError, OrchestrationError, ValueError):
                self.stop_reason = "audit_unavailable"
                return None
            self.stop_reason = self._stop_for_authority()
            if self.stop_reason:
                return None
            timeout = self._remaining()
            self._attempted.add(route_id)
            self.requests += 1
            self._providers[provider] = self._providers.get(provider, 0) + 1
        try:
            # Selection owns a worker thread; the probe owns its wall-clock
            # timeout so it can return the bytes read before cancellation.
            observation = asyncio.run(probe(route_id, timeout, max_bytes, self._is_cancelled))
        except asyncio.TimeoutError:
            observation = ProbeObservation(None, 0, "deadline")
        except asyncio.CancelledError:
            observation = ProbeObservation(None, 0, "cancelled")
        except Exception:
            observation = ProbeObservation(None, 0, "transport_exception")
        with self._lock:
            # Charge what was read, even on a failed probe: a trickling body
            # must not get free bytes. Clamp to the batch allowance.
            self.response_bytes += min(max(0, observation.response_bytes), max_bytes)
            if observation.response_bytes > max_bytes:
                self.stop_reason = "response_byte_limit"
            self.stop_reason = self.stop_reason or observation.stop_reason
            if self.stop_reason or self._closed.is_set():
                return None
            return observation.result

    def finish(self, reason: str, *, deferred_remaining: int | None = None) -> None:
        with self._lock:
            # A batch that never reserved anything has spent nothing and must
            # stay usable: closing it here would burn the run's unused batch.
            if not self._reserved or self._closed.is_set():
                return
            # Capture the real authority limit *before* closing: a closed batch
            # also reports "cancelled", which is not why an exhausted one ended.
            authority = self._stop_for_authority()
            self._closed.set()
            self.stop_reason = (
                self.stop_reason or (authority if reason == "exhausted" else "") or reason
            )
            # Accounting must never break the run; the claim already holds,
            # so a lost FINISHED event cannot re-authorize a send.
            try:
                self._audit(
                    "FINISHED",
                    first_pass_probes=self._first_pass,
                    deferred_count=self._deferred,
                    deferred_remaining=deferred_remaining,
                    extra_probes=self.requests,
                    response_bytes=self.response_bytes,
                    providers=dict(self._providers),
                    stop_reason=self.stop_reason,
                )
            except (OSError, OrchestrationError, ValueError) as exc:
                _LOG.warning("Reroute audit finalization failed: %s", type(exc).__name__)


def openai_reroute_probe(
    base_url: str,
    *,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> BoundedProbe:
    """One exact-route confirmation over a bounded, non-redirecting stream.

    The whole call shares the batch's remaining wall clock. Bytes are counted as
    they arrive so a body that overruns is never fully read. Redirects are never
    followed; a wrong served identity or an empty reply is not proof.
    """
    endpoint = base_url.rstrip("/") + "/chat/completions"

    async def probe(
        route_id: str, timeout: float, max_bytes: int, cancelled: Callable[[], bool]
    ) -> ProbeObservation:
        if cancelled():
            return ProbeObservation(None, 0, "cancelled")
        payload = {
            "model": route_id,
            "messages": [{"role": "user", "content": "Return exactly: OK"}],
            "max_tokens": 1,
            "temperature": 0,
            "stream": False,
        }
        # The byte cap counts decoded bytes only if the reply is not compressed:
        # ask for identity and refuse an encoded reply rather than inflating it.
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(omniroute_evidence_headers())
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        limit = min(timeout, _MAX_SECONDS)
        started = clock()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit

        def stop() -> str:
            if cancelled():
                return "cancelled"
            if loop.time() >= deadline or clock() - started >= limit:
                return "deadline"
            return ""

        client = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(retries=0),
            timeout=httpx.Timeout(max(0.001, limit)),
            follow_redirects=False,
            trust_env=False,
        )
        used = 0
        try:

            async def read_response() -> ProbeObservation:
                async with client:
                    if reason := stop():
                        return ProbeObservation(None, used, reason)
                    return await read_body()

            async def read_body() -> ProbeObservation:
                nonlocal used
                async with client.stream(
                    "POST", endpoint, content=body, headers=headers
                ) as response:
                    if reason := stop():
                        return ProbeObservation(None, used, reason)
                    if 300 <= response.status_code < 400:
                        return ProbeObservation(
                            HealthResult(False, "redirect_refused", response.status_code), used
                        )
                    if response.is_success:
                        untrusted = untrusted_response_reason(
                            omniroute_response_anomalies(response.headers)
                        )
                        if untrusted is not None:
                            return ProbeObservation(
                                HealthResult(False, untrusted, response.status_code), used
                            )
                        served = served_identity_from_headers(dict(response.headers))
                        if check_served(route_id, served).status != "verified":
                            return ProbeObservation(
                                HealthResult(
                                    False, "served_identity_mismatch", response.status_code
                                ),
                                used,
                            )
                    encoding = response.headers.get("content-encoding", "").strip().lower()
                    if encoding not in ("", "identity"):
                        # Not a verdict on the route: nothing is recorded.
                        return ProbeObservation(None, used, "encoded_response")
                    declared = response.headers.get("content-length", "").strip()
                    if declared.isdigit() and int(declared) > max_bytes:
                        return ProbeObservation(
                            HealthResult(False, "response_byte_limit", response.status_code),
                            max_bytes + 1,
                        )
                    chunks = bytearray()
                    # No HTTPX rechunking: reject an oversized raw chunk before
                    # copying it or asking the transport for another one.
                    async for chunk in response.aiter_raw():
                        if len(chunk) > max_bytes - used:
                            used = max_bytes + 1
                            return ProbeObservation(
                                HealthResult(False, "response_byte_limit", response.status_code),
                                used,
                            )
                        used += len(chunk)
                        if reason := stop():
                            return ProbeObservation(None, used, reason)
                        if used > 65_536:
                            return ProbeObservation(
                                HealthResult(False, "malformed_response", response.status_code),
                                used,
                            )
                        chunks.extend(chunk)
                    if not response.is_success:
                        result = classify_probe_status(
                            response.status_code,
                            retry_after_seconds=_retry_after_headers(
                                response.headers, now=datetime.now(timezone.utc)
                            ),
                            body=chunks.decode("utf-8", errors="replace"),
                        )
                        # Classify using the body, but never publish upstream error text:
                        # only a fixed-vocabulary flag reaches ``error_message`` so the
                        # ladder can still scope catalog-stale and key-limit failures.
                        return ProbeObservation(
                            HealthResult(
                                False,
                                result.category,
                                result.status_code,
                                result.retry_after_seconds,
                                error_message=_sanitized_flag(
                                    chunks.decode("utf-8", errors="replace")
                                ),
                            ),
                            used,
                        )
                    try:
                        answer = json.loads(chunks) if chunks else {}
                    except (TypeError, ValueError):
                        return ProbeObservation(
                            HealthResult(False, "malformed_response", response.status_code), used
                        )
                    if is_inband_billing_refusal(answer):
                        return ProbeObservation(
                            HealthResult(
                                False,
                                "payment_required",
                                response.status_code,
                                error_message="inband_refusal",
                            ),
                            used,
                        )
                    if not _has_inference_output(answer):
                        flags = _empty_but_alive_flags(
                            answer, requested=route_id, headers=response.headers
                        )
                        if flags is None:
                            return ProbeObservation(
                                HealthResult(False, "malformed_response", response.status_code),
                                used,
                            )
                        return ProbeObservation(
                            HealthResult(
                                True, "healthy", response.status_code, error_message=flags
                            ),
                            used,
                        )
                    return ProbeObservation(
                        HealthResult(True, "healthy", response.status_code), used
                    )

            task = asyncio.create_task(read_response())
            try:
                while not (stop_reason := stop()):
                    # Observe run cancellation even when a send stalls before
                    # headers or between body chunks. Never close from a thread.
                    remaining = deadline - loop.time()
                    done, _ = await asyncio.wait((task,), timeout=min(0.05, remaining))
                    if done:
                        observation = task.result()
                        if reason := stop():
                            return ProbeObservation(None, observation.response_bytes, reason)
                        return observation
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            return ProbeObservation(None, used, stop_reason)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return ProbeObservation(None, used, "deadline")
        except Exception:
            if cancelled():
                return ProbeObservation(None, used, "cancelled")
            if clock() - started >= limit:
                return ProbeObservation(None, used, "deadline")
            return ProbeObservation(None, used, "transport_exception")

    return probe
