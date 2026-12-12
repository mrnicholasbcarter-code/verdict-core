"""Doctor diagnostics — canonical implementation of ``verdict doctor`` checks.

Moved from ``verdict/cli.py`` so that ``verdict/actions`` can import domain
logic without a back-edge into the CLI layer.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml
from rich.prompt import Prompt

# ---------------------------------------------------------------------------
# _cli_bootstrap is canonical in verdict.actions.helpers; import it here so
# _doctor_gateway_lifecycle and _collect_doctor_diagnostics keep working.
# ---------------------------------------------------------------------------
from verdict.actions.helpers import _cli_bootstrap
from verdict.doctor_presentation import REMOVE_INDEX_LOCK, index_lock_removal_command
from verdict.http_safety import open_no_redirect

# ---------------------------------------------------------------------------
# _DOCTOR_NETWORK_ERROR_MARKERS — substrings that indicate a transient
# third-party network problem in documentation-preflight reports.
# ---------------------------------------------------------------------------
_DOCTOR_NETWORK_ERROR_MARKERS = (
    "rate limit",
    "http error 429",
    "urlerror",
    "timed out",
    "connection refused",
    "name or service not known",
)


# ---------------------------------------------------------------------------
# OmniRoute API utilities — copied from cli.py to avoid a circular import.
# ---------------------------------------------------------------------------
def _read_omniroute_token() -> str | None:
    """The OmniRoute gateway key via the one resolver (BOD-411 D29).

    ``credentials_store.resolve_api_key`` checks ``VERDICT_OMNIROUTE_API_KEY``/
    ``OMNIROUTE_API_KEY`` (env, then the credential store), the owner-only
    ``omniroute-api-key`` key file, then Prime's ``auth.json`` -- in that
    documented precedence. It never inspects anything else.
    """
    from verdict.credentials_store import resolve_api_key

    return resolve_api_key()


def _omniroute_api_request(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """Make an authenticated request to the explicitly configured local router."""
    token = _read_omniroute_token()
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    import urllib.request
    from urllib.error import URLError

    base_url = os.getenv("OMNIROUTE_BASE_URL")
    if not base_url:
        for candidate_url in ("http://localhost:20128", "http://localhost:20129"):
            try:
                health_req = urllib.request.Request(
                    candidate_url.rstrip("/") + "/api/health",
                    headers={"Accept": "application/json"},
                    method="GET",
                )
                with urllib.request.urlopen(health_req, timeout=2) as resp:  # nosec B310
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("status") == "ok":
                        base_url = candidate_url
                        break
            except (URLError, Exception):
                continue
        if not base_url:
            return None
    url = base_url.rstrip("/") + "/" + path.lstrip("/")

    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with open_no_redirect(req, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    except (URLError, Exception):
        return None


def _doctor_documentation_preflight_is_network_only_failure(report: Any) -> bool:
    """Return True only when a blocked documentation preflight is explained
    entirely by a transient third-party network/rate-limit condition.

    The preflight is network-only iff:

    * the local documentation set has no real gaps (``missing == 0``,
      ``stale == 0`` and ``orphaned == 0``), and
    * there is at least one error, and every error is a ``resolve`` or
      ``inventory`` fetch error that carries one of
      ``_DOCTOR_NETWORK_ERROR_MARKERS``.

    A bare ``HTTP Error 403`` (auth/permission) is NOT network-only; a 403
    counts only when the same error text also says ``rate limit``. Anything
    else is a real issue.
    """
    if getattr(report, "missing", 0) or getattr(report, "stale", 0):
        return False
    if getattr(report, "orphaned", 0):
        return False
    errors = tuple(getattr(report, "errors", ()) or ())
    if not errors:
        return False
    for error in errors:
        parts = error.split(":", 2)
        if len(parts) < 3 or parts[1] not in {"resolve", "inventory"}:
            return False
        lowered = error.lower()
        if not any(marker in lowered for marker in _DOCTOR_NETWORK_ERROR_MARKERS):
            return False
    return True


class DoctorDiagnostics:
    """Result of the single shared ``verdict doctor`` diagnostics collector.

    Both text and ``--json`` modes render this same object, so they always
    agree on ``issues`` (exit 1 iff non-empty) and ``warnings`` (non-fatal).
    ``sections`` holds ``(label, state, detail)`` rows for text rendering;
    ``state`` ``"section"`` / ``"header"`` render a heading, ``"note"`` a dim line.
    """

    def __init__(self) -> None:
        self.issues: list[str] = []
        self.warnings: list[str] = []
        self.fixed: list[str] = []
        self.sections: list[tuple[str, str, str]] = []
        #: Structured repairs the collector itself attached to findings (never parsed text).
        self.repairs: list[dict[str, str]] = []
        self.capability_report: dict[str, Any] = {}
        self.documentation_preflight: dict[str, Any] = {}
        self.shared_memory: Any = None
        self.config_loaded: bool = False
        #: Report-only gateway lifecycle state. ``doctor`` never starts a gateway.
        self.gateway_lifecycle: dict[str, Any] = {}
        #: The newest ``verdict acceptance run`` result (``acceptance_state.doctor_check``).
        self.acceptance: dict[str, Any] = {}


DOCTOR_PREFLIGHT_TIMEOUT_DEFAULT = 120.0


def _doctor_progress(message: str) -> None:
    """Write one doctor progress line to stderr so ``--json`` stdout stays pure."""
    print(f"  {message}", file=sys.stderr, flush=True)


def _doctor_fix_gateway(
    config: dict[str, Any],
    config_path: str,
    sections: list[tuple[str, str, str]],
    fixed_issues: list[str],
) -> str | None:
    """Persist the single healthy local gateway for an old config under --fix.

    Writes ``gateway_url`` into ``verdict.yaml`` and, when the credential
    store has no ``OMNIROUTE_BASE_URL`` yet, stores the same URL there (a URL,
    not a secret). The process environment is never mutated. Returns the
    repaired URL, or ``None`` when nothing was repaired.
    """
    from verdict import provider_detection
    from verdict.credentials_store import CredentialsStore

    try:
        healthy = [g for g in provider_detection.probe_gateways() if g.health_ok]
    except Exception as exc:
        sections.append(("Gateway detection", "warn", str(exc)))
        return None
    if len(healthy) != 1:
        if len(healthy) > 1:
            sections.append(
                (
                    "Gateway detection",
                    "warn",
                    "Multiple healthy gateways found; set OMNIROUTE_BASE_URL to choose one.",
                )
            )
        return None
    url = healthy[0].url
    config["gateway_url"] = url
    try:
        with open(config_path, "w") as f:
            yaml.safe_dump(config, f, default_flow_style=False)
    except Exception as exc:
        sections.append(("Gateway repair failed", "failed", str(exc)))
        return None
    sections.append(("Gateway configured", "ok", f"gateway_url: {url}"))
    fixed_issues.append("No gateway URL configured")
    try:
        store = CredentialsStore()
        if "OMNIROUTE_BASE_URL" not in store.load():
            store.set("OMNIROUTE_BASE_URL", url)
            sections.append(("Stored credential", "ok", "OMNIROUTE_BASE_URL"))
            fixed_issues.append("Required credential OMNIROUTE_BASE_URL is not set")
    except PermissionError as exc:
        sections.append(("Credential store", "failed", str(exc)))
    return url


def _gateway_probe_for(bootstrap: Any) -> Any:
    """Readiness probe carrying the gateway credential, when one is configured.

    A gateway that requires a key answers 401 to an unauthenticated probe, which
    would be reported as unhealthy: ``doctor`` would call a healthy gateway broken,
    and ensure would fail closed against it. The key is read by the name the
    provider binding declares (``api_key_env``), from the exported environment and
    then the credential store, and is never printed.
    """
    from verdict.gateway_lifecycle import authenticated_gateway_probe
    from verdict.provider_bootstrap import load_credential_store_env

    def _gateway_root(url: str) -> str:
        # Provider bindings carry the OpenAI-compatible base (``.../v1``); the
        # gateway URL is the bare origin. Compare the same root for both.
        root = url.rstrip("/")
        return root[: -len("/v1")] if root.endswith("/v1") else root

    gateway_root = _gateway_root(bootstrap.gateway_url or "")
    names = [
        binding.api_key_env
        for binding in bootstrap.providers.values()
        if getattr(binding, "api_key_env", None) and _gateway_root(binding.base_url) == gateway_root
    ]
    api_key: str | None = None
    store: dict[str, str] | None = None
    for name in names:
        api_key = (os.getenv(str(name)) or "").strip() or None
        if api_key is None:
            if store is None:
                store = load_credential_store_env()
            api_key = (store.get(str(name)) or "").strip() or None
        if api_key is not None:
            break
    timeout = doctor_probe_timeout(DOCTOR_GATEWAY_TIMEOUT_ENV, DEFAULT_DOCTOR_GATEWAY_TIMEOUT_S)
    return authenticated_gateway_probe(
        api_key,
        timeout=timeout,
        timeout_retries=1,
        timeout_hint=f"raise {DOCTOR_GATEWAY_TIMEOUT_ENV} (now {timeout:g}s)",
    )


_USERINFO_RE = re.compile(r"(?<=://)[^/@\s]+@")


def _strip_userinfo(text: str) -> str:
    return _USERINFO_RE.sub("", text)


def _doctor_capability_gateway_probe() -> Callable[[str], dict[str, Any]]:
    """A capability-report gateway probe backed by doctor's authenticated probe.

    Only ``gateway.omniroute`` is probed. The API key is never returned; the
    endpoint and any detail text are redacted. A probe failure never raises.
    """

    def _probe(provider_id: str) -> dict[str, Any]:
        if provider_id != "gateway.omniroute":
            return {"reachable": False, "health_ok": False, "reason": "not probed by doctor"}
        from verdict.provider_bootstrap import BootstrapError, redact_url

        try:
            bootstrap = _cli_bootstrap()
            gateway_url = getattr(bootstrap, "gateway_url", None)
            if not gateway_url:
                return {"reachable": False, "health_ok": False, "reason": "no gateway url"}
            health = _gateway_probe_for(bootstrap)(gateway_url)
            reachable = bool(health.reachable)
            detail = getattr(health, "detail", None)
            if detail:
                reason = _strip_userinfo(str(redact_url(str(detail))))
            else:
                reason = "gateway healthy" if reachable else "gateway did not answer"
            endpoint = _strip_userinfo(str(redact_url(gateway_url)))
        except BootstrapError as exc:
            return {
                "reachable": False,
                "health_ok": False,
                "reason": exc.reason_code or "no gateway url",
            }
        except Exception as exc:
            return {
                "reachable": False,
                "health_ok": False,
                "reason": f"probe error: {type(exc).__name__}",
            }
        return {
            "reachable": reachable,
            "health_ok": reachable,
            "reason": reason,
            "endpoint": endpoint,
        }

    return _probe


DOCTOR_GATEWAY_TIMEOUT_ENV = "VERDICT_DOCTOR_GATEWAY_TIMEOUT_S"
DEFAULT_DOCTOR_GATEWAY_TIMEOUT_S = 10.0
DOCTOR_HEALTH_TIMEOUT_ENV = "VERDICT_DOCTOR_HEALTH_TIMEOUT_S"
DEFAULT_DOCTOR_HEALTH_TIMEOUT_S = 3.0
_MAX_DOCTOR_PROBE_TIMEOUT_S = 120.0


def doctor_probe_timeout(env_name: str, default: float) -> float:
    """Seconds one doctor gateway probe waits, from ``env_name`` or ``default``.

    A value that is not a finite number in (0, 120] is ignored, so a typo can
    neither hang doctor nor make every probe fail instantly.
    """
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0 or value > _MAX_DOCTOR_PROBE_TIMEOUT_S:
        return default
    return value


def _is_timeout(exc: BaseException) -> bool:
    from urllib.error import URLError

    if isinstance(exc, TimeoutError):
        return True
    return isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)


def gateway_health_failure(gateway_url: str, *, timeout: float) -> str | None:
    """``GET {gateway_url}/api/health``; ``None`` on HTTP 200, else why it failed.

    Retried exactly once, and only after a timeout: any answer, including an
    error status, is final. Healthy needs a 200; nothing else counts.
    """
    import urllib.request
    from urllib.error import URLError

    # Credential-free: no Authorization header, so the default opener is safe.
    health_req = urllib.request.Request(
        gateway_url.rstrip("/") + "/api/health",
        headers={"Accept": "application/json"},
        method="GET",
    )
    attempts = 2
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(health_req, timeout=timeout) as resp:  # nosec B310
                if resp.status != 200:
                    return f"HTTP {resp.status}"
                return None
        except Exception as exc:
            if _is_timeout(exc):
                if attempt < attempts:
                    continue
                return (
                    f"no answer within {timeout:g}s ({attempts} attempts); "
                    f"raise {DOCTOR_HEALTH_TIMEOUT_ENV} (now {timeout:g}s)"
                )
            if isinstance(exc, URLError):
                return f"{type(exc).__name__}: {exc.reason}"
            return f"{type(exc).__name__}: {exc}"
    return "no answer"  # pragma: no cover - the loop always returns


def _doctor_gateway_lifecycle(diag: DoctorDiagnostics) -> None:
    """Report gateway readiness in ``verdict doctor``. Never starts anything.

    The requirement and URL come from the shared bootstrap contract, and the
    state comes from ``inspect_gateway``, which probes at most once and never
    launches, signals or locks. Exit status is unchanged: an unready gateway is
    already reported by the reachability check above, so this section adds the
    named state rather than a second failure.
    """
    from verdict.gateway_lifecycle import inspect_gateway
    from verdict.provider_bootstrap import BootstrapError

    try:
        bootstrap = _cli_bootstrap()
        outcome = inspect_gateway(bootstrap, probe=_gateway_probe_for(bootstrap))
    except BootstrapError as exc:
        diag.gateway_lifecycle = {"state": "unknown", "reason": exc.reason_code}
        diag.sections.append(("Gateway lifecycle", "warn", exc.reason_code))
        return
    diag.gateway_lifecycle = outcome.to_dict()
    state = "ok" if outcome.ready else "warn"
    diag.sections.append(("Gateway lifecycle", state, outcome.describe()))
    if outcome.diagnostic is not None:
        diag.sections.append(("Gateway remediation", "note", outcome.diagnostic.remediation))


def _doctor_advisory_rankings(diag: DoctorDiagnostics) -> None:
    """Report the effective gateway kind and whether OmniRoute advisory rankings are active.

    Report only, never an issue: rankings are advisory and baseline order still holds
    without them. Uses the same gateway binding as the eligibility ladder.
    """
    from verdict.credentials_store import resolve_gateway_binding
    from verdict.omniroute_rankings import OmniRouteRankings, resolve_gateway_kind

    kind, source = resolve_gateway_kind()
    label = f"gateway_kind={kind or 'unset'} ({source})"
    if kind != "omniroute":
        diag.sections.append(
            (
                "Advisory rankings",
                "note",
                f"inactive: {label}; set gateway_kind: omniroute in verdict.yaml to enable",
            )
        )
        return
    # Same binding as `verdict choose` (env OMNIROUTE_BASE_URL, else the built-in
    # local gateway), so doctor reports what selection will query. Name it.
    gateway, key = resolve_gateway_binding()
    client = OmniRouteRankings(gateway, key, timeout=5.0)
    result = client.fetch("coding")
    if result.rows:
        detail = (
            f"active: {label}; {len(result.rows)} ranked providers (coding) at {client.gateway}"
        )
        diag.sections.append(("Advisory rankings", "ok", detail))
    else:
        omission = result.omission or "no rows"
        detail = f"inactive: {label}; rankings omitted ({omission}) at {client.gateway}"
        diag.sections.append(("Advisory rankings", "warn", detail))


def _doctor_billing_overlay_conflicts(diag: DoctorDiagnostics) -> None:
    """Warn when the operator overlay has both an alias name and its canonical for the same key.

    The canonical entry wins, but the duplicate is almost always a configuration mistake.
    """
    try:
        from verdict.connection_billing import check_overlay_conflicts

        warnings = check_overlay_conflicts()
    except Exception as exc:
        diag.warnings.append(f"Billing overlay conflict check failed: {exc}")
        return

    for warning in warnings:
        diag.warnings.append(warning)


def _doctor_billing_catalog_drift(diag: DoctorDiagnostics) -> None:
    """Warn when the installed OmniRoute version or TS file hash differs from the snapshot.

    This is advisory — a drift means the billing catalog snapshot may be stale and should
    be regenerated (``uv run python scripts/regenerate_connection_billing.py``).
    It is NOT a hard failure: the snapshot still works; only new entries are missing.
    """
    try:
        from verdict.connection_billing import check_drift

        result = check_drift()
    except Exception as exc:
        diag.sections.append(("Billing catalog", "warn", f"drift check error: {exc}"))
        diag.warnings.append(f"Billing catalog drift check failed: {exc}")
        return

    status = result.get("status", "unavailable")
    if status == "ok":
        installed = result.get("installed_version", "?")
        diag.sections.append(
            ("Billing catalog", "ok", f"snapshot matches installed OmniRoute {installed}")
        )
    elif status == "unavailable":
        diag.sections.append(
            ("Billing catalog", "warn", result.get("detail", "OmniRoute not found"))
        )
        diag.warnings.append("Billing catalog: OmniRoute package not found — cannot check drift")
    else:
        # drift — warning only, not a hard failure
        detail = result.get("detail", "drift detected")
        diag.sections.append(("Billing catalog", "warn", detail))
        diag.warnings.append(
            f"Billing catalog may be stale: {detail}. "
            "Run: uv run python scripts/regenerate_connection_billing.py"
        )


_ENV_KEY_REMEDY = (
    "Verdict needs a DB-backed OmniRoute API key. If this key is also set as "
    "OMNIROUTE_API_KEY in the gateway's own environment (for example ~/.omniroute/.env), "
    "OmniRoute treats it as its env key and refuses per-key status; remove it there and "
    "restart the gateway."
)


def _doctor_gateway_key(diag: DoctorDiagnostics, gateway_url: str) -> None:
    """Verdict's resolved key must be DB-backed: ``/api/v1/me/status`` answers 200 with metadata.

    A key equal to the gateway's own ``OMNIROUTE_API_KEY`` becomes OmniRoute's synthetic env
    key (manage scope, no per-key policy) and ``me/status`` rejects it, so discovery fails
    closed. 404 means the gateway has no per-key status. A timeout or transport error is a
    warning: the key is unverified, never assumed good.
    """
    import urllib.request
    from urllib.error import HTTPError

    from verdict.free_tier_admit import normalize_omniroute_origin

    def unverified(reason: object) -> None:
        diag.sections.append(("Gateway key", "warn", f"not verified: {reason}"))
        diag.warnings.append(f"Could not verify Verdict's OmniRoute key: {reason}")

    token = _read_omniroute_token()
    if not token:
        return
    try:
        request = urllib.request.Request(
            normalize_omniroute_origin(gateway_url) + "/api/v1/me/status",
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        )
        # me/status aggregates account quotas and has been observed taking ~27 s.
        with open_no_redirect(request, timeout=30) as response:
            status = response.status
            raw = response.read()
        body = json.loads(raw.decode("utf-8")) if status == 200 else None
    except HTTPError as exc:
        if exc.code == 404:
            return
        if exc.code not in (401, 403):  # outage or rate limit says nothing about the key
            unverified(f"HTTP {exc.code}")
            return
        diag.sections.append(("Gateway key", "failed", f"/api/v1/me/status HTTP {exc.code}"))
        diag.issues.append(
            f"OmniRoute refused Verdict's key at /api/v1/me/status (HTTP {exc.code}). "
            + _ENV_KEY_REMEDY
        )
        return
    except Exception as exc:  # bad URL, transport, protocol or unparseable body: never OK
        # Category only: exception text can echo the Authorization header (and the key).
        inner = getattr(exc, "reason", exc)
        unverified(type(inner if isinstance(inner, BaseException) else exc).__name__)
        return
    if status != 200:
        unverified(f"unexpected HTTP {status}")
        return
    key = body.get("apiKey") if isinstance(body, dict) else None
    if isinstance(key, dict) and key.get("id"):
        diag.sections.append(("Gateway key", "ok", f"DB-backed key {key.get('name') or 'unnamed'}"))
        return
    diag.sections.append(("Gateway key", "failed", "me/status returned no key metadata"))
    diag.issues.append("OmniRoute /api/v1/me/status returned no key metadata. " + _ENV_KEY_REMEDY)


#: ``OmniRouteHTTPTransport``'s default per-request timeout, which serve's transport uses.
_MANAGEMENT_PROBE_TIMEOUT_SECONDS = 5.0
_MANAGEMENT_TOKEN_REPAIR = (
    "verdict credentials set OMNIROUTE_MANAGEMENT_TOKEN --stdin "
    "(OmniRoute accepts an oma_ access token or a manage-scope API key)"
)
_SOURCE_PHRASE = {"environment": "the environment", "credential_store": "the credential store"}


def _resolved_management_token() -> tuple[str, str] | None:
    """The management token serve resolves and the name of its source.

    The value is ``credentials_store.resolve_management_token``'s (environment
    first, blank ignored, then the same-named credential-store field); it is
    used for the probe and never rendered. The source is recorded provenance:
    a value the CLI entry's ``load_into_env`` copied from the store is
    ``credential_store``, any other non-blank export is ``environment``.
    """
    from verdict.credentials_store import resolve_management_token_source

    return resolve_management_token_source()


def _doctor_management_token(diag: DoctorDiagnostics, gateway_url: str | None) -> None:
    """Validate the management token ``verdict serve`` resolves with one read-only GET.

    Serve reads OmniRoute's ``connections`` runtime source only with a management
    token; without one it reads ``health`` only and providers outside OmniRoute's
    monitored set read as unknown (info, not a failure). A token OmniRoute refuses
    (401) or forbids (403) is an issue: serve's runtime read fails and every
    candidate reads as unknown, so routing fails closed. A timeout, transport error
    or other status is a warning: the token is unverified, never assumed good.
    Rows name the token's source, never its value.
    """
    import urllib.request
    from urllib.error import HTTPError

    from verdict.free_tier_admit import normalize_omniroute_origin
    from verdict.omniroute import _RUNTIME_SOURCE_PATHS, CATALOG_MAX_RESPONSE_BYTES

    label = "Management token"
    resolved = _resolved_management_token()
    if resolved is None:
        diag.sections.append(
            (
                label,
                "note",
                "absent; runtime sources: health only (providers outside OmniRoute's "
                f"monitored set read as unknown). Set with: {_MANAGEMENT_TOKEN_REPAIR}",
            )
        )
        return
    token, source = resolved

    def unverified(reason: str) -> None:
        diag.sections.append((label, "warn", f"not verified: {reason} (source: {source})"))
        diag.warnings.append(
            f"Could not verify the OmniRoute management token from {_SOURCE_PHRASE[source]}: "
            f"{reason}"
        )

    if not gateway_url:
        unverified("no gateway URL configured")
        return
    # The management route serve's transport reads with this token.
    path = _RUNTIME_SOURCE_PATHS["connections"]
    try:
        request = urllib.request.Request(
            normalize_omniroute_origin(gateway_url) + path,
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        )
        with open_no_redirect(request, timeout=_MANAGEMENT_PROBE_TIMEOUT_SECONDS) as response:
            status = response.status
            raw = response.read(CATALOG_MAX_RESPONSE_BYTES + 1)
        if status != 200:
            unverified(f"unexpected HTTP {status}")
            return
        if len(raw) > CATALOG_MAX_RESPONSE_BYTES:
            unverified("response too large")
            return
        payload = json.loads(raw)
    except HTTPError as exc:
        if exc.code not in (401, 403):  # outage, rate limit or old gateway: says nothing
            unverified(f"HTTP {exc.code}")
            return
        word, cause = (
            ("rejected", "OmniRoute does not accept it")
            if exc.code == 401
            else ("forbidden", "it is not a management credential")
        )
        diag.sections.append(
            (
                label,
                "failed",
                f"OMNIROUTE_MANAGEMENT_TOKEN {word}: HTTP {exc.code} at {path} (source: {source})",
            )
        )
        issue = (
            f"OmniRoute {word} OMNIROUTE_MANAGEMENT_TOKEN from {_SOURCE_PHRASE[source]} "
            f"(HTTP {exc.code} at {path}; {cause}). verdict serve's runtime read fails, every "
            f"candidate reads as unknown and routing fails closed. Repair: {_MANAGEMENT_TOKEN_REPAIR}."
        )
        if source == "environment":
            issue += (
                " The exported OMNIROUTE_MANAGEMENT_TOKEN overrides the credential store: "
                "update or unset it in the environment too."
            )
        diag.issues.append(issue)
        return
    except Exception as exc:  # bad URL, transport, protocol or unparseable body: never OK
        # Category only: exception text can echo the Authorization header (and the token).
        inner = getattr(exc, "reason", exc)
        unverified(type(inner if isinstance(inner, BaseException) else exc).__name__)
        return
    if not isinstance(payload, (dict, list)):
        unverified("response is not a JSON object or array")
        return
    diag.sections.append(
        (label, "ok", f"valid (source: {source}); serve reads runtime sources health + connections")
    )


def census_runtime_section() -> tuple[str, str, str]:
    """The legacy census is retired; never recommend reinstalling it."""
    return (
        "Census runtime",
        "note",
        "Census retired in favour of the identify timers; keep legacy units disabled.",
    )


def _doctor_planner_supply(diag: DoctorDiagnostics) -> None:
    """ADR-051: warn when no route is in the frontier planner band.

    Reports ok when the frontier band has at least one model, warns when the
    frontier is empty (naming whether the fallback band is reachable), and
    falls back to a note when metadata or the gateway is unavailable.
    """
    from datetime import datetime, timezone

    from verdict.planner_band import compute_planner_bands, load_planner_band_config

    now = datetime.now(timezone.utc)

    try:
        from verdict.metadata.store import load_store

        metadata: Any = load_store()
    except Exception:
        diag.sections.append(("Planner supply", "note", "not available: metadata unavailable"))
        return

    try:
        from verdict.credentials_store import resolve_gateway_binding
        from verdict.free_tier_admit import normalize_omniroute_origin
        from verdict.omniroute_evidence import fetch_omniroute_evidence

        base_url, key = resolve_gateway_binding()
        evidence = fetch_omniroute_evidence(normalize_omniroute_origin(base_url), api_key=key)
        inventory_route_ids = list(evidence.inventory_route_ids)
    except Exception as exc:
        diag.sections.append(("Planner supply", "note", f"not available: {type(exc).__name__}"))
        return

    try:
        from verdict.orchestration.contracts import CapacityClass
        from verdict.planner_band import planner_supply_status

        config = load_planner_band_config()
        band = compute_planner_bands(inventory_route_ids, metadata, None, config=config, now=now)
        capacity_classes = {
            r: CapacityClass(evidence.route_capacities.get(r, "unknown"))
            for r in inventory_route_ids
        }
        status = planner_supply_status(inventory_route_ids, capacity_classes, band)
    except Exception as exc:
        _band_err_msg = f"band error: {type(exc).__name__}"
        diag.sections.append(("Planner supply", "warn", _band_err_msg))
        diag.warnings.append(_band_err_msg)
        return

    if not status["warning"]:
        diag.sections.append(("Planner supply", "ok", status["message"]))
    else:
        diag.sections.append(("Planner supply", "warn", status["message"]))
        diag.warnings.append(status["message"])


def _doctor_acceptance(diag: DoctorDiagnostics) -> None:
    """The newest live acceptance result: red or older than 2 h is an issue."""
    from verdict.acceptance_state import doctor_check

    row, issues, warnings = doctor_check()
    diag.acceptance = row
    age = row.get("age_seconds")
    detail = f"{row.get('state')}: " + row.get("path", "no result yet")
    if age is not None:
        detail += f", {age / 60:.0f} min old"
    state = "failed" if issues else "warning" if warnings else "ok"
    diag.sections.append(("Live acceptance", state, detail))
    diag.issues.extend(issues)
    diag.warnings.extend(warnings)


_OPENCODE_VERSION_TIMEOUT_SECONDS = 10.0
#: Most bytes (stdout and stderr together) kept from the ``--version`` check.  The line it
#: reads is a few bytes; a wrapper that prints more is broken or hostile, and unbounded
#: buffering would let it exhaust doctor's memory inside the timeout.
_OPENCODE_VERSION_MAX_OUTPUT_BYTES = 64 * 1024
#: Longest version text echoed in a doctor row.
_OPENCODE_VERSION_ECHO_CHARS = 60
_OPENCODE_READ_CHUNK_BYTES = 8192


class _OutputLimitExceededError(Exception):
    """A bounded subprocess printed more than the byte cap it was given."""


def _run_bounded(
    argv: list[str], timeout: float, max_output_bytes: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``argv`` in its own process group, bounded in time and output, and kill that group.

    ``VERDICT_OPENCODE_BIN`` may be a wrapper that spawns descendants, and
    ``subprocess.run`` kills only the direct child (and only on timeout), leaving them
    running.  Here the whole group is killed and the child reaped on every path: a normal
    exit, a timeout, too much output, and an error such as undecodable output.  Output is
    discarded on failure, so nothing is drained after the kill.

    Both streams are read in small chunks against one shared byte budget
    (``max_output_bytes``, default :data:`_OPENCODE_VERSION_MAX_OUTPUT_BYTES`); passing it
    raises :class:`_OutputLimitExceededError` instead of buffering further.  The wall-clock
    ``timeout`` still raises :class:`subprocess.TimeoutExpired`.
    """
    import contextlib
    import selectors
    import signal
    import time

    limit = _OPENCODE_VERSION_MAX_OUTPUT_BYTES if max_output_bytes is None else max_output_bytes
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    )
    try:
        deadline = time.monotonic() + timeout
        captured: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        total = 0
        with selectors.DefaultSelector() as selector:
            if proc.stdout is not None:
                selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
            if proc.stderr is not None:
                selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _events in selector.select(remaining):
                    chunk = os.read(key.fd, _OPENCODE_READ_CHUNK_BYTES)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise _OutputLimitExceededError(
                            f"`--version` output exceeded {limit} bytes"
                        )
                    captured[key.data].extend(chunk)
        proc.wait(timeout=max(deadline - time.monotonic(), 0.001))
        return subprocess.CompletedProcess(
            argv,
            proc.returncode,
            bytes(captured["stdout"]).decode(),
            bytes(captured["stderr"]).decode(),
        )
    finally:
        # The child leads the group (start_new_session), so its pid is the group id; a
        # group outlives its leader while any member runs, and the kernel does not reuse
        # a pid that is still a group id.
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        proc.wait()


_OPENCODE_VERSION_TOKEN = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]*)?")


def _installed_opencode_version(line: str) -> str:
    """The version an ``opencode --version`` line reports, as a whole token.

    The installed binary prints ``opencode v2.3.2``; ``2.3.2``, ``v2.3.2`` and
    ``opencode 2.3.2`` are accepted too.  Anything after the optional prefix is the version:
    it is never reduced to a leading ``X.Y.Z`` (``2.3.2.1`` and ``2.3.2custom`` are not
    ``2.3.2``).  Text that is not a version token is returned unchanged, so it can never equal
    the pinned release.
    """
    text = line.strip()
    if text.lower().startswith("opencode") and text[8:9].isspace():
        text = text[8:].strip()
    if text[:1] in {"v", "V"} and _OPENCODE_VERSION_TOKEN.match(text[1:]):
        text = text[1:]
    return text


def _doctor_opencode_version(diag: DoctorDiagnostics) -> None:
    """ADR-053 Decision 5: warn when installed OpenCode version differs from the pinned version.

    OpenCode is optional as an executor; a missing binary is a note, not an
    issue.  A version mismatch is a warning: the adapter is pinned to PINNED_VERSION in verdict/orchestration/executor_opencode.py
    and an upgrade or downgrade needs a re-run of the adapter's live check.
    """

    from verdict.orchestration.executor_opencode import PINNED_VERSION, _opencode_binary

    try:
        binary = _opencode_binary()
    except Exception as exc:
        diag.sections.append(("OpenCode", "note", f"binary resolution error: {exc}"))
        return

    try:
        result = _run_bounded([binary, "--version"], _OPENCODE_VERSION_TIMEOUT_SECONDS)
        if result.returncode != 0:
            # A wrapper can print the pinned version and still fail (for example before
            # reporting an initialisation error): that is a failed check, never "ok".
            diag.sections.append(
                (
                    "OpenCode",
                    "note",
                    f"version check failed: `--version` exited {result.returncode}",
                )
            )
            return
        version_line = (result.stdout or result.stderr or "").strip().splitlines()
        installed = version_line[0].strip() if version_line else ""
        # The adapter is pinned to the exact release: the whole token must match, so
        # "2.3.2-rc.1", "2.3.2.1" and "2.3.2custom" are each not "2.3.2".
        installed_version = _installed_opencode_version(installed)
    except FileNotFoundError:
        diag.sections.append(("OpenCode", "note", "not installed (binary not found on PATH)"))
        return
    except Exception as exc:
        diag.sections.append(("OpenCode", "note", f"version check error: {exc}"))
        return

    if not installed_version:
        diag.sections.append(("OpenCode", "note", "version unavailable"))
        return

    if installed_version == PINNED_VERSION:
        diag.sections.append(("OpenCode", "ok", f"v{installed_version}"))
    else:
        shown = installed_version[:_OPENCODE_VERSION_ECHO_CHARS]
        msg = (
            f"installed v{shown}, expected v{PINNED_VERSION}; "
            "re-run the adapter live check after upgrading"
        )
        diag.sections.append(("OpenCode", "warn", msg))
        diag.warnings.append(f"OpenCode version mismatch: {msg}")


def _collect_doctor_diagnostics(
    fix: bool,
    *,
    interactive: bool,
    preflight_timeout: float = DOCTOR_PREFLIGHT_TIMEOUT_DEFAULT,
    progress: Callable[[str], None] | None = None,
) -> DoctorDiagnostics:
    """Run every ``verdict doctor`` check once and return the shared result.

    ``interactive`` controls only whether duplicate OmniRoute nodes may be
    removed after a confirmation prompt (never in ``--json`` mode, which must
    keep stdout machine-readable).

    ``preflight_timeout`` bounds the documentation preflight in seconds
    (``0`` or less means unbounded). ``progress``, when given, receives short
    status lines before and during the (possibly slow) preflight work.
    """
    _omniroute_api_req = _omniroute_api_request

    diag = DoctorDiagnostics()
    sections = diag.sections
    issues_found = diag.issues
    warnings_found = diag.warnings
    fixed_issues = diag.fixed

    from verdict.capability_bootstrap import doctor_capability_report

    capability_report = doctor_capability_report(probe_gateway=_doctor_capability_gateway_probe())
    diag.capability_report = capability_report
    capabilities = capability_report.get("capabilities", [])
    if not isinstance(capabilities, list):
        capabilities = []
    covered = sum(
        1 for item in capabilities if isinstance(item, dict) and item.get("status") == "covered"
    )
    total = len(capabilities)
    sections.append(("Capability coverage", "ok", f"{covered}/{total} covered (bootstrap view)"))

    from verdict.documentation_preflight import run_documentation_preflight

    if progress is not None:
        progress("checking documentation memory (may take a while)...")
    deadline_seconds = preflight_timeout if preflight_timeout > 0 else None
    documentation_report = run_documentation_preflight(
        fix=fix, progress=progress, deadline_seconds=deadline_seconds
    )
    diag.documentation_preflight = documentation_report.to_dict()
    doc_timed_out = bool(getattr(documentation_report, "timed_out", False))
    network_only_doc_failure = (
        not doc_timed_out
        and not documentation_report.passed
        and _doctor_documentation_preflight_is_network_only_failure(documentation_report)
    )
    doc_state = (
        "ok" if documentation_report.passed else "warning" if network_only_doc_failure else "failed"
    )
    sections.append(
        (
            "Documentation preflight",
            doc_state,
            f"{documentation_report.status} ({documentation_report.inventory} documents, "
            f"{documentation_report.ingested} ingested, "
            f"{documentation_report.stale} stale, "
            f"{documentation_report.missing} missing)",
        )
    )
    if doc_timed_out:
        # An incomplete scan never counts as ready or as a transient network
        # warning: verification did not finish, so it is an unresolved issue.
        issues_found.append(
            f"Documentation preflight timed out after {preflight_timeout:g}s before every "
            "document was checked. Rerun with 'verdict doctor --preflight-timeout 0' "
            "(unbounded) or a larger value."
        )
        issues_found.extend(documentation_report.errors)
    elif not documentation_report.passed:
        if network_only_doc_failure:
            # A rate-limited/unreachable third-party GitHub source with no
            # local documentation gap is a transient network condition, not
            # a real problem with this host's routing setup.
            warnings_found.extend(
                ["authoritative documentation preflight unreachable", *documentation_report.errors]
            )
        else:
            from verdict.setup_host import docs_refresh_command

            issues_found.extend(
                [
                    "authoritative documentation preflight did not pass; "
                    f"repair: {docs_refresh_command()}",
                    *documentation_report.errors,
                ]
            )
    elif fix and documentation_report.ingested:
        fixed_issues.append("authoritative documentation preflight repaired")

    # Memory bridge (~/.verdict/memory.db, ./.mcp.json) and shared memory.
    from verdict.memory_bridge import run_doctor_diagnostics

    memory_report = run_doctor_diagnostics(home_dir=Path.home(), cwd=Path.cwd(), fix=fix)
    memory_issues = [str(item) for item in memory_report.get("issues", [])]
    memory_repaired = [str(item) for item in memory_report.get("repaired", [])]
    fixed_issues.extend(memory_repaired)
    # Exit status reflects the state AFTER --fix: drop findings that --fix repaired.
    repaired_by = {
        "missing_memory_db": "created_verdict_dir",
        "missing_memory_db_file": "initialized_memory_db",
        "missing_mcp_config": "created_mcp_config",
    }
    issues_found.extend(
        issue for issue in memory_issues if repaired_by.get(issue) not in memory_repaired
    )
    warnings_found.extend(
        str(warning)
        for warning in memory_report.get("warnings", [])
        if repaired_by.get(str(warning)) not in memory_repaired
    )
    shared_memory = memory_report.get("shared_memory") or {}

    # BOD-80 AC 9: when a provider IS configured, run diagnose_shared_memory
    # with the real health data so unreachable / unwritable / schema_incompatible
    # surface in the doctor output with named reasons.
    if isinstance(shared_memory, dict) and shared_memory.get("configured"):
        from verdict.runtime_certification import diagnose_shared_memory

        sm_diagnosis = diagnose_shared_memory(health_fn=lambda: shared_memory)
        shared_memory["diagnosis_state"] = sm_diagnosis.state.value
        shared_memory["diagnosis_reason"] = sm_diagnosis.reason
        if sm_diagnosis.state.value == "degraded":
            warnings_found.append(f"shared memory degraded: {sm_diagnosis.reason}")

    diag.shared_memory = shared_memory
    if isinstance(shared_memory, dict):
        # Prefer the diagnosis state when available (more specific than discovery state).
        display_state = str(
            shared_memory.get("diagnosis_state", shared_memory.get("state", "unknown"))
        )
        display_detail = shared_memory.get("diagnosis_reason") or str(
            shared_memory.get("endpoint") or shared_memory.get("provider_id") or ""
        )
        sections.append(("Shared memory", display_state, str(display_detail)))

    # 1. Config Check
    config_dir = os.path.join(
        os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "verdict"
    )
    config_path = os.path.join(config_dir, "verdict.yaml")
    config = None

    if not os.path.exists(config_path):
        issues_found.append("Configuration file (verdict.yaml) is missing.")
    else:
        try:
            with open(config_path) as f:
                config = yaml.safe_load(f) or {}
        except Exception as exc:
            issues_found.append(f"Configuration file is corrupted/invalid YAML: {exc}")

    if config is not None and not isinstance(config, dict):
        issues_found.append("Configuration file verdict.yaml must be a YAML mapping.")
        config = None
    diag.config_loaded = bool(config)

    if config is not None:
        primary_model = config.get("primary_model")
        if not primary_model:
            issues_found.append("No primary model configured in verdict.yaml.")
        else:
            from verdict.classifier import classify

            tier = classify(primary_model)
            sections.append(("Configured Primary Model", "ok", f"{primary_model} (Tier-{tier})"))

        providers = config.get("providers", {})
        if not isinstance(providers, dict):
            issues_found.append("'providers' section in verdict.yaml is malformed.")
        else:
            # Check for secrets inside the config file
            for name, p_cfg in providers.items():
                if not isinstance(p_cfg, dict):
                    continue
                base_url = p_cfg.get("base_url", "")
                if "sk-" in base_url or "api_key" in base_url.lower():
                    issues_found.append(
                        f"Literal API key detected inside the host URL for provider '{name}'."
                    )

            # Check duplicate URLs in config
            urls: dict[str, str] = {}
            for name, p_cfg in providers.items():
                if isinstance(p_cfg, dict) and p_cfg.get("base_url"):
                    url = p_cfg["base_url"].rstrip("/")
                    if url in urls:
                        issues_found.append(
                            f"Duplicate host URL configured in verdict.yaml: provider '{name}' and '{urls[url]}' have identical hosts."
                        )
                    else:
                        urls[url] = name

    # 1b. Config schema version check (T023)
    if config is not None and "schema_version" not in config:
        if fix:
            config["schema_version"] = 1
            try:
                with open(config_path, "w") as f:
                    yaml.safe_dump(config, f, default_flow_style=False)
                fixed_issues.append("Config written by an older Verdict version")
            except Exception as exc:
                issues_found.append(f"Failed to migrate config schema_version: {exc}")
        else:
            issues_found.append(
                "Config written by an older Verdict version. Run 'verdict doctor --fix' to migrate."
            )

    # 1c. Config filename check (T016)
    legacy_config_path = os.path.join(config_dir, "config.yaml")
    if os.path.exists(legacy_config_path):
        if os.path.exists(config_path):
            issues_found.append(
                f"Both {legacy_config_path} and {config_path} exist. "
                "Remove the unused one to avoid confusion."
            )
        else:
            if fix:
                try:
                    os.rename(legacy_config_path, config_path)
                    sections.append(("Renamed", "ok", f"{legacy_config_path} -> {config_path}"))
                    fixed_issues.append("Config file is named 'config.yaml'")
                except Exception as exc:
                    issues_found.append(f"Failed to rename config.yaml: {exc}")
            else:
                issues_found.append(
                    "Config file is named 'config.yaml' but must be 'verdict.yaml'. "
                    f"Run: mv {legacy_config_path} {config_path}"
                )

    # 1d. Gateway reachability check (T015)
    gateway_url = os.getenv("OMNIROUTE_BASE_URL") or (config.get("gateway_url") if config else None)
    if not gateway_url and fix and config is not None:
        # Old-style configs (written before setup persisted gateway_url) have
        # no gateway at all. --fix repairs this only when exactly one healthy
        # local gateway answers the health protocol; an ambiguous or absent
        # gateway is left as an issue for the operator to choose.
        gateway_url = _doctor_fix_gateway(config, config_path, sections, fixed_issues)
    if not gateway_url:
        issues_found.append(
            "No gateway URL configured. Run 'verdict detect' or set OMNIROUTE_BASE_URL."
        )
    else:
        failure = gateway_health_failure(
            gateway_url,
            timeout=doctor_probe_timeout(
                DOCTOR_HEALTH_TIMEOUT_ENV, DEFAULT_DOCTOR_HEALTH_TIMEOUT_S
            ),
        )
        if failure is not None:
            issues_found.append(
                f"Gateway unreachable at {gateway_url} ({failure}). "
                "Run 'verdict detect' to find a running gateway."
            )

    # 1d-ii. Gateway lifecycle state (report only; nothing is started here).
    _doctor_gateway_lifecycle(diag)
    _doctor_advisory_rankings(diag)
    _doctor_billing_catalog_drift(diag)
    _doctor_billing_overlay_conflicts(diag)
    _doctor_planner_supply(diag)
    _doctor_opencode_version(diag)
    # 1d-iii. Verdict's key is DB-backed, never the gateway's env key.
    if gateway_url:
        _doctor_gateway_key(diag, gateway_url)
    # 1d-iv. The management token serve resolves (environment, then the credential store).
    _doctor_management_token(diag, gateway_url)

    # 1e. Env var format checks (T017)
    omniroute_base_url_env = os.getenv("OMNIROUTE_BASE_URL")
    if omniroute_base_url_env and not re.match(
        r"^https?://[^/]+(:[0-9]+)?$", omniroute_base_url_env
    ):
        issues_found.append(
            f"OMNIROUTE_BASE_URL has invalid format: '{omniroute_base_url_env}'. "
            "Expected http://host:port (no trailing slash)."
        )

    openai_api_key_env = os.getenv("OPENAI_API_KEY")
    if openai_api_key_env and not openai_api_key_env.startswith("sk-"):
        issues_found.append("OPENAI_API_KEY appears invalid (expected prefix 'sk-').")

    # 1f. Env var reference note (T024)
    sections.append(
        (
            "Environment reference",
            "section",
            "See .env.example in the repository root for the full environment variable reference.",
        )
    )

    # 2. OmniRoute nodes check
    existing_nodes = _omniroute_api_req("GET", "/api/provider-nodes")
    if existing_nodes is None:
        sections.append(
            (
                "OmniRoute nodes",
                "section",
                "OmniRoute server is not currently running/reachable to check nodes.",
            )
        )
    else:
        items = []
        if isinstance(existing_nodes, list):
            items = existing_nodes
        elif isinstance(existing_nodes, dict) and "items" in existing_nodes:
            items = existing_nodes["items"]

        sections.append(
            ("Connected to OmniRoute", "ok", f"Found {len(items)} configured node endpoints")
        )

        # Check duplicate nodes in OmniRoute
        node_urls: dict[str, str] = {}
        duplicates = []
        for node in items:
            if not isinstance(node, dict):
                continue
            bd_url = node.get("baseUrl")
            node_id = node.get("id")
            if bd_url and node_id:
                clean_url = bd_url.rstrip("/")
                if clean_url in node_urls:
                    duplicates.append(
                        (node_id, node.get("name") or node_id, bd_url, node_urls[clean_url])
                    )
                else:
                    node_urls[clean_url] = node_id

        if duplicates:
            sections.append(("Duplicate nodes detected", "section", ""))
            for node_id, name, _url, original_id in duplicates:
                sections.append(
                    (
                        f"Duplicate node {name}",
                        "warn",
                        f"({node_id}) is a duplicate of ({original_id})",
                    )
                )
                issues_found.append(f"Duplicate node '{name}' in OmniRoute configuration.")

            if interactive:
                try:
                    if (
                        Prompt.ask(
                            "\nWould you like to resolve and delete the duplicate provider nodes?",
                            default="y",
                        )
                        .lower()
                        .startswith("y")
                    ):
                        for node_id, name, _url, _ in duplicates:
                            res = _omniroute_api_req("DELETE", f"/api/provider-nodes/{node_id}")
                            if res is not None:
                                sections.append(
                                    ("Removed", "ok", f"Removed duplicate node: {name}")
                                )
                                fixed_issues.append(f"Removed duplicate node {node_id}")
                            else:
                                sections.append(("Removal failed", "failed", f"Node {node_id}"))
                except (KeyboardInterrupt, EOFError):
                    pass

        # Check node reachability
        for node in items:
            if not isinstance(node, dict):
                continue
            url = node.get("baseUrl")
            name = node.get("name") or node.get("id")
            if url:
                import socket
                from urllib.parse import urlparse

                try:
                    parsed = urlparse(url)
                    host = parsed.hostname or "127.0.0.1"
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
                    with socket.create_connection((host, port), timeout=1.0):
                        pass
                except Exception:
                    issues_found.append(
                        f"Configured provider node '{name}' ({url}) is unreachable/offline."
                    )

    _doctor_acceptance(diag)
    # Credentials check
    sections.append(("Credentials", "header", ""))
    from verdict.credentials_registry import CREDENTIALS
    from verdict.credentials_store import CredentialsStore, get_credential_source

    try:
        store = CredentialsStore()
        missing_required = []
        for cred in CREDENTIALS:
            source, masked = get_credential_source(cred.env_name, store)
            if source == "missing" and not cred.optional:
                missing_required.append(cred)
                issues_found.append(
                    f"Required credential {cred.env_name} is not set. "
                    f"Set with: verdict credentials set {cred.env_name}"
                )
            elif source == "missing":
                sections.append((cred.env_name, "optional", "not set"))
            else:
                sections.append((cred.env_name, source, masked))

        if not missing_required:
            sections.append(("Required credentials", "ok", "all set"))
    except Exception as e:
        issues_found.append(f"Credential check failed: {e}")

    sections.append(census_runtime_section())

    sections.append(("Installed services", "header", ""))
    for row in (
        *installed_service_rows(),
        *service_code_path_rows(),
        *installed_runtime_rows(),
        *installed_main_lock_rows(),
    ):
        status = first_run_status(row, configured=diag.config_loaded)
        sections.append((row["label"], status, row["detail"]))
        if status in BLOCKING_ROW_STATES:
            issues_found.append(row["detail"])
        if status == "failed" and row.get("repair_path"):
            diag.repairs.append(
                {"kind": REMOVE_INDEX_LOCK, "finding": row["detail"], "path": row["repair_path"]}
            )

    sections.append(("Host prerequisites", "header", ""))
    for row in host_prerequisite_rows():
        status = first_run_status(row, configured=diag.config_loaded)
        sections.append((row["label"], status, row["detail"]))
        if status in BLOCKING_ROW_STATES:
            issues_found.append(row["detail"])

    # Informational: a host without a GitHub login still runs every other Verdict command,
    # so this row never adds an issue or warning and never changes the exit status.
    github_row = github_delivery_row()
    sections.append((github_row["label"], github_row["status"], github_row["detail"]))

    return diag


GITHUB_DELIVERY_LABEL = "github_delivery"
_GH_TIMEOUT_SECONDS = 20.0
_GH_TIMED_OUT_RC = 124
#: ``gh repo view --json viewerPermission`` values that can push and open a pull request.
_GH_WRITE_PERMISSIONS = frozenset({"ADMIN", "MAINTAIN", "WRITE"})
_GH_KNOWN_PERMISSIONS = _GH_WRITE_PERMISSIONS | {"TRIAGE", "READ", "NONE"}
#: The host ``_GITHUB_REMOTE`` parses. Every ``gh`` call below names it, so ``GH_HOST`` (or a
#: login problem on some other host) cannot redirect the check to a different repository.
_GITHUB_HOST = "github.com"
_GITHUB_REMOTE = re.compile(
    r"(?:(?:git@)?github\.com:|(?:https|ssh)://(?:[^/@\s]+@)?github\.com/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?\s*$"
)


def _run_gh_command(argv: Any, cwd: Path | None = None) -> Any:
    """Run one bounded ``gh``/``git`` command (the seam tests replace)."""
    from verdict.orchestration.deliver_publish import run_command

    return run_command(argv, cwd, timeout=_GH_TIMEOUT_SECONDS)


def github_delivery_row(
    runner: Callable[[Any, Path | None], Any] | None = None, *, cwd: Path | None = None
) -> dict[str, str]:
    """Doctor row ``github_delivery``: can the ``gh`` login push to this repository
    and open pull requests on it (needed by ``verdict deliver``)?

    The text is built here from fixed phrases, the owner/repo parsed from the remote and a
    permission name from a fixed list. Output of ``gh`` is never copied into the row, so a
    token cannot reach it.
    """
    from verdict.security import redact_text

    run = runner or _run_gh_command

    def row(status: str, detail: str) -> dict[str, str]:
        return {"label": GITHUB_DELIVERY_LABEL, "status": status, "detail": redact_text(detail)}

    version = run(["gh", "--version"], cwd)
    if version.returncode != 0:
        return row(
            "warn",
            "gh is not installed; verdict deliver cannot open pull requests. "
            "Install the GitHub CLI (https://cli.github.com), then run: gh auth login",
        )
    remote = run(["git", "remote", "get-url", "origin"], cwd)
    match = _GITHUB_REMOTE.match((remote.stdout or "").strip()) if remote.returncode == 0 else None
    if match is None:
        return row(
            "note",
            "gh is installed; no GitHub origin remote here, so push access was not checked. "
            "Run verdict doctor from a GitHub checkout",
        )
    slug = f"{match.group('owner')}/{match.group('repo')}"
    auth = run(["gh", "auth", "status", "--hostname", _GITHUB_HOST], cwd)
    if auth.returncode != 0:
        return row("warn", f"gh is not logged in; run: gh auth login (needed for {slug})")
    view = run(
        [
            "gh",
            "repo",
            "view",
            f"https://{_GITHUB_HOST}/{slug}",
            "--json",
            "viewerPermission",
            "--jq",
            ".viewerPermission",
        ],
        cwd,
    )
    if view.returncode != 0:
        reason = "timed out" if view.returncode == _GH_TIMED_OUT_RC else "request failed"
        return row(
            "warn",
            f"gh is logged in but access to {slug} could not be checked ({reason}); "
            "check the repository name and your network, then run: gh auth status",
        )
    permission = (view.stdout or "").strip().upper()
    if permission in _GH_WRITE_PERMISSIONS:
        return row(
            "ok",
            f"gh login can push to and open pull requests on {slug} ({permission.lower()} access)",
        )
    if permission in _GH_KNOWN_PERMISSIONS:
        return row(
            "warn",
            f"gh login has {permission.lower()} access to {slug}, which cannot push or open pull "
            "requests; ask for write access or log in as an account that has it: gh auth login",
        )
    return row(
        "warn",
        f"gh is logged in but its permission on {slug} was not recognised; run: gh auth status",
    )


#: Doctor row state for a part that was never set up (distinct from failed, never ok).
NOT_CONFIGURED = "not-configured"
#: Row states that keep ``verdict doctor`` exiting non-zero.
BLOCKING_ROW_STATES = frozenset({"failed", NOT_CONFIGURED})
#: Details that say a part is absent, not broken. Anything else stays failed.
_ABSENT_DETAIL = re.compile(
    r"\bis missing\b|\bis not installed\b|\bdoes not exist\b|\bnever synced\b|^not on PATH;"
)
FIRST_RUN_LINE = "Verdict is installed but not set up yet. Start with: verdict setup"


def first_run_status(row: Mapping[str, str], *, configured: bool) -> str:
    """``not-configured`` for a failed row that only reports an absent part before setup.

    Applies only while ``verdict.yaml`` is absent (setup never ran). A part that
    exists but is broken, or any row after setup, keeps its own status.
    """
    status = row["status"]
    if configured or status != "failed":
        return status
    detail = row.get("detail", "")
    if _ABSENT_DETAIL.search(detail):
        return NOT_CONFIGURED
    if row.get("label") == "Identify passive report" and "missing or unreadable" in detail:
        from verdict.identify_service import latest_report_path

        # Unreadable is a real failure; only an absent report is "not set up".
        return status if latest_report_path().exists() else NOT_CONFIGURED
    return status


def installed_service_rows(
    *,
    now: datetime | None = None,
    timer_state: Callable[[str], dict[str, Any]] | None = None,
    prime_installed: Callable[[], bool] | None = None,
) -> list[dict[str, str]]:
    """Doctor rows for each background systemd unit and the health cache.

    Prime Agent is optional: a missing prime-sync timer on a host without the
    Prime binary is ``not-installed`` (never ok, never an issue).

    A missing or inactive timer, an ``is-failed`` unit, or a health cache
    that is too stale or empty to be useful are all reported with ``status:
    "failed"`` and named by unit/file so the drill
    (``systemctl --user stop verdict-identify.timer; verdict doctor``)
    exits non-zero and names the unit. ``now`` and ``timer_state`` are
    injectable for tests; without injection this reads the host's real systemd
    user units (never available on a CI runner).
    """
    from verdict.identify_service import SCREEN_TIMER, TIMER, report_row
    from verdict.identify_service import timer_state as identify_timer_state
    from verdict.prove_at_rest_service import timer_state as _real_timer_state

    injected_timer_state = timer_state
    timer_state = timer_state or _real_timer_state
    rows: list[dict[str, str]] = []
    for unit, label in (
        (TIMER, "Identify timer"),
        (SCREEN_TIMER, "Identify screen timer"),
        ("verdict-prime-sync.timer", "Prime-sync timer"),
    ):
        state = (
            (injected_timer_state or identify_timer_state)(unit)
            if unit in {TIMER, SCREEN_TIMER}
            else timer_state(unit)
        )
        failed = state.get("state") != "active" or state.get("result") not in {
            None,
            "unknown",
            "success",
        }
        facts = f"{unit} is {state.get('state', 'unknown')}"
        if unit in {TIMER, SCREEN_TIMER}:
            command = (
                "identify --passive --json --save-report --refresh-health-cache"
                if unit == TIMER
                else "identify --screen"
            )
            facts += f"; command verdict {command}"
            facts += (
                f"; last attempt {state.get('last_trigger', 'unknown')}; "
                f"last completion {state.get('last_completion', 'unknown')}; "
                f"result {state.get('result', 'unknown')}; next run {state.get('next_run', 'unknown')}"
            )
            if failed:
                facts += "; repair: verdict identify install-service"
        elif state.get("state") == "missing" and not _prime_present(prime_installed):
            from verdict.setup_host import NOT_INSTALLED, PRIME_OPTIONAL_DETAIL

            rows.append({"label": label, "status": NOT_INSTALLED, "detail": PRIME_OPTIONAL_DETAIL})
            continue
        elif failed:
            facts += _prime_sync_timer_repair(str(state.get("state", "unknown")))
        rows.append({"label": label, "status": "failed" if failed else "ok", "detail": facts})
    rows.append(_acceptance_timer_row(timer_state))
    rows.append(_docs_refresh_timer_row(injected_timer_state))
    rows.append(_pr_watcher_timer_row(injected_timer_state))
    rows.append(_context_lift_timer_row(injected_timer_state))
    rows.append(_admit_snapshot_timer_row(injected_timer_state))
    rows.append(_admit_snapshot_freshness_row(now=now))
    rows.append(_discovery_refresh_timer_row(injected_timer_state))
    rows.append(_discovery_refresh_freshness_row(now=now))
    rows.append(report_row(now=now))
    rows.append(omniroute_webhook_row(now=now))

    from verdict.metadata import default_store_path, load_store
    from verdict.metadata_service import TIMER as METADATA_TIMER
    from verdict.metadata_service import timer_state as metadata_timer_state

    metadata_state = (
        injected_timer_state(METADATA_TIMER)
        if injected_timer_state is not None
        else metadata_timer_state(METADATA_TIMER)
    )
    if metadata_state.get("state") == "missing" and metadata_state.get("installed") is False:
        rows.append(
            {
                "label": "Metadata refresh timer",
                "status": "warning",
                "detail": f"{METADATA_TIMER} is not installed; explicit opt-in (verdict setup "
                "--apply installs it too); repair: verdict metadata install-service",
            }
        )
        rows.append(health_cache_row(now=now))
        rows.append(arena_snapshot_row(now=now))
        return rows
    checked_at = now or datetime.now(timezone.utc)
    metadata_issues: list[str] = []
    if metadata_state.get("state") in {"missing", "failed", "inactive"}:
        metadata_issues.append(f"{METADATA_TIMER} is {metadata_state.get('state')}")
    last_trigger = metadata_state.get("last_trigger")
    if not last_trigger:
        metadata_issues.append("timer has never triggered a refresh")
    else:
        try:
            triggered = _parse_systemd_time(str(last_trigger))
            if checked_at - triggered > timedelta(hours=12):
                metadata_issues.append("last timer trigger is older than 12 hours")
        except (TypeError, ValueError):
            metadata_issues.append("last timer trigger time is unreadable")
    last_completion = metadata_state.get("last_completion")
    if not last_completion:
        metadata_issues.append("service has never completed a refresh")
    else:
        try:
            completed = _parse_systemd_time(str(last_completion))
            completion_age = checked_at - completed
            if completion_age < timedelta(0):
                metadata_issues.append("last service completion time is in the future")
            elif completion_age > timedelta(hours=12):
                metadata_issues.append("last service completion is older than 12 hours")
        except (TypeError, ValueError):
            metadata_issues.append("last service completion time is unreadable")
    service_result = metadata_state.get("result")
    if metadata_state.get("failed") or service_result != "success":
        metadata_issues.append(f"last service result is {service_result or 'unknown'}")
    source_ages: list[str] = []
    try:
        snapshot = load_store(default_store_path())
        if not snapshot.sources:
            metadata_issues.append("metadata snapshot has no source status")
        for source, status in sorted(snapshot.sources.items()):
            if status.status == "skipped":
                source_ages.append(f"{source}=skipped")
                continue
            if status.status == "error":
                metadata_issues.append(f"source {source} failed")
                source_ages.append(f"{source}=error")
                continue
            stamp = status.fetched_at
            if not stamp:
                metadata_issues.append(f"source {source} has no fetch time")
                source_ages.append(f"{source}=unknown age")
                continue
            try:
                if not isinstance(stamp, str):
                    raise ValueError("timestamp is not text")
                fetched = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if fetched.tzinfo is None:
                    raise ValueError("timestamp has no timezone")
                age_seconds = (checked_at - fetched).total_seconds()
                if age_seconds < 0:
                    metadata_issues.append(f"source {source} fetch time is in the future")
                    source_ages.append(f"{source}=future")
                    continue
                age = int(age_seconds)
            except (TypeError, ValueError, OverflowError):
                metadata_issues.append(f"source {source} has an unreadable fetch time")
                source_ages.append(f"{source}=unknown age")
                continue
            source_ages.append(f"{source}={age}s")
            if age > 12 * 60 * 60:
                metadata_issues.append(f"source {source} is older than 12 hours")
    except (OSError, ValueError):
        metadata_issues.append(f"metadata snapshot missing or unreadable at {default_store_path()}")
    if metadata_issues:
        # Units first: a missing or stopped timer is reinstalled; anything else
        # (a failed or stale refresh, a bad snapshot) is a refresh to re-run.
        metadata_issues.append(
            "repair: verdict metadata install-service"
            if metadata_state.get("state") in {"missing", "inactive"}
            else "repair: verdict metadata refresh"
        )
    rows.append(
        {
            "label": "Metadata refresh timer",
            "status": "failed" if metadata_issues else "ok",
            "detail": "; ".join(metadata_issues)
            if metadata_issues
            else f"{METADATA_TIMER} active; " + ", ".join(source_ages),
        }
    )

    rows.append(health_cache_row(now=now))
    rows.append(arena_snapshot_row(now=now))
    return rows


def _prime_present(probe: Callable[[], bool] | None) -> bool:
    if probe is not None:
        return probe()
    from verdict.harness_prime import binary_installed

    return binary_installed()


def _prime_sync_timer_repair(state: str) -> str:
    """The prime-sync timer repair: install it, enable it, or re-run the sync.

    Missing: ``verdict harness prime install-service`` renders the units from the
    installed package, so the repair needs no checkout. Inactive: enable.
    Failed: re-run the sync.
    """
    unit = "verdict-prime-sync.timer"
    if state == "missing":
        return "; repair: verdict harness prime install-service"
    if state == "inactive":
        return f"; repair: systemctl --user enable --now {unit}"
    return (
        "; repair: verdict harness prime sync-models; "
        "logs: journalctl --user -u verdict-prime-sync.service"
    )


def _acceptance_timer_row(timer_state: Callable[[str], dict[str, Any]]) -> dict[str, str]:
    """The hourly acceptance timer is installed and active (BOD-219)."""
    from verdict.acceptance_service import TIMER as ACCEPTANCE_TIMER

    state = str(timer_state(ACCEPTANCE_TIMER).get("state", "unknown"))
    if state == "active":
        return {
            "label": "Acceptance timer",
            "status": "ok",
            "detail": f"{ACCEPTANCE_TIMER} is active",
        }
    return {
        "label": "Acceptance timer",
        "status": "failed",
        "detail": f"{ACCEPTANCE_TIMER} is {state}; repair: verdict acceptance install-service",
    }


def _docs_refresh_timer_row(timer_state: Callable[[str], dict[str, Any]] | None) -> dict[str, str]:
    """The six-hourly documentation refresh timer is active and its last run succeeded."""
    from verdict import docs_refresh_service
    from verdict.setup_host import DOCS_REFRESH, docs_refresh_command, setup_repair

    unit = docs_refresh_service.TIMER
    state = (timer_state or docs_refresh_service.timer_state)(unit)
    name, result = str(state.get("state", "unknown")), str(state.get("result", "unknown"))
    detail = f"{unit} is {name}; last result {result}"
    label = "Documentation refresh timer"
    if name == "active" and result == "success":
        return {"label": label, "status": "ok", "detail": detail}
    if name == "missing":
        detail += f"; repair: {setup_repair(DOCS_REFRESH)}"
    elif name == "inactive":
        detail += f"; repair: systemctl --user enable --now {unit}"
    else:
        detail += (
            f"; repair: {docs_refresh_command()}; "
            f"logs: journalctl --user -u {docs_refresh_service.SERVICE}"
        )
    return {"label": label, "status": "failed", "detail": detail}


def _pr_watcher_timer_row(
    timer_state: Callable[[str], dict[str, Any]] | None = None,
    systemctl_show_props: Callable[[str], dict[str, str]] | None = None,
) -> dict[str, str]:
    """The 5-minute PR watcher timer is active and its last run succeeded."""
    from verdict import pr_watcher_service
    from verdict.setup_host import PR_WATCHER, setup_repair

    unit = pr_watcher_service.TIMER
    state = (timer_state or pr_watcher_service.timer_state)(unit)
    name, result = str(state.get("state", "unknown")), str(state.get("result", "unknown"))
    detail = f"{unit} is {name}; last result {result}"
    label = "PR watcher timer"

    if name == "missing":
        from verdict.setup_host import _pr_watch_config_path

        config = _pr_watch_config_path()
        detail += f"; repair: {setup_repair(PR_WATCHER)}"
        if not config.exists():
            # The watcher is opt-in: setup installs the timer only once
            # pr-watch.env names repositories (spec.md:97), so a host that
            # never opted in is not configured rather than broken.
            return {
                "label": label,
                "status": "warning",
                "detail": f"{unit} is missing; not configured: write VERDICT_PR_WATCH_REPOS "
                f"to {config} to opt in; repair: {setup_repair(PR_WATCHER)}",
            }
        return {"label": label, "status": "failed", "detail": detail}

    # Unit exists; parse systemctl properties
    show_props = systemctl_show_props or _systemctl_show_props
    props = show_props(pr_watcher_service.SERVICE)

    # Parse ExecStart in modern systemd format: { path=... ; argv[]=... ; ... }
    exec_start = str(props.get("ExecStart", ""))
    interpreter = _parse_execstart_interpreter(exec_start) or "unknown"

    # Parse argv[] for --repo arguments
    repos = _parse_repos_from_argv(exec_start)

    checkout = str(props.get("WorkingDirectory", ""))

    # Compute state dir: git common dir + /verdict-prime/pr-watcher, or --state-dir arg
    state_dir = _compute_pr_watcher_state_dir(checkout, exec_start, show_props)

    detail += f"; interpreter={interpreter}; checkout={checkout}; repos={','.join(repos) or 'none'}; state dir={state_dir}"

    if name == "active" and result == "success":
        return {"label": label, "status": "ok", "detail": detail}
    if name == "inactive":
        detail += f"; repair: systemctl --user enable --now {unit}"
    else:
        detail += (
            "; repair: verdict pr-watch --json; "
            f"logs: journalctl --user -u {pr_watcher_service.SERVICE}"
        )
    return {"label": label, "status": "failed", "detail": detail}


def _context_lift_last_bench_result(home: Path | None = None) -> dict[str, Any] | None:
    """Read the most-recent context-lift bench receipt from disk, None on any error.

    Returns None when the file is missing, unreadable, or its contents are not a
    JSON object — a list, string or number is never a valid receipt and must not
    reach the timer-row check (which calls .get() on the result).
    """
    import json as _json

    from verdict.paths import verdict_home as _verdict_home

    path = (home or _verdict_home()) / "context-lift" / "latest.json"
    try:
        data = _json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _receipt_is_from_invocation(bench: dict[str, Any], state: dict[str, Any]) -> bool:
    """Return True when the receipt was written by the unit run that failed.

    The bench records systemd's ``$INVOCATION_ID`` in its receipt and the unit
    reports the same value as ``InvocationID`` (systemd.exec(5)).  A blocked
    receipt from an earlier run, or one written later by a manual or ``--dry-run``
    bench that overwrote ``latest.json``, has no matching ID, so it cannot turn a
    crash or a usage-error exit into a warning.  A time window could not tell
    these apart.

    Returns False when either ID is absent, empty or not a string (systemd older
    than v232 reports none).
    """
    receipt_id = bench.get("invocation_id")
    unit_id = state.get("invocation_id")
    if not isinstance(receipt_id, str) or not isinstance(unit_id, str):
        return False
    receipt_id, unit_id = receipt_id.strip().lower(), unit_id.strip().lower()
    return bool(receipt_id) and receipt_id == unit_id


def _context_lift_timer_row(
    timer_state: Callable[[str], dict[str, Any]] | None = None,
    bench_result: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, str]:
    """The daily context-lift bench timer is active and its last run succeeded.

    When the service exited non-zero because all routes were blocked, the row
    reports a warning (not a failure) and names the block reason so the operator
    knows why no free routes are available without an install being unhealthy.

    A warning is only issued when ALL of these hold:
    - The service's ExecMainStatus is "2" (the intentional blocked-exit code).
    - The receipt was written by that same unit run: its invocation_id equals the
      service's InvocationID.
    - The timer itself is active, so the bench will run again.  The service can
      have failed while the timer was stopped or failed.
    """
    from verdict import context_lift_service
    from verdict.setup_host import CONTEXT_LIFT, setup_repair

    unit = context_lift_service.TIMER
    state = (timer_state or context_lift_service.timer_state)(unit)
    name, result = str(state.get("state", "unknown")), str(state.get("result", "unknown"))
    detail = f"{unit} is {name}; last result {result}"
    label = "Context-lift bench timer"

    if name == "active" and result in {"success", "unknown"}:
        return {"label": label, "status": "ok", "detail": detail}
    if name == "failed" and result == "exit-code":
        # Distinguish a blocked bench (no free routes, expected) from a crash.
        # Require ExecMainStatus=2 (intentional exit), a receipt written by this
        # very unit run (matching invocation ID), and a timer that is still active.
        bench = (bench_result or _context_lift_last_bench_result)()
        if (
            isinstance(bench, dict)
            and bench.get("conclusion") == "blocked"
            and str(state.get("exec_main_status", "")) == "2"
            and _receipt_is_from_invocation(bench, state)
            and state.get("timer_active_state") == "active"
        ):
            br = str(bench.get("block_reason") or "no eligible routes")
            detail += f"; blocked: {br}"
            return {"label": label, "status": "warning", "detail": detail}
    if name == "missing":
        detail += f"; repair: {setup_repair(CONTEXT_LIFT)}"
        return {"label": label, "status": "failed", "detail": detail}
    if name == "inactive":
        detail += f"; repair: systemctl --user enable --now {unit}"
    else:
        detail += (
            "; repair: verdict bench context-lift --json; "
            f"logs: journalctl --user -u {context_lift_service.SERVICE}"
        )
    return {"label": label, "status": "failed", "detail": detail}


def _admit_snapshot_timer_row(
    timer_state: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, str]:
    """The 5-minute admission snapshot keeper timer is active and its last run succeeded."""
    from verdict import admit_snapshot_service
    from verdict.setup_host import ADMIT_SNAPSHOT, setup_repair

    unit = admit_snapshot_service.TIMER
    state = (timer_state or admit_snapshot_service.timer_state)(unit)
    name, result = str(state.get("state", "unknown")), str(state.get("result", "unknown"))
    detail = f"{unit} is {name}; last result {result}"
    label = "Admit-snapshot keeper timer"

    if name == "active" and result in {"success", "unknown"}:
        return {"label": label, "status": "ok", "detail": detail}
    if name == "missing":
        detail += f"; repair: {setup_repair(ADMIT_SNAPSHOT)}"
        return {"label": label, "status": "failed", "detail": detail}
    if name == "inactive":
        detail += f"; repair: systemctl --user enable --now {unit}"
    else:
        detail += (
            "; repair: verdict admission refresh; "
            f"logs: journalctl --user -u {admit_snapshot_service.SERVICE}"
        )
    return {"label": label, "status": "failed", "detail": detail}


def _admit_snapshot_freshness_row(
    *, now: datetime | None = None, path: Path | None = None
) -> dict[str, str]:
    """Age of ``admit-last-good.json``; warns when missing or older than 15 minutes.

    Uses ``"warning"`` (not ``"failed"``) so it does not block doctor before the
    timer is first installed.
    """
    import json

    from verdict.free_tier_admit import (
        ADMIT_LAST_GOOD_MAX_AGE_SECONDS,
        default_admit_last_good_path,
    )
    from verdict.setup_host import ADMIT_SNAPSHOT, setup_repair

    label = "Admit-last-good freshness"
    repair = f"repair: {setup_repair(ADMIT_SNAPSHOT)}"
    store = path or default_admit_last_good_path()
    now_dt = now or datetime.now(timezone.utc)

    try:
        data = json.loads(store.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"label": label, "status": "warning", "detail": f"{store.name} is missing; {repair}"}
    except (OSError, ValueError):
        return {
            "label": label,
            "status": "warning",
            "detail": f"{store.name} is unreadable; {repair}",
        }

    # Find the newest fetched_at stamp across all origins and surfaces.
    newest: datetime | None = None
    if isinstance(data, dict):
        for origin_data in data.values():
            if not isinstance(origin_data, dict):
                continue
            for surface in origin_data.values():
                if not isinstance(surface, dict):
                    continue
                raw = surface.get("fetched_at")
                if not isinstance(raw, str):
                    continue
                try:
                    ts = datetime.fromisoformat(raw)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if newest is None or ts > newest:
                        newest = ts
                except (TypeError, ValueError):
                    continue

    if newest is None:
        return {
            "label": label,
            "status": "warning",
            "detail": f"{store.name} has no readable timestamps; {repair}",
        }

    age_s = (now_dt - newest).total_seconds()
    age_min = int(age_s // 60)
    threshold = ADMIT_LAST_GOOD_MAX_AGE_SECONDS
    if age_s < threshold:
        return {
            "label": label,
            "status": "ok",
            "detail": f"{store.name} age {age_min}m (threshold {int(threshold // 60)}m)",
        }
    return {
        "label": label,
        "status": "warning",
        "detail": (f"{store.name} is {age_min}m old (threshold {int(threshold // 60)}m); {repair}"),
    }


def _discovery_refresh_timer_row(
    timer_state: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, str]:
    """The 6-hour FREE-only discovery registry refresh timer is active."""
    from verdict import discovery_refresh_service
    from verdict.setup_host import DISCOVERY_REFRESH, setup_repair

    unit = discovery_refresh_service.TIMER
    state = (timer_state or discovery_refresh_service.timer_state)(unit)
    name, result = str(state.get("state", "unknown")), str(state.get("result", "unknown"))
    detail = f"{unit} is {name}; last result {result}"
    label = "Discovery registry refresh timer"

    if name == "active" and result in {"success", "unknown"}:
        return {"label": label, "status": "ok", "detail": detail}
    if name == "missing":
        detail += f"; repair: {setup_repair(DISCOVERY_REFRESH)}"
        return {"label": label, "status": "failed", "detail": detail}
    if name == "inactive":
        detail += f"; repair: systemctl --user enable --now {unit}"
    else:
        detail += (
            "; repair: verdict discovery refresh --free-only --force; "
            f"logs: journalctl --user -u {discovery_refresh_service.SERVICE}"
        )
    return {"label": label, "status": "failed", "detail": detail}


def _discovery_refresh_freshness_row(
    *, now: datetime | None = None, path: Path | None = None
) -> dict[str, str]:
    """Age of ``discovery/registry.json``; warns when missing or at/past TTL.

    Uses ``"warning"`` (not ``"failed"``) so it does not block doctor before
    the timer is first installed.
    """
    import json

    from verdict.discovery.registry import REGISTRY_TTL_S, registry_path
    from verdict.discovery_refresh_service import REGISTRY_FRESHNESS_WARN_S
    from verdict.setup_host import DISCOVERY_REFRESH, setup_repair

    label = "Discovery registry freshness"
    repair = f"repair: {setup_repair(DISCOVERY_REFRESH)}"
    store = path or registry_path()
    now_dt = now or datetime.now(timezone.utc)

    try:
        raw = store.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"label": label, "status": "warning", "detail": f"{store.name} is missing; {repair}"}
    except (OSError, UnicodeDecodeError):
        return {
            "label": label,
            "status": "warning",
            "detail": f"{store.name} is unreadable; {repair}",
        }

    try:
        data = json.loads(raw)
        written_at_str = data.get("written_at", "") if isinstance(data, dict) else ""
        written_at = datetime.fromisoformat(written_at_str)
        if written_at.tzinfo is None:
            written_at = written_at.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return {
            "label": label,
            "status": "warning",
            "detail": f"{store.name} has no readable written_at; {repair}",
        }

    age_s = (now_dt - written_at).total_seconds()
    age_h = age_s / 3600
    ttl_h = REGISTRY_TTL_S // 3600
    if age_s < REGISTRY_FRESHNESS_WARN_S:
        return {
            "label": label,
            "status": "ok",
            "detail": (
                f"{store.name} age {age_h:.1f}h (TTL {ttl_h}h); "
                f"{data.get('counts', {}).get('tool_ok', 0)} tool-ok entries"
                if isinstance(data, dict)
                else f"{store.name} age {age_h:.1f}h (TTL {ttl_h}h)"
            ),
        }
    return {
        "label": label,
        "status": "warning",
        "detail": (f"{store.name} is {age_h:.1f}h old (TTL {ttl_h}h); {repair}"),
    }


def _parse_repos_from_argv(exec_start: str) -> list[str]:
    """Extract --repo arguments from systemd ExecStart argv[] format."""
    import re

    # Match argv[]=... content
    argv_match = re.search(r"argv\[\]=([^;]+)", exec_start)
    if not argv_match:
        return []
    argv_text = argv_match.group(1)
    # Find all --repo "owner/repo" or --repo owner/repo patterns
    repos = re.findall(r'--repo\s+"?([^"\s]+)"?', argv_text)
    return repos


def _compute_pr_watcher_state_dir(
    checkout: str, exec_start: str, show_props: Callable[[str], dict[str, str]]
) -> str:
    """Compute the PR watcher state directory."""
    import subprocess
    from pathlib import Path

    # Check for --state-dir arg in exec_start
    state_dir_match = re.search(r'--state-dir\s+"?([^"\s]+)"?', exec_start)
    if state_dir_match:
        return state_dir_match.group(1)

    if not checkout:
        return "unknown"

    try:
        # Get git common dir
        result = subprocess.run(
            ["git", "-C", checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            git_common_dir = result.stdout.strip()
            return str(Path(git_common_dir) / "verdict-prime" / "pr-watcher")
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def host_prerequisite_rows() -> list[dict[str, str]]:
    """Doctor rows for ocr, the ``verdict serve`` unit and the Prime registry (BOD-219).

    Reads this host (PATH, systemd user units, ``GET /health`` on loopback only
    when the unit is active, ``~/.prime/agent/models.json``); never changes it.
    """
    from verdict.setup_host import HostEnvironment, doctor_rows

    return doctor_rows(HostEnvironment.from_host())


def _parse_systemd_time(value: str) -> datetime:
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        parsed = datetime.strptime(value, "%a %Y-%m-%d %H:%M:%S %Z").replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def health_cache_row(*, now: datetime | None = None) -> dict[str, str]:
    """Doctor row for ``health-cache.json`` staleness and emptiness.

    Failed when the cache is missing or unreadable, or when it has
    no fresh and no stale route (``fresh + stale == 0``). Evidence freshness
    follows the cache TTL, not the retired prober's five-minute cadence.

    ``now`` is injectable so tests can exercise staleness with a fake clock
    instead of racing the real one.
    """
    from datetime import datetime, timezone

    from verdict.identify_service import SERVICE, last_health_refresh
    from verdict.orchestration.health_cache import (
        EVIDENCE_SOURCE_TRAFFIC,
        EVIDENCE_SOURCE_WEBHOOK,
        STATE_FRESH,
        STATE_STALE,
        HealthCache,
        default_cache_path,
    )

    now = now if now is not None else datetime.now(timezone.utc)
    passive = (
        f"passive source: {SERVICE} (OmniRoute health matrix) last refreshed "
        f"{last_health_refresh(now=now)}; repair: systemctl --user start {SERVICE}"
    )
    path = default_cache_path()
    if not path.exists():
        return {
            "label": "Health cache",
            "status": "failed",
            "detail": f"{path} does not exist; no screening or passive evidence yet; {passive}",
        }
    try:
        cache = HealthCache(path)
    except Exception as exc:
        return {"label": "Health cache", "status": "failed", "detail": f"unreadable: {exc}"}
    usable = [
        entry
        for entry in cache.routes().values()
        if entry.state_at(now) in {STATE_FRESH, STATE_STALE}
    ]
    if not usable:
        return {
            "label": "Health cache",
            "status": "failed",
            "detail": f"{path} has no fresh or stale route; screening and passive traffic are "
            f"not producing usable evidence; {passive}",
        }
    fresh = sum(1 for entry in usable if entry.state_at(now) == STATE_FRESH)

    def by_source(source: str | None) -> str:
        entries = [entry for entry in usable if entry.evidence_source == source]
        if not entries:
            return "0"
        newest = max(entry.checked_at for entry in entries)
        return f"{len(entries)} (newest age {int((now - newest).total_seconds())}s)"

    return {
        "label": "Health cache",
        "status": "ok",
        "detail": f"{fresh} fresh, {len(usable) - fresh} stale route(s); "
        f"passive traffic {by_source(EVIDENCE_SOURCE_TRAFFIC)}; "
        f"webhook {by_source(EVIDENCE_SOURCE_WEBHOOK)}; probes {by_source(None)}",
    }


def omniroute_webhook_row(*, now: datetime | None = None) -> dict[str, str]:
    """Additive webhook evidence: a missing or blocked registration is a warning only.

    The OmniRoute health matrix is the required passive source; webhooks add
    per-request events when OmniRoute can deliver them.
    """
    from verdict.omniroute_webhook import webhook_status
    from verdict.orchestration.health_cache import USABLE_SECONDS

    now = now if now is not None else datetime.now(timezone.utc)
    status = webhook_status(now=now)
    repair = "repair: verdict identify register-webhook"
    if not status.get("configured"):
        registration = status.get("registration") or {}
        reason = (
            ": ".join(
                str(registration[key]) for key in ("status", "reason") if registration.get(key)
            )
            or "never attempted"
        )
        return {
            "label": "OmniRoute webhook",
            "status": "warning",
            "detail": f"not registered ({reason}); health matrix remains the passive source; "
            f"{repair}",
        }
    last_event = status.get("last_event_at")
    if not last_event:
        return {
            "label": "OmniRoute webhook",
            "status": "warning",
            "detail": f"registered at {status.get('url')}; no event received yet; {repair}",
        }
    age = int(
        (now - datetime.fromisoformat(str(last_event).replace("Z", "+00:00"))).total_seconds()
    )
    if not 0 <= age < USABLE_SECONDS:
        return {
            "label": "OmniRoute webhook",
            "status": "warning",
            "detail": f"registered at {status.get('url')}; last event age {age}s is outside "
            f"the usable window; {repair}",
        }
    return {
        "label": "OmniRoute webhook",
        "status": "ok",
        "detail": f"registered at {status.get('url')}; last event age {age}s; "
        f"events {status.get('events_total', 0)}",
    }


def arena_snapshot_row(*, now: datetime | None = None) -> dict[str, str]:
    """Doctor row for the Arena advisory snapshot freshness.

    Status:
    - ``missing``: snapshot file does not exist yet
    - ``ok``: all fetched_at timestamps are < 48 h old
    - ``warning``: at least one fetched_at is ≥ 48 h old (refresh overdue)
    - ``stale``: at least one leaderboard_publish_date is > 45 days old
      (data too old to use for ranking; metadata refresh can recover it)
    """
    from verdict.arena.snapshot import (
        OVERDUE_HOURS,
        STALENESS_DAYS,
        default_snapshot_path,
        load_snapshot,
    )

    clock = now if now is not None else datetime.now(timezone.utc)
    snap = load_snapshot()
    if snap is None:
        path = default_snapshot_path()
        return {
            "label": "Arena ratings",
            "status": "missing",
            "detail": (
                f"{path} does not exist; run: verdict metadata refresh "
                "to populate the Arena snapshot"
            ),
        }

    # Malformed-date pre-pass: treat unparseable fields as an explicit error state
    malformed_fields: list[str] = []
    for cfg, pub_date in snap.leaderboard_publish_date.items():
        try:
            datetime.strptime(pub_date, "%Y-%m-%d")
        except (ValueError, TypeError):
            malformed_fields.append(f"leaderboard_publish_date[{cfg!r}]={pub_date!r}")
    for cfg, fetched in snap.fetched_at.items():
        try:
            datetime.fromisoformat(fetched.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError):
            malformed_fields.append(f"fetched_at[{cfg!r}]={fetched!r}")
    if malformed_fields:
        return {
            "label": "Arena ratings",
            "status": "malformed",
            "detail": "unparseable field(s): " + "; ".join(malformed_fields),
        }

    # Staleness check: leaderboard_publish_date > STALENESS_DAYS old
    stale_configs: list[str] = []
    for cfg, pub_date in snap.leaderboard_publish_date.items():
        published = datetime.strptime(pub_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if clock - published > timedelta(days=STALENESS_DAYS):
            stale_configs.append(cfg)
    if stale_configs:
        return {
            "label": "Arena ratings",
            "status": "stale",
            "detail": (
                f"leaderboard_publish_date > {STALENESS_DAYS}d old for: "
                + ", ".join(sorted(stale_configs))
                + "; run: verdict metadata refresh"
            ),
        }

    # Warning: fetched_at > OVERDUE_HOURS old for any config
    overdue_configs: list[str] = []
    for cfg, fetched in snap.fetched_at.items():
        ts = datetime.fromisoformat(fetched.replace("Z", "+00:00"))
        if (clock - ts) >= timedelta(hours=OVERDUE_HOURS):
            overdue_configs.append(cfg)
    if overdue_configs:
        return {
            "label": "Arena ratings",
            "status": "warning",
            "detail": (
                f"fetched_at >= {OVERDUE_HOURS}h ago for: "
                + ", ".join(sorted(overdue_configs))
                + "; run: verdict metadata refresh"
            ),
        }

    record_count = len(snap.records)
    oldest_fetch = ""
    if snap.fetched_at:
        oldest_fetch = "; oldest fetch: " + min(snap.fetched_at.values())
    return {
        "label": "Arena ratings",
        "status": "ok",
        "detail": f"{record_count} model(s) in snapshot{oldest_fetch}",
    }


# ---------------------------------------------------------------------------
# Service code paths (BOD-421): a tracked unit must import the verdict
# package its ExecStart interpreter is configured for, not one shadowed by
# its WorkingDirectory. ``python -m verdict`` puts the unit cwd first on
# sys.path, so a stale checkout as WorkingDirectory silently runs old code.
# ---------------------------------------------------------------------------

# verdict-prove-at-rest.service is deliberately NOT checked: that unit is
# currently live-misconfigured on the operator host (WorkingDirectory points
# at a stale checkout), and retargeting it is deferred until the FREE-only
# spend filter exists; it will be added to this tuple after the unit is
# reinstalled from the main repo.
_SERVICE_CODE_PATH_UNITS = (("verdict-prime-sync.service", "Prime-sync code path"),)

_EXECSTART_PATH_RE = re.compile(r"path=([^;]+)")


def _run_systemctl_show_props(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=10)


def _systemctl_show_props(
    unit: str, run: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
) -> dict[str, str]:
    """``LoadState``/``WorkingDirectory``/``ExecStart``/``Environment`` for one unit. Never raises."""
    run = run or _run_systemctl_show_props
    try:
        result = run(
            [
                "systemctl",
                "--user",
                "show",
                "-p",
                "LoadState,ActiveState,UnitFileState,WorkingDirectory,ExecStart,Environment",
                unit,
            ]
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        if key:
            values[key] = value.strip()
    return values


def _parse_execstart_interpreter(value: str) -> str | None:
    """The ExecStart binary path from ``systemctl show`` output.

    Modern systemd prints ``{ path=... ; argv[]=[...] ; ... }``; older
    versions print the plain command line. Both are handled so the check
    does not depend on the systemd version.
    """
    text = value.strip()
    if not text:
        return None
    if text.startswith("{"):
        match = _EXECSTART_PATH_RE.search(text)
        return match.group(1).strip() if match else None
    return text.split()[0]


def _resolve_verdict_package(
    interpreter: str,
    cwd: str,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    """Directory of the ``verdict`` package ``interpreter`` imports with ``cwd``.

    Read-only: it is the same import the service performs at startup.
    ``cwd`` is first on ``sys.path`` for ``-c`` exactly as for ``-m``, so a
    ``verdict/`` package under ``cwd`` shadows the interpreter's own install.
    """
    try:
        result = run(
            [interpreter, "-c", "import verdict; print(verdict.__file__)"],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=cwd,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    location = result.stdout.strip() if result.returncode == 0 else ""
    return str(Path(location).resolve().parent) if location else None


def service_code_path_rows(
    *,
    unit_props: Callable[[str], dict[str, str]] | None = None,
    resolve: Callable[[str, str], str | None] = _resolve_verdict_package,
) -> list[dict[str, str]]:
    """Doctor rows: each tracked unit must import its configured ``verdict`` package.

    The package is resolved twice with the unit's ExecStart interpreter:
    once from a neutral cwd (the checkout the interpreter's venv is
    configured to import -- the repo doctor tracks for the unit) and once
    from the unit's WorkingDirectory (what the service actually imports).
    A difference means the cwd shadows the configured checkout and the unit
    runs stale code, reported as ``status: "failed"`` with the unit name,
    the configured WorkingDirectory and the resolved package path.
    ``unit_props`` and ``resolve`` are injectable for tests; without
    injection this reads the host's real systemd user units (never
    available on a CI runner, where every unit is skipped as not loaded).
    """
    unit_props = unit_props or _systemctl_show_props
    rows: list[dict[str, str]] = []
    for unit, label in _SERVICE_CODE_PATH_UNITS:
        props = unit_props(unit)
        if props.get("LoadState", "not-found") != "loaded":
            continue
        working_directory = props.get("WorkingDirectory", "")
        interpreter = _parse_execstart_interpreter(props.get("ExecStart", ""))
        if not working_directory or not interpreter:
            rows.append(
                {
                    "label": label,
                    "status": "failed",
                    "detail": f"{unit}: missing WorkingDirectory or ExecStart interpreter",
                }
            )
            continue
        with tempfile.TemporaryDirectory() as neutral_cwd:
            configured = resolve(interpreter, neutral_cwd)
        imported = resolve(interpreter, working_directory)
        if configured is None or imported is None:
            rows.append(
                {
                    "label": label,
                    "status": "failed",
                    "detail": (
                        f"{unit}: cwd {working_directory}; could not resolve the verdict package"
                        f" the interpreter imports (configured={configured}, imported={imported})"
                    ),
                }
            )
        elif imported != configured:
            rows.append(
                {
                    "label": label,
                    "status": "failed",
                    "detail": (
                        f"{unit}: cwd {working_directory} imports package {imported},"
                        f" not the configured checkout {configured}"
                    ),
                }
            )
        else:
            rows.append(
                {
                    "label": label,
                    "status": "ok",
                    "detail": f"{unit}: cwd {working_directory}, package {imported}",
                }
            )
    return rows


#: A lock younger than this may belong to a git command that is still running.
INSTALLED_MAIN_LOCK_STALE_SECONDS = 600
_INSTALLED_MAIN_UNIT = "verdict-acceptance.service"
#: A process that exits while /proc is scanned raises one of these; it holds nothing.
_PROCESS_GONE = (FileNotFoundError, ProcessLookupError)


class _GitMetadataUnknownError(Exception):
    """Repository metadata could not be read or trusted; the question stays open."""


#: A gitfile is one short line; anything larger is not read.
_GITFILE_MAX_BYTES = 4096


def _read_gitfile(gitfile: str | Path) -> Path:
    """The admin directory a ``.git`` file points at.

    Only a regular file is read: the file is opened non-blocking and checked again on
    the open descriptor, so a FIFO or device swapped in for it cannot stall the scan, and
    the read is bounded. Raises ``_GitMetadataUnknownError`` when it cannot be read or does not
    name an existing directory.
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(gitfile, flags)
    except OSError as exc:
        raise _GitMetadataUnknownError(str(gitfile)) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _GitMetadataUnknownError(f"{gitfile} is not a regular file")
        data = os.read(fd, _GITFILE_MAX_BYTES + 1)
    except OSError as exc:
        raise _GitMetadataUnknownError(str(gitfile)) from exc
    finally:
        os.close(fd)
    if len(data) > _GITFILE_MAX_BYTES:
        raise _GitMetadataUnknownError(f"{gitfile} is too large for a gitfile")
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise _GitMetadataUnknownError(str(gitfile)) from exc
    if not text.startswith("gitdir:"):
        raise _GitMetadataUnknownError(f"{gitfile} is not a gitfile")
    pointer = text.removeprefix("gitdir:").strip()
    if not pointer or "\0" in pointer:
        raise _GitMetadataUnknownError(f"{gitfile} names no directory")
    target = Path(pointer)
    if not target.is_absolute():
        target = Path(gitfile).parent / target
    try:
        is_dir = stat.S_ISDIR(os.stat(target).st_mode)
    except OSError as exc:
        raise _GitMetadataUnknownError(str(target)) from exc
    if not is_dir:
        raise _GitMetadataUnknownError(f"{target} is not a directory")
    return target


def _locate_git_dir(checkout: str | Path) -> Path | None:
    """The git directory ``checkout/.git`` stands for; None when ``checkout`` has no ``.git``.

    Raises ``_GitMetadataUnknownError`` when the marker is there but cannot be read: an
    unsearchable parent, a special file, a malformed or oversized gitfile. That is
    unknown, not "no git directory".
    """
    marker = os.path.join(checkout, ".git")
    try:
        mode = os.stat(marker).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise _GitMetadataUnknownError(marker) from exc
    if stat.S_ISDIR(mode):
        return Path(marker)
    if stat.S_ISREG(mode):
        return _read_gitfile(marker)
    raise _GitMetadataUnknownError(f"{marker} is not a directory or a regular file")


def _git_dir_of(checkout: Path) -> Path | None:
    """The directory git keeps this checkout's ``index`` and ``index.lock`` in.

    Read from ``.git`` itself, because git is the tool a stale lock blocks. A plain
    checkout has a ``.git`` directory; a linked worktree has a ``.git`` file that
    points at its own admin directory, which is where its lock lives. None when there is
    no such directory or it cannot be read.
    """
    try:
        return _locate_git_dir(checkout)
    except _GitMetadataUnknownError:
        return None


@dataclass(frozen=True)
class LiveGitScan:
    """Which running processes hold an index lock, and whether every process was checked.

    The scan is tri-state. ``pids`` are processes whose open files include the lock. A scan
    is COMPLETE (``unchecked`` empty) only when /proc passed its sanity checks and every
    process's open-file table was read, or the process exited during the scan. Otherwise it
    is INCOMPLETE and ``unchecked`` says why. Only a COMPLETE scan with no ``pids`` may
    support a stale verdict; an INCOMPLETE one is never "none found".
    """

    pids: tuple[int, ...] = ()
    unchecked: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.unchecked


def _resolve(base: str | None, path: str) -> str | None:
    """``path`` made absolute against ``base`` and cleaned; None when ``base`` is unknown."""
    if os.path.isabs(path):
        return os.path.realpath(path)
    if base is None:
        return None
    return os.path.realpath(os.path.join(base, path))


def _inside(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + os.sep)


def _git_dir_used_from(start: str, lock_git_dir: str) -> bool | None:
    """Whether git run in ``start`` uses ``lock_git_dir``: the nearest ancestor's own ``.git``.

    None when metadata on the way could not be read: that is unknown, never "no".
    """
    if _inside(start, lock_git_dir):
        return True
    here = Path(start)
    try:
        for candidate in (here, *here.parents):
            found = _locate_git_dir(candidate)
            if found is not None:
                return os.path.realpath(found) == lock_git_dir
    except _GitMetadataUnknownError:
        return None
    return False


def _named_git_dir_is(named: str, lock_git_dir: str) -> bool | None:
    """Whether an explicit ``--git-dir`` value is ``lock_git_dir``; a gitfile is followed."""
    if _inside(named, lock_git_dir):
        return True
    try:
        mode = os.stat(named).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    if stat.S_ISDIR(mode):
        return False
    if not stat.S_ISREG(mode):
        return None
    try:
        return os.path.realpath(_read_gitfile(named)) == lock_git_dir
    except _GitMetadataUnknownError:
        return None


#: Global options that take their value as the next argument.
_GIT_OPTIONS_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)


def _combine(answers: list[bool | None]) -> bool | None:
    """True if any state uses the git dir; else None if any is unknown; else False."""
    if any(answer is True for answer in answers):
        return True
    if any(answer is None for answer in answers):
        return None
    return False


#: What a caller that has no environment to offer passes: nothing selects a git dir.
_NO_ENVIRON: Mapping[str, str] = {}


def _uses_git_dir(
    cwd: str | None,
    argv: list[str] | None,
    lock_git_dir: str,
    environ: Mapping[str, str] | None = _NO_ENVIRON,
) -> bool | None:
    """Whether a ``git`` process works on ``lock_git_dir``; None when that cannot be told.

    ``cwd`` is where the process is *now*. Git applies each ``-C`` as a ``chdir`` while it
    reads its options, one after another, so by the time a process is observed any prefix
    of the ``-C`` values may already be reflected in ``cwd``. Only the rest still has to
    be applied, in order, to ``cwd``. Every such state is checked and the process counts
    if any of them uses ``lock_git_dir``. A relative ``--git-dir`` or ``--work-tree`` is
    taken against the directory git ends up in. ``--git-dir`` may name a gitfile.

    ``environ`` is the process environment. ``GIT_DIR`` and ``GIT_WORK_TREE`` select the
    git directory like their options, which win over them, and a ``GIT_INDEX_FILE`` inside
    the git directory means its lock is there. None means the environment could not be
    read: then only a positive answer from the working directory and arguments is kept,
    and anything else is unknown.
    """
    observed = os.path.realpath(cwd) if cwd is not None else None
    env: Mapping[str, str] = environ if environ is not None else {}
    env_git_dir = env.get("GIT_DIR") or None
    env_work_tree = env.get("GIT_WORK_TREE") or None
    env_index = env.get("GIT_INDEX_FILE") or None
    if argv is None:
        if observed is not None and _git_dir_used_from(observed, lock_git_dir):
            return True
        # The options are unknown, so only the environment can still show a use.
        for value in (env_git_dir, env_index):
            named = None if value is None else _resolve(observed, value)
            if named is not None and _inside(named, lock_git_dir):
                return True
        return None
    chdirs: list[str] = []
    git_dir_arg = work_tree_arg = None
    args = argv[1:]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg in _GIT_OPTIONS_WITH_VALUE and i + 1 < len(args):
            value = args[i + 1]
            if arg == "-C":
                if value:  # git leaves the directory alone for an empty -C
                    chdirs.append(value)
            elif arg == "--git-dir":
                git_dir_arg = value
            elif arg == "--work-tree":
                work_tree_arg = value
            i += 2
            continue
        if arg.startswith("--git-dir="):
            git_dir_arg = arg.split("=", 1)[1]
        elif arg.startswith("--work-tree="):
            work_tree_arg = arg.split("=", 1)[1]
        i += 1
    states: list[str | None] = []
    for applied_from_end in range(len(chdirs) + 1):
        here = observed
        for value in chdirs[len(chdirs) - applied_from_end :]:
            here = _resolve(here, value)
        if here not in states:
            states.append(here)
    if git_dir_arg is None:
        git_dir_arg = env_git_dir
    if work_tree_arg is None:
        work_tree_arg = env_work_tree
    answers: list[bool | None] = []
    for here in states:
        if env_index is not None:
            index = _resolve(here, env_index)
            if index is not None and _inside(index, lock_git_dir):
                answers.append(True)
        if git_dir_arg is not None:
            named = _resolve(here, git_dir_arg)
            answers.append(None if named is None else _named_git_dir_is(named, lock_git_dir))
            continue
        starts = [here]
        if work_tree_arg is not None:
            starts.append(_resolve(here, work_tree_arg))
        for start in starts:
            answers.append(None if start is None else _git_dir_used_from(start, lock_git_dir))
    verdict = _combine(answers)
    if verdict is True:
        return True
    if environ is None:
        return None  # the environment could have named the git directory
    if verdict is False and _depends_on_startup_directory(
        chdirs, git_dir_arg, work_tree_arg, env_index
    ):
        return None
    return verdict


def _relative(path: str | None) -> bool:
    return path is not None and not os.path.isabs(path)


def _depends_on_startup_directory(
    chdirs: list[str], git_dir: str | None, work_tree: str | None, index_file: str | None
) -> bool:
    """Whether a "no" rests on a relative path that git took against a directory we cannot see.

    Git resolves ``GIT_DIR``, ``GIT_INDEX_FILE``, ``--git-dir`` and a work tree against its
    working directory *at startup*. ``/proc`` shows only where it is *now*, and git moves
    (it enters the work tree), so the startup directory is not knowable. A relative value
    that matched nothing here may still have named the lock's git directory from where git
    began. A relative ``-C`` is the same once a work tree can move git afterwards, unless
    an absolute git directory makes the working directory irrelevant. ``git_dir`` and
    ``work_tree`` are the effective values (an option has already replaced the variable).
    """
    if _relative(git_dir) or _relative(index_file):
        return True
    if git_dir is None and _relative(work_tree):
        return True
    return git_dir is None and work_tree is not None and any(_relative(c) for c in chdirs)


def _git_environment(raw: bytes) -> dict[str, str]:
    """The ``GIT_*`` entries of a ``/proc/<pid>/environ`` blob; bytes that are not UTF-8 survive."""
    found: dict[str, str] = {}
    for item in raw.split(b"\0"):
        name, sep, value = item.partition(b"=")
        if sep and name.startswith(b"GIT_"):
            found[os.fsdecode(name)] = os.fsdecode(value)
    return found


#: Git subcommands specific enough that a process running one is git even when neither its
#: name nor ``argv[0]`` says so (a renamed binary). Names other tools also use (``status``,
#: ``add``, ``rm``, ``mv``, ``clean``, ``apply``) are left out: they are recognised only
#: through ``argv[0]``.
_GIT_ONLY_SUBCOMMANDS = frozenset(
    {
        "update-index", "read-tree", "write-tree", "checkout-index", "commit-tree",
        "cherry-pick", "update-ref", "symbolic-ref", "hash-object", "pack-objects",
        "unpack-objects", "index-pack", "fast-import", "cat-file", "rev-parse", "rev-list",
        "for-each-ref", "ls-files", "ls-tree", "diff-index", "merge-base", "commit",
        "checkout", "rebase", "stash", "fetch", "worktree", "submodule", "gc", "repack",
        "maintenance", "sparse-checkout", "restore", "switch",
    }
)  # fmt: skip


def _git_name(name: str) -> bool:
    base = os.path.basename(name)
    return base == "git" or base.startswith(("git-", "git."))


def _argv_is_git(argv: list[str]) -> bool:
    """Whether ``argv`` is a git invocation: ``argv[0]`` is git, or its subcommand is git's.

    The process name (``comm``) is the executable's file name, so a renamed binary or a
    wrapper is not called ``git``; its command line still shows git. A subcommand only
    counts when it is specific to git, and is found past git's global options.
    """
    if not argv:
        return False
    if _git_name(argv[0]):
        return True
    args = argv[1:]
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_OPTIONS_WITH_VALUE else 1
    return i < len(args) and args[i] in _GIT_ONLY_SUBCOMMANDS


def _holds_lock(entry: Path, lock_file: tuple[int, int] | None) -> bool | None:
    """Whether the process has the lock open: True, False, or None when it cannot be told.

    True is a descriptor that is the lock file. False needs a descriptor table that was read
    completely (or a process that is gone, a zombie included: it holds nothing). None is a
    table that could not be read, or a descriptor that could not be resolved while the
    process is still running. A descriptor that fails to resolve does not stop the scan of
    the rest of the table: a later one can still be the lock.
    """
    if lock_file is None:
        return None
    try:
        names = os.listdir(entry / "fd")
    except OSError:
        return False if (not entry.exists() or _is_dead(entry)) else None
    unresolved = False
    for name in names:
        try:
            seen = os.stat(entry / "fd" / name)  # follows the link: the open file itself
        except _PROCESS_GONE:
            continue  # that descriptor was closed meanwhile
        except OSError:
            unresolved = True
            continue
        if (seen.st_dev, seen.st_ino) == lock_file:
            return True
    if unresolved and entry.exists() and not _is_dead(entry):
        return None
    return False


def _lock_identity(lock: str) -> tuple[int, int, int, int, int]:
    """What names this lock file. An inode number alone is reused by a replacement lock."""
    seen = os.stat(lock)
    return (seen.st_dev, seen.st_ino, seen.st_mtime_ns, seen.st_ctime_ns, seen.st_size)


def _is_dead(entry: Path) -> bool:
    """Whether ``/proc/<pid>/status`` says the process is a zombie or dead; unreadable is no."""
    try:
        for line in (entry / "status").read_bytes().splitlines():
            if line.startswith(b"State:"):
                return line[6:].strip()[:1] in (b"Z", b"X")
    except OSError:
        pass
    return False


def _unescape_mount_field(value: str) -> str:
    """A /proc/mounts field with its ``\\040``-style octal escapes decoded."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), value)


def _hidepid_problem(proc_root: Path) -> str | None:
    """Why the mount of ``proc_root`` hides other users' processes from us; None if it does not.

    ``hidepid`` 0 or ``off`` hides nothing. Any other value (1/noaccess, 2/invisible,
    4/ptraceable, or one this code does not know) hides or blocks other users' processes, so
    a scan by anyone but root is partial. Root is not restricted by it. A /proc mount that
    cannot be found or read is not trusted either.
    """
    try:
        text = (proc_root / "mounts").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"{proc_root}/mounts cannot be read ({type(exc).__name__})"
    options: str | None = None
    for line in text.splitlines():
        fields = line.split()
        if (
            len(fields) >= 4
            and fields[2] == "proc"
            and (_unescape_mount_field(fields[1]) == str(proc_root))
        ):
            options = fields[3]  # the last one wins: it is the topmost mount
    if options is None:
        return f"{proc_root} is not a proc mount in {proc_root}/mounts"
    for option in options.split(","):
        name, _, value = option.partition("=")
        if name == "hidepid" and value not in ("0", "off") and os.geteuid() != 0:
            return f"{proc_root} is mounted hidepid={value}, which hides other users' processes"
    return None


def _proc_untrusted(lock: str, proc_root: Path, lock_file: tuple[int, int] | None) -> str | None:
    """Why ``proc_root`` cannot be trusted as a complete view of running processes; else None.

    An empty, filtered, hidepid-restricted, foreign-PID-namespace or incompatible /proc
    lists no holder, and that must not be mistaken for a complete scan of none. Checks:
    ``proc_root/self`` must be this process's pid; a non-root user must not be under
    ``hidepid``; and this process's own descriptor table must be readable and show the lock
    when we open it ourselves.
    """
    if lock_file is None:
        return "the lock file could not be identified"
    pid = os.getpid()
    try:
        target = os.readlink(proc_root / "self")
    except OSError as exc:
        return f"{proc_root}/self cannot be read ({type(exc).__name__})"
    if target != str(pid):
        return f"{proc_root}/self is {target!r}, not this process ({pid})"
    problem = _hidepid_problem(proc_root)
    if problem is not None:
        return problem
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        return f"the lock could not be opened to test {proc_root} ({type(exc).__name__})"
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != lock_file:
            return "the lock was replaced while /proc was being tested"
        try:
            names = os.listdir(proc_root / str(pid) / "fd")
            if str(fd) not in names:
                return f"{proc_root} does not list this process's own open files"
            seen = os.stat(proc_root / str(pid) / "fd" / str(fd))
        except OSError as exc:
            return (
                f"this process's open files cannot be read from {proc_root} ({type(exc).__name__})"
            )
        if (seen.st_dev, seen.st_ino) != lock_file:
            return f"{proc_root} does not show a file this process has open"
    finally:
        os.close(fd)
    return None


def _is_kernel_thread(entry: Path) -> bool:
    """Whether ``status`` (world-readable, written by the kernel) says this is a kernel thread.

    A kernel thread has no user-space descriptor table: it cannot have opened an
    ``index.lock``. This is the only unreadable process that does not make a scan INCOMPLETE.
    A kernel without the ``Kthread:`` field, or an unreadable ``status``, is not a kernel thread.
    """
    try:
        for line in (entry / "status").read_bytes().splitlines():
            if line.startswith(b"Kthread:"):
                return line[8:].strip() == b"1"
    except OSError:
        pass
    return False


def _scan_live_git(
    lock_git_dir: str, proc_root: Path, lock_file: tuple[int, int] | None = None
) -> LiveGitScan:
    """Processes that hold the index lock, and whether every process was checked. Never raises.

    A process holds the lock when one of its open descriptors has the lock's device and
    inode, whatever it is called or runs. The scan is COMPLETE (``unchecked`` empty) only when /proc passed ``_proc_untrusted`` and every process's
    descriptor table was read, or the process had exited. A process that is still running
    and whose table cannot be read (another user's, a permission or other read error) makes
    it INCOMPLETE, whatever it is called or whose it is (another user's included; only a
    kernel thread, which has no user-space descriptors, is exempt): no name or argument skips a process. The command
    line is only used to describe such a process, never to excuse it.
    """
    lock = os.path.join(lock_git_dir, "index.lock")
    untrusted = _proc_untrusted(lock, proc_root, lock_file)
    if untrusted is not None:
        return LiveGitScan(unchecked=(f"/proc cannot be trusted: {untrusted}",))
    try:
        entries = sorted(
            (e for e in proc_root.iterdir() if e.name.isdigit()), key=lambda e: int(e.name)
        )
    except OSError as exc:
        return LiveGitScan(unchecked=(f"cannot read {proc_root} ({type(exc).__name__})",))
    pids: list[int] = []
    unchecked: list[str] = []
    for entry in entries:
        pid = int(entry.name)
        held = _holds_lock(entry, lock_file)
        if held:
            pids.append(pid)
        if held is not None:
            continue
        if not entry.exists() or _is_dead(entry):
            continue  # it exited while we looked: it holds nothing
        if _is_kernel_thread(entry):
            continue  # no user-space descriptors, so it cannot hold a lock file
        unchecked.append(f"pid {pid} ({_describe_unread(entry, lock_git_dir)})")
    return LiveGitScan(pids=tuple(pids), unchecked=tuple(unchecked))


def _describe_unread(entry: Path, lock_git_dir: str) -> str:
    """Why a process counts as not inspected; a command line that looks like git is added.

    This only words the reason. The process is already not inspected, and nothing here
    can make it inspected: heuristics raise stale to unknown, they never lower it.
    """
    reason = "open files unreadable"
    try:
        comm = (entry / "comm").read_bytes().strip()
        raw = (entry / "cmdline").read_bytes()
        argv = [os.fsdecode(a) for a in raw.split(b"\0")]
        if argv and argv[-1] == "":
            argv.pop()
        if comm == b"git" or comm.startswith(b"git-") or _argv_is_git(argv):
            cwd: str | None
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                cwd = None
            try:
                environ: dict[str, str] | None = _git_environment((entry / "environ").read_bytes())
            except OSError:
                environ = None
            if _uses_git_dir(cwd, argv, lock_git_dir, environ) is not False:
                reason += "; looks like git on this git directory"
    except (OSError, ValueError):
        pass
    return reason


def installed_main_lock_rows(
    *,
    unit_props: Callable[[str], dict[str, str]] | None = None,
    now: datetime | None = None,
    proc_root: Path = Path("/proc"),
) -> list[dict[str, str]]:
    """Doctor row for an ``index.lock`` in the installed-main checkout; ``[]`` when none.

    Git runs in that checkout on every reinstall, and a lock left by a killed command
    blocks it silently. A lock at least ``INSTALLED_MAIN_LOCK_STALE_SECONDS`` old with no
    running git command on its git directory is ``failed``. A younger lock, an old one a
    running git command may hold, and an old one whose holders could not all be checked
    (the scan is INCOMPLETE) are ``note``: unknown is never reported as stale and carries no
    removal advice. Doctor only reports; it never removes the lock.
    """
    props = (unit_props or _systemctl_show_props)(_INSTALLED_MAIN_UNIT)
    working_directory = props.get("WorkingDirectory", "")
    if props.get("LoadState", "not-found") != "loaded" or not working_directory:
        return []
    found = _git_dir_of(Path(working_directory))
    if found is None:
        return []
    git_dir = os.path.realpath(found)
    lock = os.path.join(git_dir, "index.lock")
    current = now or datetime.now(timezone.utc)
    row = {"label": "Installed main index.lock", "unit": _INSTALLED_MAIN_UNIT}
    for _attempt in range(2):
        try:
            before = _lock_identity(lock)
        except OSError:
            return []
        modified = os.stat(lock).st_mtime
        age = f"{max(0.0, current.timestamp() - modified) / 60:.0f} min"
        lead = f"{_INSTALLED_MAIN_UNIT}: {lock} is {age} old"
        if current.timestamp() - modified < INSTALLED_MAIN_LOCK_STALE_SECONDS:
            return [{**row, "status": "note", "detail": f"{lead}; git may be running"}]
        scan = _scan_live_git(git_dir, proc_root, before[:2])
        try:
            after = _lock_identity(lock)
        except OSError:
            return []  # the holder finished and released the lock while we looked
        if after == before:
            break
        # The lock was replaced while we scanned: what the scan saw and the age we measured
        # belong to another file. Measure the new one once more.
    else:
        return [
            {
                **row,
                "status": "note",
                "detail": (
                    f"{lead}; it was replaced while being checked, so could not check "
                    "whether a git command holds it"
                ),
            }
        ]
    if scan.pids:
        listed = ", ".join(str(pid) for pid in scan.pids)
        return [
            {
                **row,
                "status": "note",
                "detail": (
                    f"{lead} but a git command is running on the installed-main "
                    f"worktree (pid {listed}); it may still hold the lock"
                ),
            }
        ]
    if not scan.complete:
        # INCOMPLETE: not every process could be inspected, so "no holder" is not proven.
        # Unknown gives no verdict and no removal advice: no failed row, no repair, no rm.
        procs = [item for item in scan.unchecked if item.startswith("pid ")]
        reasons = [item for item in scan.unchecked if not item.startswith("pid ")]
        if procs:
            reasons.insert(
                0,
                f"{len(procs)} process{'es' if len(procs) != 1 else ''} could not be "
                f"inspected ({'; '.join(procs)})",
            )
        why = "; ".join(reasons)
        return [
            {
                **row,
                "status": "note",
                "detail": f"{lead}; could not check whether a git command holds it: {why}",
            }
        ]
    detail = (
        f"{_INSTALLED_MAIN_UNIT}: stale index.lock ({age} old) blocks git in the "
        f"installed-main worktree; if no git command is running, remove it"
    )
    command = index_lock_removal_command(lock)
    if command is None:  # a path that cannot be quoted safely gets a finding, not a command
        return [{**row, "status": "failed", "detail": f"{detail}: {lock!r}"}]
    return [
        {**row, "status": "failed", "repair_path": lock, "detail": f"{detail}; repair: {command}"}
    ]


# ---------------------------------------------------------------------------
# Installed runtime provenance (BOD-414 / S11, acceptance A29): every
# installed Verdict unit must import the reviewed build doctor itself runs
# from, with the same state scope. A unit on a source checkout, a stranded
# worktree or the census runtime copy is a different source copy and its
# results cannot count as proof of the reviewed build.
# ---------------------------------------------------------------------------

_RUNTIME_UNITS = (
    "verdict-identify.service",
    "verdict-identify-screen.service",
    "verdict-prove-at-rest.service",
    "verdict-census.service",
    "verdict-acceptance.service",
    "verdict-prime-sync.service",
    "verdict-metadata-refresh.service",
    "verdict-serve.service",
)
# Units that run their own route-qualification probe loop.
_QUALIFIER_UNITS = ("verdict-prove-at-rest.service", "verdict-census.service")


def _same_build(package: Path, reviewed: Path) -> bool:
    """A package is the reviewed build only with the same recorded build and content.

    An unrecorded build is unknown and never matches, even at the reviewed path.
    """
    from verdict.census_passports_service import census_runtime_version, package_build

    build = package_build(package)
    if build == "unrecorded" or build != package_build(reviewed):
        return False
    if package == reviewed:
        return True
    return census_runtime_version(package.parent) == census_runtime_version(reviewed.parent)


def _gateway_origin(value: str) -> str:
    """``scheme://host:port`` of a gateway URL, plus ``/...`` when it has a path.

    Userinfo, path, query and fragment can all carry tokens, so none is shown.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(value)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "unparseable URL"
    if not parts.scheme or not parts.hostname:
        return "unparseable URL"
    path = "/..." if parts.path.strip("/") else ""
    return f"{parts.scheme}://{parts.hostname}{port}{path}"


def _unit_environment(value: str) -> dict[str, str]:
    try:
        words = shlex.split(value)
    except ValueError:
        return {}
    return dict(word.split("=", 1) for word in words if "=" in word)


def installed_runtime_rows(
    *,
    unit_props: Callable[[str], dict[str, str]] | None = None,
    resolve: Callable[[str, str], str | None] = _resolve_verdict_package,
    reviewed_package: Path | None = None,
    home: Path | None = None,
    state_home: Path | None = None,
) -> list[dict[str, str]]:
    """Doctor rows: build, imported package, gateway and state scope per installed unit.

    A unit fails when its ExecStart interpreter's own install or the package
    it imports from its WorkingDirectory is not the reviewed build (default:
    the package this doctor runs from), or when its state scope differs from
    ``state_home``. Retired qualification units are notes while their timers
    are disabled and inactive; enabled or active retired timers fail regardless
    of build provenance. Units that are not loaded are skipped, so a CI runner
    gets no rows.
    """
    from verdict.census_passports_service import package_build
    from verdict.paths import verdict_home

    unit_props = unit_props or _systemctl_show_props
    reviewed = (reviewed_package or Path(__file__).resolve().parent).resolve()
    user_home = home or Path.home()
    scope = state_home or verdict_home()
    reviewed_build = package_build(reviewed)
    rows: list[dict[str, str]] = []
    qualifiers: list[str] = []
    for unit in _RUNTIME_UNITS:
        props = unit_props(unit)
        label = f"Runtime {unit.removeprefix('verdict-').removesuffix('.service')}"
        if unit in _QUALIFIER_UNITS:
            timer = unit.removesuffix(".service") + ".timer"
            timer_props = unit_props(timer)
            unreadable = any(
                state.get("LoadState") == "loaded"
                and (not state.get("UnitFileState") or not state.get("ActiveState"))
                for state in (props, timer_props)
            )
            if unreadable:
                rows.append(
                    {
                        "label": label,
                        "unit": unit,
                        "status": "failed",
                        "detail": f"{timer}: state unreadable (systemctl show failed)",
                    }
                )
                continue
            enabled = timer_props.get("UnitFileState", "").startswith("enabled")
            active = timer_props.get("ActiveState", "inactive") in {
                "active",
                "activating",
                "reloading",
            }
            if enabled or active:
                qualifiers.append(timer)
                rows.append(
                    {
                        "label": label,
                        "unit": unit,
                        "status": "failed",
                        "detail": f"{timer}: retired timer is enabled or active; disable --now {timer}",
                    }
                )
            elif props.get("LoadState") == "loaded" or timer_props.get("LoadState") == "loaded":
                rows.append(
                    {
                        "label": label,
                        "unit": unit,
                        "status": "note",
                        "detail": f"{unit}: retired; disabled (timer inactive)",
                    }
                )
            continue
        if props.get("LoadState", "not-found") != "loaded":
            continue
        cwd = props.get("WorkingDirectory", "")
        interpreter = _parse_execstart_interpreter(props.get("ExecStart", ""))
        imported = configured = None
        if cwd and interpreter:
            imported = resolve(interpreter, cwd)
            with tempfile.TemporaryDirectory() as neutral_cwd:
                configured = resolve(interpreter, neutral_cwd)
        if imported is None or configured is None:
            rows.append(
                {
                    "label": label,
                    "unit": unit,
                    "status": "failed",
                    "detail": f"{unit}: cannot resolve the verdict package"
                    f" (interpreter {interpreter}, cwd {cwd or 'unset'})",
                }
            )
            continue
        environment = _unit_environment(props.get("Environment", ""))
        unit_scope = verdict_home({"HOME": str(user_home), **environment})
        gateway_url = environment.get("OMNIROUTE_BASE_URL")
        gateway = _gateway_origin(gateway_url) if gateway_url else "default"
        package = Path(imported).resolve()
        build = package_build(package)
        problems = []
        if Path(configured).resolve() != reviewed:
            problems.append(f"interpreter {interpreter} installs {configured}")
        if not _same_build(package, reviewed):
            difference = (
                "content differs from"
                if build == reviewed_build and build != "unrecorded"
                else "unknown build, not proven to be"
                if "unrecorded" in (build, reviewed_build)
                else "not"
            )
            problems.append(
                f"imports {package} ({build}), {difference} the reviewed build {reviewed}"
            )
        if unit_scope != scope:
            problems.append(f"state scope {unit_scope}, not {scope}")
        unit_cache = environment.get("VERDICT_HEALTH_CACHE")
        if (
            unit_cache
            and Path(unit_cache).expanduser().resolve() != (scope / "health-cache.json").resolve()
        ):
            problems.append(f"health cache {unit_cache}, not {scope / 'health-cache.json'}")
        facts = f"package {package}, build {build}, gateway {gateway}, state {unit_scope}"
        rows.append(
            {
                "label": label,
                "unit": unit,
                "status": "failed" if problems else "ok",
                "detail": f"{unit}: "
                + (
                    "; ".join(problems) + f" (reviewed build {reviewed_build}; {facts})"
                    if problems
                    else facts
                ),
            }
        )
    if qualifiers:
        rows.append(
            {
                "label": "Qualification owner",
                "status": "failed",
                "detail": "retired qualification timers enabled or active: "
                + ", ".join(qualifiers),
            }
        )
    return rows
