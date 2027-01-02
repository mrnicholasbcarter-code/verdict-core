# Tasks

## 1. Selection

- [x] 1.1 Move only to stronger routes and stop when none qualifies. Verify: `test_two_rejected_attempts_move_the_node_to_a_stronger_route`, `test_the_story_stops_when_no_stronger_route_qualifies`, `test_the_strongest_route_failing_is_the_end`, `test_the_level_follows_the_strongest_rejected_work`, `test_rejected_top_tier_work_ends_the_node_whatever_the_finding`.
- [x] 1.2 Keep capacity, tier and tool rules during escalation. Verify: `test_no_escalation_reaches_a_pay_per_token_top_tier_route`, `test_escalation_capacity_limit_applies_to_the_top_tier_only` and the other escalation tests in `tests/test_orch_eligibility.py` and `tests/test_orch_escalation.py`.

## 2. Carry-over

- [x] 2.1 Save and restore each node's progress. Verify: `test_a_killed_run_keeps_failures_routes_and_level`, `test_a_worker_killed_after_the_escalated_send_is_not_repeated`, `test_a_cleared_block_keeps_the_level_and_the_attempt_limit`, `test_a_route_that_failed_stays_excluded_after_a_crash`, `test_attempts_saved_before_escalation_state_was_kept_still_resume`, `test_an_unreadable_saved_attempt_blocks_the_story`.
- [x] 2.4 Reapply current capacity policy and keep terminal blocks across a crash. Verify: `test_a_restored_level_uses_the_current_top_tier_capacity_policy`, `test_a_terminal_block_survives_a_crash_until_it_is_cleared`, `test_a_resume_from_saved_progress_applies_the_current_capacity_policy`, `test_one_clear_block_releases_every_stopped_node_it_reported`.
- [x] 2.2 Keep earlier workers out of the review. Verify: `test_a_replaced_worker_cannot_review_after_a_restart`.
- [x] 2.3 Document it. Verify: `docs/guides/worker-handoffs.md`.

## 3. Live check

- [ ] (post-merge) 3.1 On installed main, confirm one real escalation is recorded with its reason. Verify: the story's `handoff` entries.
