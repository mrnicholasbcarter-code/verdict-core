from __future__ import annotations

import httpx

from verdict import free_tier_admit
from verdict.orchestration import run


def test_admit_uses_management_token_only_for_explicit_local_management_surfaces(monkeypatch):
    monkeypatch.setattr("verdict.credentials_store.resolve_management_token", lambda: "mgmt-secret")
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = request.headers.get("authorization")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            json={"connections": []} if request.url.path == "/api/providers" else {"perModel": []},
        )

    free_tier_admit.load_omniroute_admit_snapshot(
        "http://127.0.0.1:20128", "inference-secret", transport=httpx.MockTransport(handler)
    )

    assert seen["/v1/models"] == "Bearer inference-secret"
    assert seen["/api/providers"] == "Bearer mgmt-secret"
    assert seen["/api/free-tier/summary"] == "Bearer mgmt-secret"
    assert seen["/api/v1/me/status"] == "Bearer inference-secret"


def test_admit_does_not_send_management_token_to_untrusted_origin(monkeypatch):
    monkeypatch.setattr("verdict.credentials_store.resolve_management_token", lambda: "mgmt-secret")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            json={"connections": []} if request.url.path == "/api/providers" else {"perModel": []},
        )

    free_tier_admit.load_omniroute_admit_snapshot(
        "http://gateway.example", "inference-secret", transport=httpx.MockTransport(handler)
    )
    assert seen and set(seen) == {"Bearer inference-secret"}


def test_management_token_absence_keeps_inference_credentials(monkeypatch):
    monkeypatch.setattr("verdict.credentials_store.resolve_management_token", lambda: None)
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = request.headers.get("authorization")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(
            200,
            json={"connections": []} if request.url.path == "/api/providers" else {"perModel": []},
        )

    free_tier_admit.load_omniroute_admit_snapshot(
        "http://127.0.0.1:20128", "inference-secret", transport=httpx.MockTransport(handler)
    )
    assert seen["/api/providers"] == "Bearer inference-secret"
    assert seen["/api/free-tier/summary"] == "Bearer inference-secret"


def test_fetch_connections_uses_management_token_only_for_default_local_origin(monkeypatch):
    monkeypatch.setattr("verdict.credentials_store.resolve_management_token", lambda: "mgmt-secret")
    captured = []

    def get_json(url: str, *, api_key: str | None, timeout: float):
        captured.append((url, api_key))
        return {"connections": []}

    monkeypatch.setattr(run, "_get_json", get_json)
    assert run.fetch_connections("http://127.0.0.1:20128", api_key="inference-secret") == []
    assert captured[-1] == ("http://127.0.0.1:20128/api/providers", "mgmt-secret")
    run.fetch_connections("http://gateway.example", api_key="inference-secret")
    assert captured[-1] == ("http://gateway.example/api/providers", "inference-secret")
