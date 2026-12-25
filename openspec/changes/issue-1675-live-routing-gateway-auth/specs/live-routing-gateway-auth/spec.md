# Spec Delta

## ADDED Requirements

### Requirement: Live-routing requests authenticate safely with the gateway

The live-routing HTTP client SHALL use the resolved gateway API key as a Bearer authorization header when a key is available. It SHALL NOT follow HTTP redirects. If no key is available, requests SHALL remain unauthenticated.

#### Scenario: Authenticated request encounters a redirect

- GIVEN a resolved gateway API key
- WHEN a live-routing request reaches a gateway that responds with a redirect
- THEN the request SHALL include the Bearer key at the original gateway
- AND the redirect target SHALL receive no request or key
- AND the operation SHALL report a blocked live surface without exposing the key

#### Scenario: Gateway key is not configured

- GIVEN no resolved gateway API key
- WHEN live-routing sends an HTTP request
- THEN the client SHALL omit the Authorization header
