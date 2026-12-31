# Tasks

## 1. Durable handoff model

- [x] 1.1 Identify the authoritative checkpoint, execution context, dependency, ownership, evidence and review sources for the workflow. Verify: the sources named in `HandoffBook` and `docs/guides/worker-handoffs.md`.
- [x] 1.2 Define versioned coordinator and worker records with complete recovery context, stable identities, revisions and explicit blockers. Verify: `test_a_fresh_session_reads_the_whole_job_from_the_record`.
- [x] 1.3 Implement durable conditional writes and compatible record loading with fail-closed handling for incomplete or unsupported records. Verify: `test_a_stale_revision_is_not_saved`, `test_an_unsupported_record_blocks_the_run_and_is_not_rewritten`.
- [x] 1.4 Test record round trips, revision conflicts, missing fields and unsupported versions using a fresh session without conversation history. Verify: `tests/test_story_handoff.py`, records section.

- [x] 1.5 Test the repository/story-digest/run/node key, complete worker context, missing fields, stale budgets, expiry and absence of secrets or private reasoning after restart. Verify: `test_a_missing_field_refuses_the_history`, `test_records_hold_no_secrets`, `test_an_unpaid_attempt_cannot_dispatch`.

## 2. Assignment and dispatch protection

- [x] 2.1 Implement authoritative HEAD, approved scope, evidence and dependency validation before worker association and again before dispatch authorization. Verify: `test_assignment_and_dispatch_check_the_real_state`.
- [x] 2.2 Implement atomic ownership acquisition, replacement and revocation with non-reusable integer generations and conditional revision updates. Verify: `test_one_owner_at_a_time_and_generations_never_repeat`.
- [x] 2.3 Bind assignment and dispatch authorization to validated context and dependency versions within an atomic consistency boundary. Verify: `test_assignment_and_dispatch_check_the_real_state`.
- [x] 2.4 Enforce current ownership and generation at worker mutation and effect execution boundaries. Verify: `test_a_replaced_worker_can_neither_dispatch_nor_deliver`.
- [x] 2.5 Test stale HEAD, changed scope, missing evidence and missing, unresolved, failed, superseded or unverifiable dependencies at both assignment and dispatch. Verify: `test_assignment_and_dispatch_check_the_real_state`, `test_an_unfinished_dependency_blocks_its_dependent`.
- [x] 2.6 Test concurrent claims, replacement races, generation exhaustion and stale-worker attempts to mutate state or perform effects. Verify: the same tests as 2.2 and 2.4, plus `test_an_exhausted_generation_blocks`.

- [x] 2.7 Test that a new coordinator fences its predecessor across different children for acceptance, dependency decisions and integration. Verify: `test_a_replaced_coordinator_cannot_accept_or_integrate_any_node`.

## 3. Restart recovery and effect safety

- [x] 3.1 Persist logical operation identities and execution intents before effects and record outcomes with proof references. Verify: `test_a_finished_effect_is_adopted_and_an_unfinished_one_is_retried`.
- [x] 3.2 Implement deduplication and authoritative outcome reconciliation while blocking automatic retries for ambiguous effects. Verify: `test_an_unknown_outcome_is_never_retried`.
- [x] 3.3 Implement fresh-session recovery that reconstructs the next safe action from durable state and reconciles outstanding ownership and operations. Verify: `test_a_killed_coordinator_resumes_without_repeating_finished_work`.
- [x] 3.4 Test coordinator termination and worker replacement before execution, after an effect but before acknowledgment, and after outcome persistence; verify one logical effect per operation. Verify: the same test, which kills the coordinator process at three points.
- [x] 3.5 Test concurrent recovery and unavailable reconciliation sources; verify unresolved work remains blocked without duplicate dispatch. Verify: `test_an_accepted_result_needs_its_run_events_and_proof`, `test_a_replaced_coordinator_cannot_accept_or_integrate_any_node`.

## 4. Independent review and parent reconciliation

- [x] 4.1 Bind independent reviewer identity and verdict to the exact result, execution context and evidence. Verify: `test_review_of_the_exact_result_verifies_every_child_once`.
- [x] 4.2 Implement conditional, idempotent parent checkpoint updates carrying verified proof references and outstanding blockers. Verify: the same test.
- [x] 4.3 Implement recovery of interrupted parent updates without losing concurrent changes or duplicating proof entries. Verify: the kill during review in the restart test.
- [x] 4.4 Test self-review rejection, changed results, invalid evidence, rejected reviews and successful independent approval. Verify: `test_a_producer_cannot_review_its_own_result`, `test_a_rejection_stays_until_an_operator_clears_it`.
- [x] 4.5 Test interruption and replay of parent updates; verify completed work has valid review proof and unresolved blockers remain visible. Verify: `test_a_killed_coordinator_resumes_without_repeating_finished_work`, `test_a_failed_worker_is_replaced_and_a_blocked_node_reaches_the_parent`.

- [x] 4.6 Test stable review IDs, lost acknowledgments, conflicting verdicts, and changed result, context or evidence between validation and conditional completion. Verify: `test_evidence_changed_after_review_is_not_verified`, `test_a_later_rejection_withdraws_the_approval`.

## 5. Rollout and operational verification

- [x] 5.1 Document supported execution boundaries, blocked-work reconciliation, migration safeguards and rollback procedures. Verify: `docs/guides/worker-handoffs.md`.
- [x] 5.2 Run an end-to-end restart exercise and verify recovery, dispatch rejection, independent review and parent checkpoint evidence against the acceptance criteria. Verify: the restart, moved-checkout and clear-block tests, which run the real story loop with test workers.
- [ ] (post-merge) 5.3 Verify rollout with a controlled coordinator restart and worker replacement; confirm the recovered next action, operation count, proof references and blockers in the live workflow. Verify: the ledger of a real story that was stopped and resumed.
