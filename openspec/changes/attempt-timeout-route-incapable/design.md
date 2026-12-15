# Design: attempt timeouts and the route health cache

## Verified facts (read on main 8c7b3441)
- `verdict/orchestration/health_cache.py:787` `ProbeResult` carries a `category` string. The
  cache is shared by every verdict process on the machine; route cooling reads it before
  dispatch.
- `verdict/orchestration/session_feedback.py` maps worker session outcomes to cache
  categories and writes them through `HealthCache.record`.
- Run evidence (`#1572`): one run was BLOCKED by route cooling that came from a machine-wide
  negative entry, and a second run lost two routes to 885 s attempt timeouts recorded as
  category `upstream`.

## Decision
1. An attempt timeout is evidence about one attempt, not about the route. It SHALL be recorded
   under its own category (`attempt_timeout`) with run-local scope and a short expiry, and
   route cooling SHALL ignore it for other runs.
2. Only probe results and provider-reported failures (HTTP status, capacity evidence) keep
   machine-wide scope.
3. Writers to the cache SHALL hold the cache's existing cross-process lock around the
   read-modify-write, and a corrupt or unreadable file SHALL fail closed (route treated as
   unknown, never as healthy).

## Non-goals
- Do not weaken health checks or probes.
- Do not clear the cache or mark any route healthy by hand.
- Do not change route admission order or tier policy.

## Risk
Route admission is a slow lane: every task below needs independent review, exact-head CI and
a human-visible design reference to this change.
