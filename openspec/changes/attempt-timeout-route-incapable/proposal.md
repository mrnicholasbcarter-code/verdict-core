# Change: attempt timeouts must not mark a route incapable machine-wide (#1567)

## Why
A route that times out on one attempt is recorded as route-incapable for every verdict
process on the machine. In #1572, one run was blocked by route cooling from such an entry and a
second run lost two routes to 885 s attempt timeouts recorded as category `upstream`. Parallel
runs also share one health cache, so a write from one run can cool routes for all the others.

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
- **KNOWN** (read 2026-12-15): `ProbeResult` carries a category in `health_cache.py`; the cache is shared by all processes on the machine; #1572 run records show 885 s timeouts and a route-cooling block.
- **INFERRED:** timeouts reach the cache through `session_feedback.py` category mapping; exact lines are confirmed by task 1.1.
- **NOT AVAILABLE:** a measured rate of false route cooling across a full week of runs.

## Acceptance criteria
- An attempt timeout in one run does not cool the route for another run (`test_two_runs_share_cache_without_cross_cooling`).
- Provider-reported failures keep machine-wide scope (`test_provider_failure_keeps_machine_scope`).
- Two processes writing the cache at once lose no entries (`test_parallel_writers_do_not_lose_entries`).
- A corrupt cache file never reports a route healthy (`test_corrupt_file_is_unknown_not_healthy`).
