# Change: attempt timeouts must not mark a route incapable machine-wide (#1567)

## Why
Across both #1572 runs, three attempt timeouts were recorded as `cooldown` events with
`category: timeout, scope: route`, each for 120 s: run 1 has one (seq 25, claude-opus-4-8),
run 2 has two (seq 55 claude-sonnet-4-6, seq 105 claude-opus-4-6). Each attempt ended at
about 885 s, under the 900 s attempt ceiling.

On main a `timeout` failure is written to two machine-wide stores, so one slow attempt on a
large task cools the route for every other run on the machine:
- the shared health cache (`session_feedback.py:107-113` accepts it at route scope,
  `:38` maps the category, `:157-174` records it inside `merge_and_save` at `:191`);
- the selector state file (`runtime.py:2812-2813` calls `selector.record_failure`,
  `eligibility.py:2223` and `:2233` persist it). That file defaults to
  `$VERDICT_HOME/orchestration-health.json` (`eligibility_report.py:198`); it is not per run.

This change does not explain why run 1 ended BLOCKED. Run 1 had seven reassignments: one
`timeout`, one `verification_failed`, one `permit_denied` and four `route_denied`
(`serve_denied:runtime_truth_absent`). Its receipt says
`node deliver_github_surface_extension not VALIDATED (final_state=RUNNING)` and its last
event says `run deadline exceeded`. The four `route_denied` reassignments are untouched by
this change. Run 2 has no receipt, so its outcome is unknown.

## What Changes
- A failure classified `timeout` cools its route for the current run only, in the selector's
  existing in-memory run map (`eligibility.py:2206-2208`), for `failure.cooldown_seconds`
  (120 s when the worker gives no retry hint, `recovery.py:468`).
- A `timeout` failure is no longer written to the shared health cache or to the selector
  state file.
- The pre-dispatch recheck honours the run map, so the route is still not launched again
  inside the run while it cools.
- A multiprocess regression test guards the health cache's existing write lock.

## Not in this change
- No health check or probe is weakened.
- The cache is not cleared and no route is marked healthy by hand.
- No change to route admission order, tier policy or provider capacity limits.
- No change to any failure category other than `timeout` (see design, decision 2).
- No change to `route_denied` handling or to the run deadline.
- No health cache schema change (see design, decision 3).
- No change to what dispatch does when the health cache file is corrupt (see design,
  decision 4).
- No lock is added to the selector state file (see design, non-goals).

## Capabilities

### New Capabilities

- `route-health`: how attempt outcomes become route health evidence, and how the shared cache
  is written.

## Impact
- Code (later stories): `verdict/orchestration/runtime.py` (failure path, `:2783-2826`),
  `verdict/orchestration/eligibility.py` (`cool_for_run`, `dispatch_blocker`). Route cooling
  in `verdict/intelligence.py:2226-2230` reads the health cache and needs no change once
  timeouts stop being written there.
- Tests: new `tests/test_health_attempt_timeout.py`, new
  `tests/test_health_cache_concurrency.py`.
- Risk tier: high. This touches route admission, so it is a slow-lane change.
- Related: #1567 (this change), #1572 (the story whose runs supplied the evidence),
  #1557 and #1562 (parent context of #1567), #1497 (same fail-open class in the proof store).

## Evidence boundary
- **KNOWN** (read 2026-12-15, main 8c7b3441 and `runs-1572/`):
  - Run 1 (`runs-202623`): one timeout cooldown, seq 25, 120 s. Receipt outcome BLOCKED.
    Seven reassignments as listed under Why.
  - Run 2 (`runs-212742`): two timeout cooldowns, seq 55 and seq 105, 120 s each. Six
    reassignments: three `route_denied`, two `timeout`, one `permit_denied`.
  - All three timeouts report `session_feedback recorded=True` (run 1 seq 24; run 2 seq 54
    and 104), so they reached the shared health cache.
  - Both write paths named under Why, and the default path of the selector state file.
  - The health cache already serializes writers across processes (design, context).
- **INFERRED:** a second run active inside one of the 120 s windows would have been refused
  that route. The two runs did not overlap, so no event shows a cross-run refusal; the claim
  rests on the code path only.
- **NOT AVAILABLE:**
  - The outcome of run 2: it has no `receipt.json` and no `run_finished` event.
  - A measured rate of false route cooling across a full week of runs.
  - What the pre-dispatch recheck does when the health cache file is corrupt
    (`eligibility.py:825` reloads it; the caller's handling was not traced).

## Acceptance criteria
- A `timeout` in one run does not cool the route for another run sharing the same health
  cache and selector state file (`test_two_runs_share_stores_without_cross_cooling`).
- Inside the run, the route is neither selected nor launched until the cooldown expires
  (`test_timeout_cools_route_for_this_run`, `test_predispatch_recheck_honours_run_cooldown`).
- A `timeout` writes nothing to either shared store
  (`test_timeout_writes_neither_shared_store`).
- Provider-reported failures keep machine-wide scope
  (`test_provider_failure_keeps_machine_scope`).
- Processes writing the health cache at once lose no entries
  (`test_parallel_process_writers_do_not_lose_entries`).
