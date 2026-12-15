# Change: attempt timeouts must not mark a route incapable machine-wide (#1567)

## Why
In run #1572 attempt timeouts were written to the route cooldown as `category: timeout, scope: route`
(three events: claude-opus-4-8 for 120 s, claude-sonnet-4-6 and claude-opus-4-6 until the next
hour), and the node was reassigned across seven attempts before the run ended BLOCKED with a node
still RUNNING. The cooldown belongs to the run, but a route is then treated as incapable for the
whole route key, so one slow attempt on a large task removes a route that is healthy for
other work. Whether these timeouts also reach the machine-wide health cache is not yet proven
and is task 1.0.

## What Changes
- Record an attempt timeout under its own category with run-local scope and an expiry.
- Route cooling ignores attempt-timeout entries that belong to other runs.
- Serialize health cache writes across processes and fail closed on an unreadable cache.

## Not in this change
- No health check or probe is weakened.
- The cache is not cleared and no route is marked healthy by hand.
- No change to route admission order, tier policy or provider capacity limits.

## Capabilities

### New Capabilities

- `route-health`: how attempt outcomes become route health evidence, and how the shared cache
  is written.

## Impact
- Code (later stories): `verdict/orchestration/session_feedback.py`,
  `verdict/orchestration/health_cache.py`, route cooling in `verdict/orchestration/intelligence.py`.
- Risk tier: high. This touches route admission, so it is a slow-lane change.
- Related: #1567, #1572.

## Evidence boundary
- **KNOWN** (read 2026-12-15): #1572 run events hold three `cooldown` records with `category: timeout, scope: route`; the run ended BLOCKED with `node deliver_github_surface_extension not VALIDATED (final_state=RUNNING)` after seven attempts; `session_feedback.py` already writes cache entries through a locked mutate callback.
- **INFERRED:** timeout cooldowns may also be persisted to the shared health cache; task 1.0 must prove or refute this before 1.1 starts.
- **NOT AVAILABLE:** a measured rate of false route cooling across a full week of runs.

## Acceptance criteria
- An attempt timeout in one run does not cool the route for another run (`test_two_runs_share_cache_without_cross_cooling`).
- Provider-reported failures keep machine-wide scope (`test_provider_failure_keeps_machine_scope`).
- Two processes writing the cache at once lose no entries (`test_parallel_writers_do_not_lose_entries`).
- A corrupt cache file never reports a route healthy (`test_corrupt_file_is_unknown_not_healthy`).
