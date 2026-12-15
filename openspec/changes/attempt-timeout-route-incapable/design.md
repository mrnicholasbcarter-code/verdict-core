# Design: attempt timeouts and the route health cache

## Context
Verified facts (read on main 8c7b3441 and `runs-1572/`, 2026-12-15). Line numbers are as of
that commit and will move; `tasks.md` names symbols instead.
- The classifier returns `category="timeout", action="REROUTE", scope="route"` with a default
  cooldown of 120 s (`verdict/orchestration/recovery.py:464-473`). `stalled` is a separate
  classifier category (`recovery.py:452-456`).
- A failure reaches two stores, both machine-wide, through two selector methods:
  1. `record_session_failure` (`eligibility.py:2235`) writes the shared health cache.
     `session_feedback.py:107-113` accepts route scope, `:38` maps `timeout`, `:39` maps
     `stalled` to the same cache category, `:157-174` builds a `ProbeResult`, and `:191`
     writes it through `merge_and_save`.
  2. `record_failure` (`eligibility.py:2210`) stores `route:<id>` at `:2223` and persists at
     `:2233` (`_persist`, `:697-709`). The file defaults to
     `$VERDICT_HOME/orchestration-health.json` (`eligibility_report.py:198`).
- Callers of those two methods:
  - worker attempt: `runtime.py:2783-2792` (cache) and `:2812-2813` (state file);
  - planner: `run.py:584-590` (cache) and `:612-613` (state file);
  - reviewer: `review.py:674` (state file only). It sets `stop_reason="timeout"` when the
    detail contains "timed out" (`:713`) and classifies at `:715`.
- A run-only cooldown already exists. `cool_for_run` (`eligibility.py:2206-2208`) stores
  `now + seconds` as an absolute timestamp under `route:<id>` or `prefix:<id prefix>`, in
  memory only. It is read in one place, during selection (`:954-958`), where the reason is
  hard-coded as `cooldown:serve_denied` (`:957`). Serve denials use it today
  (`runtime.py:2672-2680`).
- The pre-dispatch recheck is `dispatch_blocker` (`eligibility.py:813-841`). It reloads the
  cache (`:825`), merges persisted cooldowns (`:826-833`), calls `_active_cooldown` (`:838`)
  and blocks on a negative cache lookup (`:840`). `_active_cooldown` (`:844`) reads only the
  persisted state. Neither reads the run map. Callers: `runtime.py:1402` and `:1926` and
  `review.py:606` through the wrapper at `contracts.py:1144`, and `eligibility.py:1993`.
- `verdict/intelligence.py:2226-2230` sits in `_offload_free_tier` (`:2071`), called from
  `:1136`, `:1983` and `:2522`. It drops routes with a negative shared-cache lookup. It is
  reached through `IntelligenceService`, built in `gate.py:177` and `api.py:910`; no module
  under `verdict/orchestration/` imports it.
- The health cache cannot express run scope. `HealthEntry` (`health_cache.py:484-541`) and
  `ScopedCooldown` (`:988-1005`) have no run or owner field. The only trace of the run is a
  hashed provenance digest (`session_feedback.py:136-139`). The cache holds one entry per
  route (`health_cache.py:2148`).
- The health cache already serializes writers across processes. `_acquire_cache_lock` uses
  `fcntl.flock` (`health_cache.py:181-207`); `save` (`:1653-1660`) and `merge_and_save`
  (`:1726-1743`) lock, reload and publish through `_private_atomic_write` (`:1372`, mkstemp,
  fsync, `os.replace`). Every writer found in `verdict/` goes through one of the two.
- Tests of that lock: `tests/test_orch_session_feedback.py:274` and
  `tests/test_health_cache.py:2589` use two `HealthCache` objects in one process. The
  fork-based tests found (`tests/test_prove_at_rest_agentic_budget.py:148`,
  `tests/test_verified_model_refresh.py:1232`) assert lock ownership, not that two writers
  keep both entries.
- Corrupt file: writers fail closed (`_load` raises `HealthCacheError`,
  `health_cache.py:1527-1531`). The admission reader fails open: it returns empty `:absent`
  evidence on `OSError` or `ValueError` (`verdict/admission.py:386-389`). It never emits
  positive entries (`:395-396`), so a corrupt file cannot report a route healthy; what it
  loses is the negative entries.
- The selector state file has no cross-process lock: `_persist` holds a thread lock only and
  does not reload before writing (`eligibility.py:697-709`).

## Goals / Non-Goals
Goals: stop one attempt's timeout cooling a route for other runs, whichever of the three
callers saw it; keep the route cooled inside the run that saw the timeout; let a work node
repeat its only eligible route once after a timeout, as #1567 asks; guard the existing health
cache write lock with a test that uses real processes.
Non-goals are listed at the end.

## Decisions
1. A `timeout` failure is evidence about one attempt, not about the route. The change is made
   in the selector, so the worker, planner and reviewer call sites need no edit:
   - `record_failure` SHALL store a `timeout` failure in the run map under `route:<id>` and
     SHALL NOT write or persist the state file for it.
   - `record_session_failure` SHALL NOT write a `timeout` failure to the shared health cache
     and SHALL report it as not recorded.
   - `dispatch_blocker` SHALL block a route whose `route:<id>` key, or a matching `prefix:`
     key, in the run map has not expired. This also makes serve-denial run cooldowns block at
     the recheck; today they block only at selection.
   - The reason reported for a run-map cooldown SHALL name its cause; `:957` no longer
     reports every entry as `serve_denied`. The run map holds only an expiry today
     (`eligibility.py:522`), so it SHALL keep the cause next to the expiry.
   - Expiry: the stored value is the `now` passed by the caller at failure time plus
     `failure.cooldown_seconds` (120 s unless the failure carries a retry hint). Selection
     and `dispatch_blocker` compare it with the `now` they are called with. Nothing is
     written to disk, so the cooldown ends with the process.
   - The `cooldown` run event (`runtime.py:2819-2826`) is unchanged, so receipts still show
     the cooldown.
2. The gate is the classifier category: `failure.category == "timeout"`. It is not the cache
   category, because `stalled` maps to the cache category `timeout`
   (`session_feedback.py:39`). Moved to run scope: `timeout` only. Unchanged, still
   machine-wide: `stalled`, `transport_temporary`, `upstream_temporary`, `empty_output`,
   `no_final_answer`, `malformed_response`, `model_mismatch`, `bad_request`, `gone`,
   `unsupported`, `model_unavailable`, model-scoped `permission` and `quota_exhausted`, and
   provider-scope `rate_limited`, `authentication` and `payment_required`. `stalled` is left
   alone on purpose: no run evidence covers it.
3. No schema field is added and `HEALTH_CACHE_SCHEMA_VERSION` stays `"1"`
   (`health_cache.py:60`). Rejected alternative: add a run field to `HealthEntry` and filter
   on read. It needs every reader to filter, it lets a per-run timeout replace the route's
   single entry, and a version bump would hide the whole cache from the strict reader at
   `verified_models.py:726-729`.
4. Behaviour on a corrupt health cache file is not changed. Writers keep failing closed and
   the admission reader keeps failing open as described under Context.
5. `verdict/intelligence.py` is not changed. Its route cooling is off the launch path: the
   selector, `dispatch_blocker` and the runtime do not call it. It reads only the shared
   cache, so once `timeout` stops being written there it sees no timeout from any run. Not
   traced: whether a worker's model calls through `verdict serve` reach it. If they do, a
   worker still running on a route that timed out for another node keeps being served; the
   selector stops new launches on that route.
6. A work node whose only eligible route timed out repeats it once (#1567's second acceptance
   test). On main a timed-out route joins the node's tried set (`runtime.py:1583`, the
   `tried` set is `run.excluded_routes`, `:1162`), reselection excludes it (`:1268`), the short
   cooldown wait skips tried routes (`:1321`), and the node fails closed with
   `no eligible model` (`:1346-1350`). The change is in `DagRuntime._drive` only:
   - When selection returns no route, the runtime SHALL select once more with the node's
     timed-out routes allowed again: routes whose latest entry in the node's history
     (`runtime.py:2827-2835`) has outcome `timeout` and that the node has not repeated.
     Every other exclusion stays: the node's other tried routes, its excluded pools,
     admission exclusions (serve denials included), health, pool and provider cooldowns and
     the pre-dispatch recheck.
   - The route's run cooldown (decision 1) still applies. The node waits for it with the
     existing short wait (`max_cooldown_wait_seconds`, 120 s, `runtime.py:222`); if it cannot
     wait within that bound, it fails closed as today.
   - When that selection picks a timed-out route, the runtime SHALL emit a `controller` event
     with `phase="timeout_repeat"`, the route, the attempt that timed out and
     `reason="only_eligible_route"`, and SHALL record the route as repeated for the node (a
     new `NodeRun` field). A route is repeated at most once per node, so a second timeout on
     it leaves the node failing closed.
   - The repeat counts against `max_attempts_per_node` (4 by default, `runtime.py:215`,
     checked at `:1171`) and the run deadline, so attempts stay bounded.
   - Planner and reviewer are unchanged: they fail over to another route and stop when none
     is left. #1567 is about a story's attempts, which are work nodes.
   Why it is safe: the repeat lifts only the node's own exclusion of a route after a
   `timeout`, never an admission exclusion, and #1567's evidence (comments of 2026-12-14)
   shows a later attempt on the same story finishing after the first hit the 900 s ceiling
   under load. Rejected alternative: repeat without a per-route limit; a route that times
   out twice for one node would then use up the whole attempt limit.

### Non-goals
- Do not weaken health checks or probes.
- Do not clear the cache or mark any route healthy by hand.
- Do not change `route_denied` handling or the run deadline. Four of run 1's seven
  reassignments were `route_denied`; they are a separate problem.
- Do not change dispatch behaviour on a corrupt cache file. The proof store has the same
  fail-open class in #1497; no open issue was found for the health cache reader.
- Do not add a cross-process lock to the selector state file. No open issue was found for
  it; once timeouts stop being written there this change no longer depends on it.

## Risks / Trade-offs
- A timeout that is really a dead route is now found by the next probe or by each run
  separately, not shared from one attempt.
- The run map is in memory, so a restarted run forgets a timeout cooldown. The window is
  120 s by default.
- In-run cooling across worker, planner and reviewer holds only if they share one selector
  object. Under `verdict orchestrate` they do: the selector built at `cli.py:938` is passed
  to the reviewer (`cli.py:1010`), to the run (`cli.py:1069`) and on to the planner
  (`run.py:1248`). The delivery review entry (`deliver_review.py:51-52`) takes its selector
  from a factory argument that was not traced. Task 1.4 asserts the orchestrate case.
- Serve-denial run cooldowns start blocking at the pre-dispatch recheck (decision 1). This
  matches the `serve-denial-recovery` design, which says the run map is consulted where
  persisted cooldowns are.
- The active change `bod-304-session-failure-feedback` requires classified availability
  failures to reach the health cache. After task 1.3 a `timeout` no longer does; when both
  changes are archived, the `route-health` requirement is the narrower rule for `timeout`.
- A repeat (decision 6) can spend another full attempt, up to the 900 s ceiling, on a slow
  route. The per-route limit, the node's attempt limit and the run deadline bound it.
- Route admission is a slow lane: every task needs independent review, exact-head CI and a
  human-visible design reference to this change.

## Test strategy
- Offline unit tests only, with an isolated `VERDICT_HOME` and fixture terminals; no live or
  paid provider calls. Each task names its tests.
- Two selectors sharing one health cache file and one state file stand in for two runs
  (`test_two_runs_share_stores_without_cross_cooling`).
- The write-lock guard uses real spawned processes, not two objects in one process, because
  the existing tests of that lock do the latter (Context).
- Fixtures cannot establish live proof. Live evidence belongs to each implementing story's
  definition of done, not to this design.

## Security / trust implications
- A route's health is never raised by this change; one failure category stops being shared
  across runs. No new file, field or writer is added to a shared store.

## Routing / context / memory implications
- Routes stop cooling machine-wide on single-attempt timeouts. Inside the run the route still
  cools for the same duration. Provider-reported failures still cool routes machine-wide, so
  rate-limit protection is unchanged.

## Migration / rollback
- No data migration. Existing `timeout` entries in both stores are read as before and expire
  on their own. Rollback is reverting the story PRs.

## ADR impact
No ADR is changed or needed. The change narrows where one failure category is recorded,
inside the existing health cache (`docs/guides/health-cache.md`) and the selector's
cooldowns; it adds no store.
