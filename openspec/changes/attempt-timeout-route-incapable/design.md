# Design: attempt timeouts and the route health cache

## Context
Verified facts (read on main 8c7b3441 and `runs-1572/`, 2026-12-15):
- The classifier returns `category="timeout", action="REROUTE", scope="route"` with a default
  cooldown of 120 s (`verdict/orchestration/recovery.py:464-473`).
- That failure is written to two stores, both machine-wide:
  1. The shared health cache. `session_feedback.py:107-113` accepts route scope, `:38` maps
     `timeout`, `:157-174` builds a `ProbeResult` with `failure_scope` and
     `negative_ttl_seconds`, and `:191` writes it through `merge_and_save`.
  2. The selector state file. `runtime.py:2812-2813` calls `selector.record_failure`;
     `eligibility.py:2223` stores `route:<id>` and `:2233` calls `_persist`
     (`:697-709`). The file defaults to `$VERDICT_HOME/orchestration-health.json`
     (`eligibility_report.py:198`).
- Readers: `eligibility.py:837-841` (pre-dispatch recheck) blocks on a state-file cooldown or
  a negative cache lookup; `verdict/intelligence.py:2226-2230` drops routes with a negative
  cache lookup.
- A run-only cooldown already exists: `cool_for_run` (`eligibility.py:2206-2208`, in memory
  only) is read during selection at `:954-958`. Serve denials use it today
  (`runtime.py:2672-2680`). The pre-dispatch recheck does not read it.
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
Goals: stop one attempt's timeout cooling a route for other runs; keep the route cooled
inside the run that saw the timeout; guard the existing health cache write lock with a test
that uses real processes.
Non-goals are listed at the end.

## Decisions
1. A `timeout` failure is evidence about one attempt, not about the route. The runtime SHALL
   cool the route through `cool_for_run` for `failure.cooldown_seconds` (120 s unless the
   worker supplies a retry hint) and SHALL NOT call `record_session_failure` or
   `record_failure` for it. The `cooldown` run event is still emitted, so receipts keep
   showing it. The pre-dispatch recheck SHALL also read the run map.
2. Only the classifier category `timeout` changes. These route-scope categories keep their
   current machine-wide recording: `stalled`, `transport_temporary`, `upstream_temporary`,
   `empty_output`, `no_final_answer`, `malformed_response`, `model_mismatch`, `bad_request`,
   `gone`, `unsupported`, `model_unavailable`, and model-scoped `permission` and
   `quota_exhausted`. Provider-scope `rate_limited`, `authentication` and `payment_required`
   are unchanged. `stalled` shares the cache category `timeout`
   (`session_feedback.py:39`) and is left alone on purpose: no run evidence covers it.
3. No schema field is added and `HEALTH_CACHE_SCHEMA_VERSION` stays `"1"`
   (`health_cache.py:60`). Rejected alternative: add a run field to `HealthEntry` and filter
   on read. It needs every reader to filter, it lets a per-run timeout replace the route's
   single entry, and a version bump would hide the whole cache from the strict reader at
   `verified_models.py:726-729`.
4. Behaviour on a corrupt health cache file is not changed. Writers keep failing closed and
   the admission reader keeps failing open as described under Context.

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
- Route admission is a slow lane: every task needs independent review, exact-head CI and a
  human-visible design reference to this change.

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
No ADR is changed. The change records a decision under the existing route-health design.
