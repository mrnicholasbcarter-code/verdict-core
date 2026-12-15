# Tasks: attempt timeouts and the route health cache

Each task is one PR. Tests live in `tests/` and are named in full. Both test files are new.
All source edits in group 1 are in `verdict/orchestration/eligibility.py`. Order matters:
1.1 lands first so 1.2 never leaves a timed-out route launchable inside its run.

## 1. Attempt timeouts stay in the run
- [ ] 1.1 Make `dispatch_blocker` (`eligibility.py:813`) block a route whose `route:<id>` or
      matching `prefix:` key in the run map has not expired, and make the run-map reason
      (`:957`) name its cause. Callers are unchanged: `runtime.py:1402` and `:1926`,
      `review.py:606` (through `contracts.py:1144`), `eligibility.py:1993`.
      Tests (new `test_health_attempt_timeout.py`):
      `::test_predispatch_recheck_honours_run_cooldown`,
      `::test_predispatch_recheck_honours_prefix_run_cooldown`,
      `::test_run_cooldown_expires_at_recheck`.
- [ ] 1.2 In `record_failure` (`eligibility.py:2210`), store a failure whose classifier
      category is `timeout` in the run map for `failure.cooldown_seconds` and do not persist
      it. Every other category is unchanged.
      Tests: `test_health_attempt_timeout.py::test_timeout_not_persisted_to_state_file`,
      `::test_timeout_cools_route_for_this_run`, `::test_timeout_cooldown_expires`,
      `::test_other_route_scope_failure_still_persisted`.
- [ ] 1.3 In `record_session_failure` (`eligibility.py:2235`), do not write a failure whose
      classifier category is `timeout` to the shared health cache. Key on the classifier
      category, not the cache category, so `stalled` is still written.
      Tests: `test_health_attempt_timeout.py::test_timeout_not_written_to_health_cache`,
      `::test_stalled_failure_still_recorded_machine_wide`,
      `::test_provider_failure_keeps_machine_scope`,
      `::test_two_runs_share_stores_without_cross_cooling`.
- [ ] 1.4 [independent] Tests only, no source change expected. Prove the planner path
      (`run.py:584-613`) and the reviewer path (`review.py:674`, `:713`) keep a timeout in
      the run, and that the reviewer uses the run's selector object.
      Tests: `test_health_attempt_timeout.py::test_planner_timeout_stays_in_run`,
      `::test_reviewer_timeout_stays_in_run`,
      `::test_reviewer_shares_the_run_selector`.

## 2. Concurrency regression guard
- [ ] 2.1 [independent] Tests only, no source change. Several spawned processes each record a
      different route through `merge_and_save`; every entry is present afterwards.
      Tests (new `test_health_cache_concurrency.py`):
      `::test_parallel_process_writers_do_not_lose_entries`.
