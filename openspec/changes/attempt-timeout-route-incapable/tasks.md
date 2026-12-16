# Tasks: attempt timeouts and the route health cache

Each task is one PR. Tests live in `tests/` and are named in full. Both test files are new.
Task 1.0 edits the classifier (`contracts.py`, `recovery.py`, `review.py`,
`acp_executor.py`), tasks 1.1 to 1.3 edit `verdict/orchestration/eligibility.py` and task 1.5
edits `verdict/orchestration/runtime.py`, all under `verdict/orchestration/`. Order matters: 1.0
lands first because 1.1 to 1.5 key on its flag, 1.1 lands before 1.2 so 1.2 never leaves a
route that hit the ceiling launchable inside its run, and 1.5 needs 1.1 and 1.2.
Code is named by symbol, not line, because line numbers move; the design records the lines
as read on main 8c7b3441.

## 1. Attempt timeouts stay in the run
- [ ] 1.0 Add `attempt_ceiling: bool = False` as the last field of `FailureClassification`.
      In `FailureIntelligence.classify`, set it with `category="timeout"` only when the
      terminal's `stop_reason` is `timeout` or its error is exactly `timeout`; every other
      text-matched timeout keeps `attempt_ceiling=False`. In
      `OpenCodeReviewer._classify_failure`, set `stop_reason="timeout"` only for the detail
      `ocr review timed out`. In `ACPExecutor._map_result`, return a setup-stage timeout
      (stage in `_SETUP_STAGES`) with an empty `stop_reason` and the error
      `timeout: acp setup <stage> did not answer` (design, decision 2).
      Tests (new `test_health_attempt_timeout.py`):
      `::test_ceiling_signal_set_only_by_attempt_deadline` (one case per executor form:
      CLI cut, OpenCode cut and spent budget, `DirectGatewayExecutor`, ACP, the whole-call
      bound), `::test_text_matched_timeout_stays_machine_wide` (status-less
      "connect timed out"), `::test_reviewer_idle_or_provider_timeout_is_not_ceiling`,
      `::test_acp_setup_timeout_is_not_ceiling` (a `FailureKind.TIMEOUT` at `initialize`
      and at `session/new`).
- [ ] 1.1 Make `EligibilityLadder.dispatch_blocker` block a route whose `route:<id>` or
      matching `prefix:` key in the run map has not expired, and make the run-map reason in
      `EligibilityLadder._assess` (today always `cooldown:serve_denied`) name its cause:
      serve denials keep `cooldown:serve_denied`, attempt-ceiling timeouts report
      `cooldown:attempt_timeout`.
      Callers are unchanged: `DagRuntime._drive` and `DagRuntime._attempt`,
      `OpenCodeReviewer.review` (through `contracts.dispatch_blocker`) and
      `EligibilityLadder._continue_deferred_confirmation`.
      Tests (new `test_health_attempt_timeout.py`):
      `::test_predispatch_recheck_honours_run_cooldown`,
      `::test_predispatch_recheck_honours_prefix_run_cooldown`,
      `::test_run_cooldown_expires_at_recheck`, `::test_run_cooldown_reason_names_its_cause`.
- [ ] 1.2 In `EligibilityLadder.record_failure`, store a failure with `attempt_ceiling` set in
      the run map for `failure.cooldown_seconds` and do not persist it. Every other failure,
      text-matched timeouts included, is unchanged.
      Tests: `test_health_attempt_timeout.py::test_timeout_not_persisted_to_state_file`,
      `::test_timeout_cools_route_for_this_run`, `::test_timeout_cooldown_expires`,
      `::test_other_route_scope_failure_still_persisted`.
- [ ] 1.3 In `EligibilityLadder.record_session_failure`, do not write a failure with
      `attempt_ceiling` set to the shared health cache. Key on that flag, not on a category,
      so `stalled` and text-matched timeouts are still written. Update
      `docs/guides/worker-session-feedback.md` to say an attempt that hits its own deadline
      stays in the run.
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
- [ ] 1.5 [after 1.0, 1.1 and 1.2] In `DagRuntime._drive`, keep the routes whose attempt on
      this node hit the ceiling in a new `NodeRun` field. When selection returns no route,
      select once more through `_select_with_stats` (also when
      `allow_reroute_confirmations` is on) with those routes, if not yet repeated, allowed
      again. Give the repeat its own one-time wait for the route's run cooldown, separate from
      `waited_once` and bounded by `max_cooldown_wait_seconds`; fail closed when the cooldown
      left is longer. On a pick, emit the `timeout_repeat` controller event and record the
      route as repeated. Every other exclusion and the attempt limit are unchanged (design,
      decision 6).
      Tests: `test_health_attempt_timeout.py::test_next_attempt_avoids_timed_out_route`,
      `::test_only_eligible_timed_out_route_repeats_once_and_logs`,
      `::test_repeat_waits_even_after_an_earlier_cooldown_wait`,
      `::test_repeat_fails_closed_when_cooldown_exceeds_wait_limit`,
      `::test_second_timeout_on_repeated_route_fails_closed`,
      `::test_repeat_keeps_other_exclusions`,
      `::test_text_matched_or_stalled_only_route_is_not_repeated`,
      `::test_repeat_uses_plain_selection_with_reroute_confirmations_on`.

## 2. Concurrency regression guard
- [ ] 2.1 [independent] Tests only, no source change. Several spawned processes each record a
      different route through `merge_and_save`; every entry is present afterwards.
      Tests (new `test_health_cache_concurrency.py`):
      `::test_parallel_process_writers_do_not_lose_entries`.
