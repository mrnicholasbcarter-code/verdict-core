# Design: attempt timeouts and the route health cache

## Context
Verified facts (read on main 8c7b3441):
- `verdict/orchestration/health_cache.py:787` `ProbeResult` carries a `category` string. The
  cache is shared by every verdict process on the machine; route cooling reads it before
  dispatch.
- `verdict/orchestration/session_feedback.py` maps worker session outcomes to cache
  categories and writes them through `HealthCache.record`.
- Run evidence (`#1572`): cooldowns were recorded as `category: timeout, scope: route`; the first
  run ended BLOCKED with the node still RUNNING after seven attempts.
- `session_feedback.py` already writes cache entries through a locked mutate callback; the
  concurrency requirement therefore starts with an audit of writers, not a new lock.

## Goals / Non-Goals
Goals: stop one attempt's timeout cooling a route for other runs; make shared cache writes safe.
Non-goals are listed at the end.

## Decisions
1. An attempt timeout is evidence about one attempt, not about the route. It SHALL be recorded
   under its own category (`attempt_timeout`) with run-local scope and a short expiry, and
   route cooling SHALL ignore it for other runs.
2. Only probe results and provider-reported failures (HTTP status, capacity evidence) keep
   machine-wide scope.
3. Writers to the cache SHALL hold the cache's existing cross-process lock around the
   read-modify-write, and a corrupt or unreadable file SHALL fail closed (route treated as
   unknown, never as healthy).

### Non-goals
- Do not weaken health checks or probes.
- Do not clear the cache or mark any route healthy by hand.
- Do not change route admission order or tier policy.

## Risks / Trade-offs
A timeout that is really a dead route is now found by the next probe, not by one attempt.
Route admission is a slow lane: every task below needs independent review, exact-head CI and
a human-visible design reference to this change.

## Security / trust implications
- A route's health is never raised by this change; only the scope of one failure kind narrows. An unreadable cache is treated as unknown, not healthy.

## Routing / context / memory implications
- Routes stop cooling on single-attempt timeouts. Provider-reported failures still cool routes machine-wide, so rate-limit protection is unchanged.

## Migration / rollback
- Existing cache entries are read as before. Rollback is reverting the story PRs; stale `attempt_timeout` entries expire on their own.

## ADR impact
No ADR is changed. The change records a decision under the existing route-health design.
