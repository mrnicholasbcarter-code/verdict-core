"""Authority and accounting for one opt-in confirmation batch per run."""

from __future__ import annotations

import contextlib
import json
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from verdict.http_safety import omniroute_evidence_headers
from verdict.orchestration.contracts import OrchestrationError
from verdict.orchestration.receipt import EventLog
from verdict.served_identity import check_served, served_identity_from_headers
from verdict.subagent_selection import HealthResult, _has_inference_output

_MAX_REQUESTS = 8
_MAX_BYTES = 1_048_576
_MAX_SECONDS = 120.0
_PHASE = "reroute_confirmations"


@dataclass(frozen=True)
class ProbeObservation:
    result: HealthResult | None
    response_bytes: int
    stop_reason: str = ""


BoundedProbe = Callable[[str, float, int, Callable[[], bool]], ProbeObservation]


class RerouteConfirmations:
    """An exclusive, non-refundable run claim and a bounded sequence of sends.

    The selector calls this synchronously in its worker thread. The runtime may
    close it from the event-loop thread; no lock is held across transport I/O.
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
        self._lock = threading.Lock()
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

    def _stop_for_authority(self) -> str:
        if self._closed.is_set() or self._cancelled():
            return "cancelled"
        if self._remaining() <= 0:
            return "deadline"
        return ""

    def _audit(self, state: str, **fields: Any) -> None:
        self._emit("controller", self._node_id, phase=_PHASE, state=state, **fields)

    def _claim(self) -> None:
        # O_EXCL serializes competing nodes *and* controllers. Closing the fd
        # does not release the claim. Neither a torn audit nor a partial batch
        # may remove it. Also refuse a prior audit if the marker went missing.
        fd = os.open(
            self._run_dir / "reroute-confirmations.claim",
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        directory = os.open(self._run_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        events = EventLog(self._run_dir / "events.jsonl", repair=False).read()
        if any(e.type == "controller" and e.data.get("phase") == _PHASE for e in events):
            raise FileExistsError("the run already recorded a confirmation batch")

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
                self._claim()
            except FileExistsError:
                self.stop_reason = "reservation_spent"
                return False
            except (OSError, OrchestrationError, ValueError):
                self.stop_reason = "reservation_unavailable"
                return False
            try:
                self._audit(
                    "RESERVED",
                    first_pass_probes=first_pass_probes,
                    deferred_count=deferred_count,
                    max_requests=_MAX_REQUESTS,
                    max_output_tokens=1,
                    max_response_bytes=_MAX_BYTES,
                    max_duration_seconds=max(0.0, self._remaining()),
                )
            except (OSError, OrchestrationError, ValueError):
                # Nothing has been sent yet, so the claim may be released: a
                # failed audit must not make the run's one batch unusable.
                with contextlib.suppress(OSError):
                    (self._run_dir / "reroute-confirmations.claim").unlink(missing_ok=True)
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
        observation = probe(route_id, timeout, max_bytes, lambda: bool(self._stop_for_authority()))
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
            with contextlib.suppress(OSError, OrchestrationError, ValueError):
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


def openai_reroute_probe(
    base_url: str,
    *,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> BoundedProbe:
    """One exact-route confirmation over a bounded, non-redirecting stream.

    The whole call shares the batch's remaining wall clock. Bytes are counted as
    they arrive so a body that overruns is never fully read. Redirects are never
    followed; a wrong served identity or an empty reply is not proof.
    """
    endpoint = base_url.rstrip("/") + "/chat/completions"

    def probe(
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
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        headers.update(omniroute_evidence_headers())
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        limit = min(timeout, _MAX_SECONDS)
        started = clock()
        client = httpx.Client(
            transport=transport or httpx.HTTPTransport(retries=0),
            timeout=httpx.Timeout(max(0.001, limit)),
            follow_redirects=False,
            trust_env=False,
        )
        # Closing the client is the only portable way to bound a stalled read in
        # a worker thread; the stream then raises and is classified below.
        timer = threading.Timer(limit, client.close)
        timer.daemon = True
        timer.start()
        used = 0
        try:
            with client.stream("POST", endpoint, content=body, headers=headers) as response:
                if cancelled():
                    return ProbeObservation(None, used, "cancelled")
                if 300 <= response.status_code < 400:
                    return ProbeObservation(
                        HealthResult(False, "redirect_refused", response.status_code), used
                    )
                served = served_identity_from_headers(dict(response.headers))
                if check_served(route_id, served).status != "verified":
                    return ProbeObservation(
                        HealthResult(False, "served_identity_mismatch", response.status_code), used
                    )
                declared = response.headers.get("content-length", "").strip()
                if declared.isdigit() and int(declared) > max_bytes:
                    return ProbeObservation(
                        HealthResult(False, "response_byte_limit", response.status_code),
                        max_bytes + 1,
                    )
                chunks = bytearray()
                for chunk in response.iter_raw():
                    if cancelled() or clock() - started > limit:
                        return ProbeObservation(None, used, "cancelled")
                    used += len(chunk)
                    if used > max_bytes:
                        # Over-report by one: the batch must record the byte
                        # limit, never "exhausted", after a real overrun.
                        return ProbeObservation(
                            HealthResult(False, "response_byte_limit", response.status_code),
                            max_bytes + 1,
                        )
                    chunks.extend(chunk)
                if used > 65_536:
                    return ProbeObservation(
                        HealthResult(False, "malformed_response", response.status_code), used
                    )
                try:
                    answer = json.loads(chunks) if chunks else {}
                except (TypeError, ValueError):
                    return ProbeObservation(
                        HealthResult(False, "malformed_response", response.status_code), used
                    )
                if not 200 <= response.status_code < 300:
                    return ProbeObservation(
                        HealthResult(False, "unhealthy", response.status_code), used
                    )
                if not _has_inference_output(answer):
                    return ProbeObservation(
                        HealthResult(False, "malformed_response", response.status_code), used
                    )
                return ProbeObservation(HealthResult(True, "healthy", response.status_code), used)
        except (httpx.HTTPError, OSError):
            if cancelled():
                return ProbeObservation(None, used, "cancelled")
            return ProbeObservation(HealthResult(False, "transport", None), used)
        finally:
            timer.cancel()
            client.close()

    return probe
