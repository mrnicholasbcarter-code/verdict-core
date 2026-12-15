# Tasks: attempt timeouts and the route health cache

Each task is one PR. Tests live in `tests/` and are named in full. Both test files are new.
Tasks 1.1 to 1.3 edit `verdict/orchestration/eligibility.py`; task 1.5 edits
`verdict/orchestration/runtime.py`. Order matters: 1.1 lands first so 1.2 never leaves a
timed-out route launchable inside its run, and 1.5 needs both.
Code is named by symbol, not line, because line numbers move; the design records the lines
as read on main 8c7b3441.

## 1. Attempt timeouts stay in the run
- [ ] 1.1 Make `EligibilityLadder.dispatch_blocker` block a route whose `route:<id>` or
      matching `prefix:` key in the run map has not expired, and make the run-map reason in
      `EligibilityLadder._assess` (today always `cooldown:serve_denied`) name its cause.
      Callers are unchanged: `DagRuntime._drive` and `DagRuntime._attempt`,
      `OpenCodeReviewer.review` (through `contracts.dispatch_blocker`) and
      `EligibilityLadder._continue_deferred_confirmation`.
      Tests (new `test_health_attempt_timeout.py`):
      `::test_predispatch_recheck_honours_run_cooldown`,
      `::test_predispatch_recheck_honours_prefix_run_cooldown`,
      `::test_run_cooldown_expires_at_recheck`.
- [ ] 1.2 In `EligibilityLadder.record_failure`, store a failure whose classifier category is
      `timeout` in the run map for `failure.cooldown_seconds` and do not persist it. Every
      other category is unchanged.
      Tests: `test_health_attempt_timeout.py::test_timeout_not_persisted_to_state_file`,
      `::test_timeout_cools_route_for_this_run`, `::test_timeout_cooldown_expires`,
      `::test_other_route_scope_failure_still_persisted`.
- [ ] 1.3 In `EligibilityLadder.record_session_failure`, do not write a failure whose
      classifier category is `timeout` to the shared health cache. Key on the classifier
      category, not the cache category, so `stalled` is still written. Update
      `docs/guides/worker-session-feedback.md` to say a `timeout` stays in the run.
      Tests: `test_health_attempt_timeout.py::test_timeout_not_written_to_health_cache`,
      `::test_stalled_failure_still_recorded_machine_wide`,
      `::test_provider_failure_keeps_machine_scope`,
      `::test_two_runs_share_stores_without_cross_cooling`.
- [ ] 1.4 [independent] Tests only, no source change expected. Prove the planner path
      (`plan_with_failover` in `run.py`) and the reviewer path (`OpenCodeReviewer.review` and
      `OpenCodeReviewer._classify_failure`) keep a timeout in the run, and that the reviewer
      uses the run's selector object.
      Tests: `test_health_attempt_timeout.py::test_planner_timeout_stays_in_run`,
      `::test_reviewer_timeout_stays_in_run`,
      `::test_reviewer_shares_the_run_selector`.
- [ ] 1.5 [after 1.1 and 1.2] In `DagRuntime._drive`, when selection returns no route,
      select once more with the node's timed-out, not yet repeated routes allowed again; let
      the existing short cooldown wait cover them; on a pick, emit the `timeout_repeat`
      controller event and record the route as repeated in a new `NodeRun` field. Every other
      exclusion and the attempt limit are unchanged (design, decision 6).
      Tests: `test_health_attempt_timeout.py::test_next_attempt_avoids_timed_out_route`,
      `::test_only_eligible_timed_out_route_repeats_once_and_logs`,
      `::test_second_timeout_on_repeated_route_fails_closed`,
      `::test_repeat_keeps_other_exclusions`.

## 2. Concurrency regression guard
- [ ] 2.1 [independent] Tests only, no source change. Several spawned processes each record a
      different route through `merge_and_save`; every entry is present afterwards.
      Tests (new `test_health_cache_concurrency.py`):
      `::test_parallel_process_writers_do_not_lose_entries`.
