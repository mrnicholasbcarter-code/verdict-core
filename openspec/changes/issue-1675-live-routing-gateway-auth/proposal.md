# Change: Live-routing gateway authentication

## Why

Live-routing calls to an authenticated local gateway currently omit the resolved gateway key, causing `401 AUTH_002` failures. Following redirects could also expose a credential to a different server.

## What Changes

- Authenticate live-routing HTTP requests with the resolved gateway API key when one is available.
- Disable automatic redirect following so credentials are never forwarded to a redirect target.
- Preserve unauthenticated gateway support when no key is configured.

## Capabilities

### Modified Capabilities

- `live-routing-gateway-auth`: bind the resolved key to live-routing requests and refuse redirects.

## Impact

Only the live-routing HTTP client and its tests change. No dependencies are added, and no key is included in request payloads, logs, or receipts.

## Evidence boundary

- KNOWN: `live_routing._client()` currently follows redirects and does not resolve the gateway key; `credentials_store.resolve_api_key()` is the existing resolver.
- INFERRED: disabling redirects prevents the Authorization header from reaching any redirect target.
- NOT AVAILABLE: production gateway logs confirming the historical 401 response.

## Acceptance criteria

- A resolved key is sent as a Bearer credential to the initial gateway request.
- A redirect target receives no request or credential, and the existing blocked-surface error remains free of the key.
- With no resolved key, the client sends no Authorization header.
