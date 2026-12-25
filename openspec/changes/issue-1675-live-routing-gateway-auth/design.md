# Design: Live-routing gateway authentication

## Context

Live-routing currently creates an httpx client without the resolved gateway API key and with default redirect following. Authenticated gateways therefore reject requests (reported as 401 `AUTH_002`), while following redirects risks forwarding authorization credentials away from the configured gateway.

## Goals / Non-Goals

### Goals

- Authenticate live-routing HTTP requests with the existing resolved gateway key.
- Refuse redirects at the shared live-routing client boundary.
- Keep no-key behavior unchanged.

### Non-Goals

- Change any other module's gateway or credential handling.
- Add dependencies or change request payloads, logs, or receipts.

## Decisions

- Resolve `credentials_store.resolve_api_key()` lazily in `_client()` and add a Bearer header only for a non-empty key.
- Construct the client with `follow_redirects=False`; retain existing call-site error handling.
- Test initial request authentication and target non-delivery using local HTTP servers, and test header presence/absence without network access.

## Risks / Trade-offs

Disabling redirects means a gateway endpoint that relies on redirects now returns the existing live-surface failure instead of transparently following the redirect. This is intentional: fail closed to ensure credentials do not cross the gateway boundary.

## Security / trust implications

The resolved key is used only as an HTTP Authorization header on the initial request. Automatic redirect following is disabled; the regression test verifies the target server receives no request. The key is not placed in payloads, logs, or receipts, and the error string is tested not to contain it.

## Routing / context / memory implications

Only the live-routing HTTP client behavior changes. No route-selection, context-lift, memory, acceptance, or credential-store logic is changed.

## Migration / rollback

No migration is required. Reverting this isolated client change restores current unauthenticated, redirect-following behavior. Gateways without a resolved key continue to receive requests with no Authorization header.

## ADR impact

No ADR is needed: this change uses the existing gateway-key resolver and client factory, and introduces no new architecture or dependencies.
