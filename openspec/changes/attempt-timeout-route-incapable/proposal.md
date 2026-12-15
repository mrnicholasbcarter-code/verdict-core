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
- the selector state file (`eligibility.py:2223` and `:2233` persist it). That file defaults
  to `$VERDICT_HOME/orchestration-health.json` (`eligibility_report.py:198`); it is not per
  run.

Three callers reach those stores through the selector:

| Caller | Health cache | State file |
|---|---|---|
| Worker attempt, `runtime.py:2783-2792` and `:2812-2813` | yes | yes |
| Planner, `run.py:584-590` and `:612-613` | yes | yes |
| Reviewer, `review.py:674` (maps "timed out" to `timeout` at `:713`) | no | yes |

This change does not explain why run 1 ended BLOCKED. Run 1 had seven reassignments: one
`timeout`, one `verification_failed`, one `permit_denied` and four `route_denied`
(`serve_denied:runtime_truth_absent`). Its receipt says
`node deliver_github_surface_extension not VALIDATED (final_state=RUNNING)` and its last
event says `run deadline exceeded`. The four `route_denied` reassignments are untouched by
this change. Run 2 has no receipt, so its outcome is unknown.

## What Changes
All three callers are covered, because the change is made once in the selector they share.
- The selector's `record_failure` (`eligibility.py:2210`) puts a failure whose classifier
  category is `timeout` in the in-memory run map (`:2206-2208`) and does not persist it.
- The selector's `record_session_failure` (`eligibility.py:2235`) does not write a `timeout`
  failure to the shared health cache.
- The pre-dispatch recheck `dispatch_blocker` (`eligibility.py:813`) reads the run map, so
  the route is not launched again inside the run while it cools.
- The test is the classifier category, not the cache category: `stalled` shares the cache
  category `timeout` (`session_feedback.py:39`) and stays machine-wide.
- A multiprocess regression test guards the health cache's existing write lock.
- A work node whose only eligible route timed out sends its next attempt to that route once,
  after the run cooldown, and the run logs the repeat (design, decision 6).

## How this maps to #1567's acceptance
#1567 asks for two tests. Read on main 8c7b3441:
- "Attempt 1 times out on route A, attempt 2 selects a different eligible route": this
  already holds for the node. After a timeout `DagRuntime._drive` adds the route to the
  node's `excluded_routes`, and reselection passes them as `exclude_routes`. This change
  keeps that and also keeps the route cooled for the run's other nodes while it cools.
- "Only route A is eligible: still dispatch and log the repeat": not met on main. The node's
  excluded routes stay excluded, and the cooldown wait in `DagRuntime._drive` skips routes
  the node already tried, so the node fails closed with `no eligible model`. Decision 6 of
  the design adds it: one repeat of a timed-out route per node, only when no other route is
  eligible, after the run cooldown, logged, and inside the node's attempt limit. #1567's
  evidence supports it: after a first attempt hit the 900 s ceiling under load, a later
  attempt on the same story finished.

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
- No change to `verdict/intelligence.py` (see design, decision 5).

## Capabilities

### New Capabilities

- `route-health`: how attempt outcomes become route health evidence, and how the shared cache
  is written.

## Impact
- Code (later stories): `verdict/orchestration/eligibility.py` (`record_failure`,
  `record_session_failure`, `dispatch_blocker`, and the reason label at `:957`) and, for the
  repeat only, `DagRuntime._drive` in `verdict/orchestration/runtime.py`. The failure call
  sites in `runtime.py`, `run.py` and `review.py` need no edit.
- Tests: new `tests/test_health_attempt_timeout.py`, new
  `tests/test_health_cache_concurrency.py`.
- Risk tier: high. This touches route admission, so it is a slow-lane change.
- Docs (later stories): `docs/guides/worker-session-feedback.md` says real availability
  failures become shared health cache records; task 1.3 updates it to say a `timeout` stays
  in the run.
- Related: #1567 (this change), #1572 (the story whose runs supplied the evidence),
  #1557 and #1562 (parent context of #1567), #1497 (same fail-open class in the proof store).
- Related active changes: `bod-304-session-failure-feedback` (its requirement "Durable
  real-terminal availability feedback" projects classified availability failures into the
  health cache; this change takes `timeout` out of that projection) and
  `serve-denial-recovery` (its design says the run map is consulted where persisted
  cooldowns are; today that holds at selection only, and decision 1 makes it hold at the
  pre-dispatch recheck too).

## Evidence boundary
- **KNOWN** (read 2026-12-15, main 8c7b3441 and `runs-1572/`):
  - Run 1 (`runs-202623`): one timeout cooldown, seq 25, 120 s. Receipt outcome BLOCKED.
    Seven reassignments as listed under Why.
  - Run 2 (`runs-212742`): two timeout cooldowns, seq 55 and seq 105, 120 s each. Six
    reassignments: three `route_denied`, two `timeout`, one `permit_denied`.
  - All three timeouts report `session_feedback recorded=True` (run 1 seq 24; run 2 seq 54
    and 104), so they reached the shared health cache.
  - The write paths in the table under Why, and the default path of the selector state file.
  - The run map is read only during selection (`eligibility.py:954-958`); the pre-dispatch
    recheck (`:813-841`) does not read it.
  - The health cache already serializes writers across processes (design, context).
- **INFERRED:** a second run active inside one of the 120 s windows would have been refused
  that route. The two runs did not overlap, so no event shows a cross-run refusal; the claim
  rests on the code path only.
- **NOT AVAILABLE:**
  - The outcome of run 2: it has no `receipt.json` and no `run_finished` event.
  - A measured rate of false route cooling across a full week of runs.
  - Run evidence of a planner or reviewer timeout: all three recorded timeouts are worker
    attempts. Those two callers are in scope from the code alone.
  - Whether the delivery review entry (`deliver_review.py:51-52`) gets the same selector
    object as the run. Under `verdict orchestrate` it does (`cli.py:938`, `:1010`, `:1069`).
  - Whether a worker's model calls through `verdict serve` reach the route cooling in
    `verdict/intelligence.py:2226-2230` (design, decision 5).
  - What the pre-dispatch recheck does when the health cache file is corrupt
    (`eligibility.py:825` reloads it; the caller's handling was not traced).

## Acceptance criteria
- A `timeout` in one run does not cool the route for another run sharing the same health
  cache and selector state file (`test_two_runs_share_stores_without_cross_cooling`).
- Inside the run, the route is neither selected nor launched until the cooldown expires
  (`test_timeout_cools_route_for_this_run`, `test_predispatch_recheck_honours_run_cooldown`).
- A `timeout` writes nothing to either shared store, from the worker, planner or reviewer
  path (`test_timeout_not_persisted_to_state_file`, `test_timeout_not_written_to_health_cache`,
  `test_planner_timeout_stays_in_run`, `test_reviewer_timeout_stays_in_run`).
- A `stalled` failure is still recorded machine-wide
  (`test_stalled_failure_still_recorded_machine_wide`).
- Provider-reported failures keep machine-wide scope
  (`test_provider_failure_keeps_machine_scope`).
- Processes writing the health cache at once lose no entries
  (`test_parallel_process_writers_do_not_lose_entries`).
- #1567: after a timeout on route A the node's next attempt goes to another eligible route
  (`test_next_attempt_avoids_timed_out_route`); when only A is eligible the node repeats A
  once, after its run cooldown, and the run logs the repeat
  (`test_only_eligible_timed_out_route_repeats_once_and_logs`); a second timeout on A for the
  same node is not repeated (`test_second_timeout_on_repeated_route_fails_closed`).
