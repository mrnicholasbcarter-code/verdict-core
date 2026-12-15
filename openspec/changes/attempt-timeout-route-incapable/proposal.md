# Proposal: Attempt timeouts must not be recorded as machine-wide route-incapable

## Problem

When a model attempt ends by timeout (hitting the `ATTEMPT_TIMEOUT_CLAMPED` ceiling of 900s), the failure is currently recorded in a way that can mark the route as "machine-wide route-incapable". This means subsequent attempts for the same story are prevented from using that route even when other eligible routes exist, or the route unnecessarily remains the only option without proper cooldown handling.

The issue manifests as: after a timeout on route A, attempt 2 may still go to route A (even when other routes are eligible), or conversely, route A may be permanently excluded from consideration.

## Scope

- `verdict/orchestration/intelligence.py` — the `record_failure` path in `_decision_from_admit`
- `verdict/orchestration/health_cache.py` — the health cache store and its fcntl locking
- No changes to the model provider layer or external APIs

## High-level approach

1. **Distinct category for attempt timeouts**: When an attempt ends by timeout, record it with a narrow scope (`"route"`) and an explicit `until` expiry time in the health cache, rather than marking it as permanently incapable. The timeout category should have a bounded cooldown that expires, allowing the route to be reconsidered.

2. **Expiry-based cooldown**: Timeout failures should store an `until` timestamp based on the attempt duration, so the cooldown naturally expires after a reasonable period (proportional to the timeout value, capped at a sensible maximum). This replaces any implicit "machine-wide incapable" signal.

3. **Logged repeat dispatch**: When a timeout occurs and only one route remains eligible, the dispatch should log that the repeat is happening because no alternative is available, rather than silently marking the route incapable.

4. **Cross-process health cache locking**: The health cache already uses `fcntl` exclusive locks, but the locking must be respected throughout the full read-modify-write cycle in `merge_and_save` and `record` to prevent concurrent verdict runs from clobbering each other's timeout entries.

## Open questions / design choices

- What should the default cooldown duration be for timeout failures? Options:
  - Fixed at 60s (matching the 5xx timeout backoff base)
  - Proportional to the attempted timeout (e.g., half of the attempted timeout, capped at 15min)
  - Configurable via an environment variable
- Should the cooldown be stored as an `until` timestamp or as `consecutive_failures` + backoff computation? The existing health cache uses `until` for other categories, so consistency suggests using `until`.

## Acceptance criteria (for the test suite)

1. After attempt 1 times out on route A, attempt 2 selects a different eligible route if one exists.
2. If only route A is eligible after a timeout, attempt 2 dispatches to route A and logs the repeat.
3. The timeout entry in the health cache has an `until` timestamp that expires, allowing future attempts to reconsider the route.
4. Concurrent verdict runs do not clobber each other's timeout entries (health cache fcntl locking is effective).