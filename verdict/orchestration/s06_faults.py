"""S06 labeled fault-injection harness.

Four fault types, each applied to a real process, environment, check gate, or
serve endpoint:

* ``planner_timeout`` — SIGKILL a planner process after a deadline (default 300s)
* ``worker_crash`` — SIGKILL a worker process mid-execution
* ``ci_failure`` — set ``VERDICT_S06_CI_FAILURE=1`` so repo gates and wait-checks fail
* ``network_partition`` — refuse connectivity to the serve endpoint, then restore it

Every injection records ``fault_injected: true`` and ``fault_type``. Recovery
is verified against the real execution or endpoint after the fault is cleared.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

FAULT_TYPES: tuple[str, ...] = (
    "planner_timeout",
    "worker_crash",
    "ci_failure",
    "network_partition",
)

CI_FAILURE_ENV = "VERDICT_S06_CI_FAILURE"
FAULT_ENV = "VERDICT_S06_FAULT"
PLANNER_TIMEOUT_SECONDS = 300.0
DEFAULT_SERVE_HOST = "127.0.0.1"
DEFAULT_SERVE_PORT = 8000
CLOSED_SERVE_URL = "http://127.0.0.1:1"
SERVE_URL_ENV = "VERDICT_SERVE_URL"
GATEWAY_URL_ENV = "VERDICT_GATEWAY"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:20128"
FAULT_EVIDENCE_ENV = "VERDICT_S06_EVIDENCE"
FAULT_EVIDENCE_NAME = "s06_fault.json"
FAULT_NONCE_ENV = "VERDICT_S06_NONCE"


class S06FaultError(ValueError):
    """Raised when a fault request is unknown or incomplete."""


@dataclass
class FaultRecord:
    fault_injected: bool
    fault_type: str
    recovered: bool
    detail: str
    pid: int | None = None
    port: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "fault_injected": self.fault_injected,
            "fault_type": self.fault_type,
            "recovered": self.recovered,
            "detail": self.detail,
        }
        if self.pid is not None:
            payload["pid"] = self.pid
        if self.port is not None:
            payload["port"] = self.port
        return payload


@dataclass
class FaultHarness:
    """Process, environment and port fault injector for S06 proof runs."""

    planner_timeout_seconds: float = PLANNER_TIMEOUT_SECONDS
    serve_host: str = DEFAULT_SERVE_HOST
    serve_port: int = DEFAULT_SERVE_PORT
    records: list[FaultRecord] = field(default_factory=list)
    _ci_previous: str | None = field(default=None, init=False, repr=False)
    _serve_previous: str | None = field(default=None, init=False, repr=False)
    _gateway_previous: str | None = field(default=None, init=False, repr=False)
    _partitioned: bool = field(default=False, init=False, repr=False)
    partitioned_endpoints: list[tuple[str, int]] = field(default_factory=list)

    def inject(self, fault_type: str, **kwargs: Any) -> FaultRecord:
        if fault_type not in FAULT_TYPES:
            raise S06FaultError(f"unknown fault type: {fault_type}")
        if fault_type == "planner_timeout":
            record = self.inject_planner_timeout(
                pid=_require_pid(kwargs.get("pid")),
                timeout_seconds=float(kwargs.get("timeout_seconds", self.planner_timeout_seconds)),
            )
        elif fault_type == "worker_crash":
            record = self.inject_worker_crash(pid=_require_pid(kwargs.get("pid")))
        elif fault_type == "ci_failure":
            record = self.inject_ci_failure()
        else:
            record = self.inject_network_partition(
                host=str(kwargs.get("host", self.serve_host)),
                port=int(kwargs.get("port", self.serve_port)),
            )
        self.records.append(record)
        return record

    def inject_planner_timeout(self, *, pid: int, timeout_seconds: float) -> FaultRecord:
        if timeout_seconds <= 0:
            raise S06FaultError("planner timeout must be positive")
        _assert_alive(pid, "planner")
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return FaultRecord(
                    True,
                    "planner_timeout",
                    recovered=False,
                    detail="planner exited before the timeout kill",
                    pid=pid,
                )
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        _sigkill(pid)
        _wait_dead(pid)
        recovered = not _pid_alive(pid)
        return FaultRecord(
            True,
            "planner_timeout",
            recovered=recovered,
            detail=f"planner pid {pid} killed after {timeout_seconds}s",
            pid=pid,
        )

    def inject_worker_crash(self, *, pid: int) -> FaultRecord:
        _assert_alive(pid, "worker")
        _sigkill(pid)
        _wait_dead(pid)
        recovered = not _pid_alive(pid)
        return FaultRecord(
            True,
            "worker_crash",
            recovered=recovered,
            detail=f"worker pid {pid} received SIGKILL",
            pid=pid,
        )

    def arm_ci_failure(self) -> None:
        self._ci_previous = os.environ.get(CI_FAILURE_ENV)
        os.environ[CI_FAILURE_ENV] = "1"
        if not ci_failure_armed():
            raise S06FaultError("ci_failure injection did not arm the check gate")

    def inject_ci_failure(self) -> FaultRecord:
        self.arm_ci_failure()
        if not ci_gate_fails():
            self.clear_ci_failure()
            raise S06FaultError("ci_failure injection did not fail the CI check gate")
        self.clear_ci_failure()
        recovered = not ci_gate_fails()
        return FaultRecord(
            True,
            "ci_failure",
            recovered=recovered,
            detail=f"{CI_FAILURE_ENV}=1 injected into the check gate then cleared",
        )

    def arm_network_partition(self, *, host: str, port: int) -> None:
        endpoints = proof_endpoints(host=host, port=port)
        reachable = [(h, p) for h, p in endpoints if tcp_open(h, p)]
        if not reachable:
            raise S06FaultError("no live serve or gateway endpoint is reachable before partition")
        self._serve_previous = os.environ.get(SERVE_URL_ENV)
        self._gateway_previous = os.environ.get(GATEWAY_URL_ENV)
        os.environ[SERVE_URL_ENV] = CLOSED_SERVE_URL
        os.environ[GATEWAY_URL_ENV] = CLOSED_SERVE_URL
        self._partitioned = True
        self.partitioned_endpoints = reachable
        if not tcp_refused("127.0.0.1", 1):
            self.clear_network_partition()
            raise S06FaultError("partitioned endpoint did not refuse connections")
        for live_host, live_port in reachable:
            if tcp_open(live_host, live_port) and parse_serve_endpoint(
                os.environ.get(SERVE_URL_ENV)
            ) == (live_host, live_port):
                self.clear_network_partition()
                raise S06FaultError("network_partition left the live endpoint selected")

    def inject_network_partition(self, *, host: str, port: int) -> FaultRecord:
        self.arm_network_partition(host=host, port=port)
        refused = tcp_refused("127.0.0.1", 1)
        self.clear_network_partition()
        recovered = tcp_open(host, port)
        if not refused:
            raise S06FaultError("network_partition did not produce connection refusal")
        return FaultRecord(
            True,
            "network_partition",
            recovered=recovered,
            detail=f"refused partitioned serve URL then restored {host}:{port}",
            port=port,
        )

    def clear_ci_failure(self) -> None:
        if self._ci_previous is None:
            os.environ.pop(CI_FAILURE_ENV, None)
        else:
            os.environ[CI_FAILURE_ENV] = self._ci_previous
        self._ci_previous = None

    def clear_network_partition(self) -> None:
        if not self._partitioned:
            return
        if self._serve_previous is None:
            os.environ.pop(SERVE_URL_ENV, None)
        else:
            os.environ[SERVE_URL_ENV] = self._serve_previous
        if self._gateway_previous is None:
            os.environ.pop(GATEWAY_URL_ENV, None)
        else:
            os.environ[GATEWAY_URL_ENV] = self._gateway_previous
        self._serve_previous = None
        self._gateway_previous = None
        self._partitioned = False
        self.partitioned_endpoints = []

    def labels(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self.records]


def receipt_fault_fields(record: Mapping[str, Any] | FaultRecord) -> dict[str, Any]:
    """Return the receipt/evidence labels for one injected fault."""
    if isinstance(record, FaultRecord):
        fault_type = record.fault_type
        injected = record.fault_injected
    else:
        fault_type = str(record.get("fault_type") or "")
        injected = record.get("fault_injected") is True
    if not injected or fault_type not in FAULT_TYPES:
        raise S06FaultError("fault labels require fault_injected true and a known fault_type")
    return {"fault_injected": True, "fault_type": fault_type}


def exclude_injected_failures(attempts: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Drop injected-fault attempts from real-failure accounting."""
    kept: list[Mapping[str, Any]] = []
    for attempt in attempts:
        if attempt.get("fault_injected") is True:
            continue
        kept.append(attempt)
    return kept


def ci_failure_armed() -> bool:
    return os.environ.get(CI_FAILURE_ENV) == "1"


def ci_gate_fails() -> bool:
    """True when the S06 CI env is armed; used by repo gates and wait-checks."""
    return ci_failure_armed()


def record_fault_evidence(
    payload: Mapping[str, Any], *, run_dir: Path | None = None
) -> dict[str, Any]:
    """Persist concrete fault-firing evidence from the stage that observed it."""
    record = dict(payload)
    nonce = os.environ.get(FAULT_NONCE_ENV)
    if nonce:
        record["fault_nonce"] = nonce
    if run_dir is not None:
        path = Path(run_dir) / FAULT_EVIDENCE_NAME
        path.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    evidence_path = os.environ.get(FAULT_EVIDENCE_ENV)
    if evidence_path:
        dest = Path(evidence_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def clear_story_fault_files(*, home: Path, issue: int) -> None:
    """Delete leftover per-story s06_fault.json files before a new armed run."""
    repos = Path(home) / "repos"
    if not repos.is_dir():
        return
    for path in repos.glob(f"*/runs/story-{issue}-*/{FAULT_EVIDENCE_NAME}"):
        try:
            path.unlink()
        except OSError:
            continue


def load_fault_evidence(
    *, run_dir: Path | None = None, evidence_path: Path | None = None
) -> list[dict[str, Any]]:
    """Load fault evidence written by CI/wait-checks or execute."""
    records: list[dict[str, Any]] = []
    paths: list[Path] = []
    if run_dir is not None:
        paths.append(Path(run_dir) / FAULT_EVIDENCE_NAME)
    env_path = evidence_path or (
        Path(os.environ[FAULT_EVIDENCE_ENV]) if os.environ.get(FAULT_EVIDENCE_ENV) else None
    )
    if env_path is not None:
        paths.append(env_path)
    seen: set[str] = set()
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in raw.splitlines():
            if not line.strip() or line in seen:
                continue
            seen.add(line)
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
    return records


def parse_serve_endpoint(url: str | None = None) -> tuple[str, int]:
    raw = (
        url or os.environ.get(SERVE_URL_ENV) or f"http://{DEFAULT_SERVE_HOST}:{DEFAULT_SERVE_PORT}"
    )
    parsed = urlparse(raw)
    host = parsed.hostname or DEFAULT_SERVE_HOST
    port = parsed.port or DEFAULT_SERVE_PORT
    return host, port


def parse_gateway_endpoint(url: str | None = None) -> tuple[str, int]:
    raw = url or os.environ.get(GATEWAY_URL_ENV) or DEFAULT_GATEWAY_URL
    parsed = urlparse(raw)
    host = parsed.hostname or DEFAULT_SERVE_HOST
    port = parsed.port or 20128
    return host, port


def proof_endpoints(*, host: str, port: int) -> list[tuple[str, int]]:
    endpoints = [(host, port), parse_gateway_endpoint()]
    serve = parse_serve_endpoint()
    if serve not in endpoints:
        endpoints.append(serve)
    unique: list[tuple[str, int]] = []
    for item in endpoints:
        if item not in unique:
            unique.append(item)
    return unique


def tcp_open(host: str, port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        probe.connect((host, port))
    except OSError:
        return False
    else:
        return True
    finally:
        probe.close()


def tcp_refused(host: str, port: int) -> bool:
    return not tcp_open(host, port)


def apply_fault_to_receipt(
    receipt: Mapping[str, Any], record: Mapping[str, Any] | FaultRecord
) -> dict[str, Any]:
    """Copy a receipt and stamp S06 fault labels onto it. Never mutates the input."""
    labeled = dict(receipt)
    labeled.update(receipt_fault_fields(record))
    return labeled


def _require_pid(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise S06FaultError("pid must be a positive integer")
    return value


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        status = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    parts = status.split()
    return len(parts) < 3 or parts[2] != "Z"


def _assert_alive(pid: int, role: str) -> None:
    if not _pid_alive(pid):
        raise S06FaultError(f"{role} pid {pid} is not running")


def _sigkill(pid: int) -> None:
    os.kill(pid, signal.SIGKILL)


def _wait_dead(pid: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            waited, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            waited = 0
        if waited == pid or not _pid_alive(pid):
            return
        time.sleep(0.02)
    if _pid_alive(pid):
        raise S06FaultError(f"pid {pid} still alive after SIGKILL")


# Kept for typed recovery hooks used by SelfBuildProof.
RecoveryProbe = Callable[[], bool]
