# Design: attempt timeouts and the route health cache

## Context
Verified facts (read on main 8c7b3441 and `runs-1572/`, 2026-12-15). Line numbers are as of
that commit and will move; `tasks.md` names symbols instead.
- The classifier returns `category="timeout", action="REROUTE", scope="route"` with a default
  cooldown of 120 s (`verdict/orchestration/recovery.py:464-473`). `stalled` is a separate
  classifier category (`recovery.py:452-456`).
- That `timeout` category is wider than "the attempt hit its own deadline": it is returned
  when the terminal's `stop_reason` is `timeout` or when its error text contains "timeout"
  or "timed out" anywhere (`recovery.py:464-466`), so a status-less provider error such as
  "connect timed out" is a `timeout` too.
- When an attempt's own deadline passes, every executor and the whole-call bound write one
  of two exact forms:
  - error `timeout`: the CLI executor's cut (`executors.py:487-491`, `stop_reason` empty),
    `DirectGatewayExecutor` (`executors.py:1618`; its httpx client timeout is the attempt
    budget, `:1605`), OpenCode when the attempt budget is spent or cut
    (`executor_opencode.py:1665`, `:1674`, `:1734`, `:1810-1813`) and the whole-call bound
    in `bounded_executor_call` (`controller_operations.py:401-405`), which the worker and
    planner calls go through;
  - `stop_reason` `timeout`: ACP (`acp_executor.py:639-643`, error
    `timeout: the attempt deadline passed`). ACP writes that same terminal when a setup
    request (`initialize`, `session/new`, `session/set_config_option`) does not answer
    within its setup timeout (30 s by default, `acp_client.py`), because `_map_result`
    sends every `FailureKind.TIMEOUT` to that branch whatever its stage. A setup timeout is
    not the attempt ceiling: the agent never started the turn.
  The reviewer's own deadline gives the detail `ocr review timed out` exactly
  (`review.py:626`, `:851`); `_classify_failure` turns any detail containing "timed out" into
  `stop_reason="timeout"` (`review.py:713`), including its idle cut
  (`ocr review timed out: no progress for ...`, `:857`).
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
Goals: stop one attempt's own deadline cooling a route for other runs, whichever of the three
callers saw it, while a provider error that only mentions a timeout stays shared; keep the
route cooled inside the run that saw the timeout; let a work node repeat its only eligible
route once after a timeout, as #1567 asks; guard the existing health cache write lock with a
test that uses real processes.
Non-goals are listed at the end.

## Decisions
1. An attempt that hit its own deadline (an attempt-ceiling timeout, decision 2) is evidence
   about one attempt, not about the route. The change is made in the selector, so the
   worker, planner and reviewer call sites need no edit:
   - `record_failure` SHALL store an attempt-ceiling timeout in the run map under
     `route:<id>` and SHALL NOT write or persist the state file for it.
   - `record_session_failure` SHALL NOT write an attempt-ceiling timeout to the shared
     health cache and SHALL report it as not recorded.
   - `dispatch_blocker` SHALL block a route whose `route:<id>` key, or a matching `prefix:`
     key, in the run map has not expired. This also makes serve-denial run cooldowns block at
     the recheck; today they block only at selection.
   - The reason reported for a run-map cooldown SHALL name its cause: serve denials keep
     `cooldown:serve_denied` and attempt-ceiling timeouts report `cooldown:attempt_timeout`
     (`:957` reports every entry as `serve_denied` today). The run map holds only an expiry
     (`eligibility.py:522`), so it SHALL keep the cause next to the expiry.
   - Expiry: the stored value is the `now` passed by the caller at failure time plus
     `failure.cooldown_seconds` (120 s unless the failure carries a retry hint). Selection
     and `dispatch_blocker` compare it with the `now` they are called with. Nothing is
     written to disk, so the cooldown ends with the process.
   - The `cooldown` run event (`runtime.py:2819-2826`) is unchanged, so receipts still show
     the cooldown.
2. The gate is the executor's attempt-ceiling signal, not the `timeout` category. A new
   field `attempt_ceiling: bool = False` is added at the end of `FailureClassification`
   (`contracts.py:608-619`); a defaulted last field keeps every positional construction
   working, and no event or receipt serializes the whole object. The classifier SHALL set
   it, with `category="timeout"`, only when the terminal's `stop_reason` is `timeout` or its
   error is exactly `timeout`, the two forms listed under Context. Any other error text
   that contains "timeout" or "timed out" stays `category="timeout"` with
   `attempt_ceiling=False` and is recorded machine-wide as today, because it can come from a
   dead route. `OpenCodeReviewer._classify_failure` SHALL set `stop_reason="timeout"` only
   for its own deadline detail `ocr review timed out`; its idle cut, like a worker's
   `stalled`, and any provider text keep today's classification and scope.
   `ACPExecutor._map_result` SHALL return a setup-stage timeout (stage in `_SETUP_STAGES`)
   with `stop_reason` empty and an error that names the stage
   (`timeout: acp setup <stage> did not answer`), so an agent that never answers
   `initialize` stays a text-matched timeout, shared machine-wide, and never qualifies for
   the repeat in decision 6. Its own-deadline timeout during the turn keeps
   `stop_reason="timeout"`. Moved to run
   scope: attempt-ceiling timeouts only. Unchanged, still machine-wide: text-matched
   `timeout`, `stalled` (it maps to the cache category `timeout`,
   `session_feedback.py:39`, so the gate cannot be the cache category either),
   `transport_temporary`, `upstream_temporary`, `empty_output`, `no_final_answer`,
   `malformed_response`, `model_mismatch`, `bad_request`, `gone`, `unsupported`,
   `model_unavailable`, model-scoped `permission` and `quota_exhausted`, and provider-scope
   `rate_limited`, `authentication` and `payment_required`. `stalled` is left alone on
   purpose: no run evidence covers it. Rejected alternative: a new classifier category such
   as `attempt_timeout`. Every table keyed on categories (`session_feedback.py:30-44`,
   `eligibility.py:87`, `receipt.py:1082-1083`) and the receipts would change with it.
3. No schema field is added and `HEALTH_CACHE_SCHEMA_VERSION` stays `"1"`
   (`health_cache.py:60`). Rejected alternative: add a run field to `HealthEntry` and filter
   on read. It needs every reader to filter, it lets a per-run timeout replace the route's
   single entry, and a version bump would hide the whole cache from the strict reader at
   `verified_models.py:726-729`.
4. Behaviour on a corrupt health cache file is not changed. Writers keep failing closed and
   the admission reader keeps failing open as described under Context.
5. `verdict/intelligence.py` is not changed. Its route cooling is off the launch path: the
   selector, `dispatch_blocker` and the runtime do not call it. It reads the shared cache to
   cool routes (`:2226-2230`) and writes route negatives for its own retryable admit-path
   errors (`:2494-2520`: invalid provider response, `http 429`, `JSONDecodeError`,
   `route cooling before dispatch`, `quota_exhausted`). None of those is a timeout, so this
   change needs no edit there. Not traced: whether a worker's model calls through `verdict serve`
   reach it. If they do, a worker still running on a route that timed out for another node
   keeps being served; the selector stops new launches on that route.
6. A work node whose only eligible route hit the attempt ceiling repeats it once (#1567's
   second acceptance test). On main a timed-out route joins the node's tried set
   (`runtime.py:1583`, the `tried` set is `run.excluded_routes`, `:1162`), reselection
   excludes it (`:1268`), the short
   cooldown wait skips tried routes (`:1321`), and the node fails closed with
   `no eligible model` (`:1346-1350`). The change is in `DagRuntime._drive` only:
   - When selection returns no route, the runtime SHALL select once more with the node's
     ceiling-timed-out routes allowed again: routes on which this node's attempt was an
     attempt-ceiling timeout (decision 2), kept in a new `NodeRun` field when the failure is
     recorded (`runtime.py:2827-2835`), and that the node has not repeated.
     Every other exclusion stays: the node's other tried routes, its excluded pools,
     admission exclusions (serve denials included), health, pool and provider cooldowns and
     the pre-dispatch recheck.
   - That selection uses the plain path (`_select_with_stats`) even when
     `allow_reroute_confirmations` is on (`runtime.py:1275-1295`): the route already ran
     for this node, so it needs no confirmation and spends none of the node's confirmation
     batch.
   - The route's run cooldown (decision 1) still applies. The repeat has its own one-time
     wait for it, separate from the node's short wait (`waited_once`, `runtime.py:1163`,
     `:1315`, `:1343`, which is used at most once per node and never reset), bounded by
     `max_cooldown_wait_seconds` (120 s, `runtime.py:222`). An attempt-ceiling cooldown is
     120 s unless the failure carries a retry hint, so it fits; if the remaining cooldown is
     longer than the bound, the node fails closed as today.
   - When that selection picks a timed-out route, the runtime SHALL emit a `controller` event
     with `phase="timeout_repeat"`, the route, the attempt that timed out and
     `reason="only_eligible_route"`, and SHALL record the route as repeated for the node (a
     new `NodeRun` field). A route is repeated at most once per node, so a second timeout on
     it leaves the node failing closed.
   - The repeat counts against `max_attempts_per_node` (4 by default, `runtime.py:215`,
     checked at `:1171`) and the run deadline, so attempts stay bounded.
   - Planner and reviewer are unchanged: they fail over to another route and stop when none
     is left. #1567 is about a story's attempts, which are work nodes.
   - A node whose only eligible route stalled (no output for the idle bound) or failed with
     a text-matched timeout is not repeated: those keep the per-node exclusion and their
     machine-wide scope (non-goals).
   Why it is safe: the repeat lifts only the node's own exclusion of a route after an
   attempt-ceiling timeout, never an admission exclusion, and #1567's evidence (comments of
   2026-12-14) shows a later attempt on the same story finishing after the first hit the 900 s
   ceiling under load. Rejected alternative: repeat without a per-route limit; a route that
   times out twice for one node would then use up the whole attempt limit.

### Non-goals
- Do not weaken health checks or probes.
- Do not repeat a node's only eligible route after a `stalled` attempt or a text-matched
  timeout; only the attempt ceiling is evidence about load rather than the route.
- Do not bound worker starts across processes (#1567's title). The operator runs one
  orchestration at a time (pump cap 1, #1567 comment of 2026-12-14 20:28); a cross-process
  limiter needs its own change and its own evidence.
- Do not clear the cache or mark any route healthy by hand.
- Do not change `route_denied` handling or the run deadline. Four of run 1's seven
  reassignments were `route_denied`; they are a separate problem.
- Do not change dispatch behaviour on a corrupt cache file. The proof store has the same
  fail-open class in #1497; no open issue was found for the health cache reader.
- Do not add a cross-process lock to the selector state file. No open issue was found for
  it; once timeouts stop being written there this change no longer depends on it.

## Risks / Trade-offs
- A route that is really dead but only ever hits the attempt ceiling is now found by the
  next probe or by each run separately, not shared from one attempt. A dead route that
  reports itself (a connect error, any provider text mentioning a timeout, a status code)
  is still shared, because only the ceiling signal moves to run scope (decision 2).
- If an executor added later reports its own deadline in a third form, that timeout stays
  machine-wide until the classifier learns the form: the safe direction. The opposite
  case is not safe: an executor that writes one of the two ceiling forms for something
  other than its attempt deadline would move that failure to run scope. ACP's setup
  timeout is such a case today, and decision 2 changes it. Task 1.0 pins the forms each
  current executor writes, setup timeouts included.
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
  failures to reach the health cache. After task 1.3 an attempt-ceiling timeout no longer
  does; when both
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
- The classifier tests feed each executor's own deadline terminal and a text-only timeout
  (`connect timed out`, no status) and check `attempt_ceiling` on both
  (`test_ceiling_signal_set_only_by_attempt_deadline`,
  `test_text_matched_timeout_stays_machine_wide`).
- The repeat tests drive `DagRuntime._drive` with a fake clock and a one-route ladder,
  including a node that already used its short wait
  (`test_repeat_waits_even_after_an_earlier_cooldown_wait`).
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
