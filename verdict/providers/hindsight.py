"""Live Hindsight recall provider for local, GCP and Cloudflare backends.

Queries are redacted before they leave the process. Timeouts and transport
errors fail open: the worker pack continues with a named omission.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urljoin

from verdict.http_safety import open_no_redirect
from verdict.providers.protocol import HttpTransport, ProviderHit, ProviderOutcome, ProviderQuery
from verdict.providers.redact import redact_before_egress

DEFAULT_LOCAL_URL = "http://127.0.0.1:8888"
DEFAULT_BANK = "shared"
_BACKENDS = frozenset({"local", "gcp", "cloudflare"})
_MAX_RESPONSE_BYTES = 65_536


def _read_capped(response: object) -> bytes:
    reader = getattr(response, "read", None)
    if not callable(reader):
        return b""
    payload = reader(_MAX_RESPONSE_BYTES + 1)
    if not isinstance(payload, (bytes, bytearray)):
        return b""
    return bytes(payload[:_MAX_RESPONSE_BYTES])


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, TimeoutError)


def resolve_hindsight_endpoint(
    *, backend: str | None = None, environ: Mapping[str, str] | None = None
) -> tuple[str, str, str | None]:
    """Return ``(backend, base_url, omission)`` for the configured Hindsight surface."""
    env = environ if environ is not None else os.environ
    chosen = (backend or env.get("VERDICT_HINDSIGHT_BACKEND") or "local").strip().lower()
    if chosen not in _BACKENDS:
        return chosen, "", "hindsight:unknown_backend"
    if chosen == "gcp":
        url = (
            env.get("VERDICT_HINDSIGHT_GCP_URL") or env.get("VERDICT_HINDSIGHT_URL") or ""
        ).strip()
        if not url:
            return chosen, "", "hindsight:gcp_unconfigured"
        return chosen, url.rstrip("/"), None
    if chosen == "cloudflare":
        url = (
            env.get("VERDICT_HINDSIGHT_CLOUDFLARE_URL") or env.get("VERDICT_HINDSIGHT_URL") or ""
        ).strip()
        if not url:
            return chosen, "", "hindsight:cloudflare_unconfigured"
        return chosen, url.rstrip("/"), None
    url = (env.get("VERDICT_HINDSIGHT_URL") or DEFAULT_LOCAL_URL).strip()
    return chosen, url.rstrip("/"), None


def _default_transport(
    url: str, body: bytes, timeout: float, headers: Mapping[str, str]
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method="POST")
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with open_no_redirect(request, timeout=timeout) as response:
            return int(response.status), _read_capped(response)
    except urllib.error.HTTPError as exc:
        payload = _read_capped(exc)
        return int(exc.code), payload


def _extract_hits(payload: Any, *, source_sha: str, backend: str) -> tuple[ProviderHit, ...]:
    records: list[Any]
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        raw = payload.get("results", payload.get("memories", payload.get("facts", ())))
        records = list(raw) if isinstance(raw, list) else []
    else:
        records = []
    hits: list[ProviderHit] = []
    for index, item in enumerate(records[:6]):
        if isinstance(item, str):
            text = item
            ident = str(index)
        elif isinstance(item, dict):
            text = str(
                item.get("text")
                or item.get("content")
                or item.get("memory")
                or item.get("fact")
                or ""
            )
            ident = str(item.get("id") or item.get("memory_id") or index)
        else:
            continue
        text = redact_before_egress(text).strip()
        if not text:
            continue
        hits.append(
            ProviderHit(
                provider_id="hindsight",
                key=f"hindsight:{ident}",
                content_l0=text[:160],
                content_l1=text[:600],
                content_l2=text[:2400],
                source_uri=f"hindsight://{backend}/{ident}",
                source_sha=source_sha,
                authority="hindsight",
                trust="advisory",
            )
        )
    return tuple(hits)


class HindsightProvider:
    provider_id = "hindsight"

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        backend: str | None = None,
        environ: Mapping[str, str] | None = None,
        bank: str | None = None,
    ) -> None:
        self._transport = transport or _default_transport
        self._backend = backend
        self._environ = environ
        self._bank = bank

    def retrieve(self, query: ProviderQuery) -> ProviderOutcome:
        backend, base_url, omission = resolve_hindsight_endpoint(
            backend=self._backend, environ=self._environ
        )
        if omission:
            return ProviderOutcome(
                provider_id=self.provider_id, omission=omission, source_sha=query.source_sha
            )
        env = self._environ if self._environ is not None else os.environ
        bank = (
            self._bank or env.get("VERDICT_HINDSIGHT_BANK") or DEFAULT_BANK
        ).strip() or DEFAULT_BANK
        redacted_query = redact_before_egress(query.query).strip() or "context"
        body = json.dumps({"query": redacted_query, "budget": "low"}).encode()
        headers = {"Content-Type": "application/json"}
        token = (env.get("VERDICT_HINDSIGHT_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        url = urljoin(base_url + "/", f"v1/default/banks/{quote(bank, safe='')}/memories/recall")
        try:
            status, raw = self._transport(url, body, query.timeout_seconds, headers)
        except (TimeoutError, urllib.error.URLError, OSError) as exc:
            if _is_timeout(exc):
                return ProviderOutcome(
                    provider_id=self.provider_id,
                    omission="hindsight:timeout",
                    timed_out=True,
                    source_sha=query.source_sha,
                )
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="hindsight:unavailable",
                source_sha=query.source_sha,
            )
        except ValueError:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="hindsight:unavailable",
                source_sha=query.source_sha,
            )
        if status >= 400:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission=f"hindsight:http_{status}",
                source_sha=query.source_sha,
            )
        try:
            payload = json.loads(raw.decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="hindsight:malformed",
                source_sha=query.source_sha,
            )
        hits = _extract_hits(payload, source_sha=query.source_sha, backend=backend)
        if not hits:
            return ProviderOutcome(
                provider_id=self.provider_id,
                omission="hindsight:empty",
                source_sha=query.source_sha,
            )
        return ProviderOutcome(
            provider_id=self.provider_id,
            hits=hits,
            source_sha=query.source_sha,
            extra={"backend": backend, "bank": bank},
        )
