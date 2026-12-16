# Tasks: run deadline checkpoint (#1566)

## 1. Implementation
- [x] 1.1 Add `checkpoint` to `EVENT_TYPES` in `verdict/orchestration/contracts.py`.
- [x] 1.2 In the run loop's deadline path, after the cancelled node tasks are awaited,
      call `DagRuntime._checkpoint` for each node that was in flight.
      Test: `tests/test_orch_deadline_checkpoint.py::test_deadline_checkpoints_owned_file_on_node_branch`.
- [x] 1.3 `_checkpoint` stages with `changed_files`, keeps only owned paths staged,
      commits only when something is staged, and never raises.
      Tests: `::test_deadline_checkpoint_commits_owned_files_only`,
      `::test_an_owned_ignored_file_is_checkpointed_with_the_rest`,
      `::test_every_in_flight_node_gets_its_own_checkpoint`.
- [x] 1.4 Record each checkpoint, and each failed one, on a bounded `checkpoint` event.
      Tests: `::test_deadline_records_checkpoint_sha_in_event_log`,
      `::test_a_failed_checkpoint_is_recorded_and_the_run_stays_blocked`.
- [x] 1.5 Prove delivery still refuses the real checkpointed deadline run.
      Test: `::test_the_checkpointed_deadline_run_is_still_refused_by_delivery`.
- [x] 1.6 Keep the checkout of a node the deadline cancels after its worker returned.
      Test: `::test_a_node_cancelled_after_its_worker_returned_keeps_its_work`.
- [x] 1.7 Never name, when staging, an owned path the worker deleted in its own commit.
      Test: `::test_a_worker_committed_deletion_does_not_lose_the_checkpoint`.
- [x] 1.8 Record a worker's own commit with `worker_committed` and the branch head.
      Test: `::test_a_worker_commit_with_nothing_left_is_recorded_as_the_checkpoint`.
- [x] 1.9 Read changed paths with `-z`.
      Tests: `::test_a_non_ascii_owned_path_is_checkpointed`,
      `::test_an_owned_path_git_would_quote_is_checkpointed`.
- [x] 1.10 Remove a stale `index.lock` before staging and record it.
      Test: `::test_a_stale_index_lock_from_a_killed_git_does_not_fail_the_checkpoint`.
- [x] 1.11 List the checkpoint's changes with `--no-renames`.
      Test: `::test_an_uncommitted_rename_keeps_both_halves`.
- [x] 1.12 Compare the head with the commit the checkout was created on, recorded on
      `NodeRun`. Test: `::test_a_node_with_two_dependencies_is_not_marked_worker_committed`.
- [x] 1.13 Keep the checkout when the deadline lands in the failure path's salvage.
      Test: `::test_a_deadline_during_salvage_of_a_failed_attempt_keeps_its_work`.
- [x] 1.14 Skip a checkout that carries an ADR-056 quarantine marker (needs #1452).
      Test: `::test_a_quarantined_checkout_is_never_checkpointed`.
- [x] 1.15 Unstage unowned paths by pathspec and decide what to commit without a file
      list. Test: `::test_a_change_list_longer_than_the_git_output_limit_is_checkpointed_whole`.
- [x] 1.16 Remove only a lock older than the deadline; record a removal even with nothing
      else to save. Tests: `::test_a_lock_newer_than_the_deadline_is_left_and_the_failure_recorded`,
      `::test_a_removed_stale_lock_is_recorded_even_with_nothing_to_save`.
- [x] 1.17 Record a skipped quarantined checkout as `acp_worker_quarantined`.
      Test: `::test_a_quarantined_checkout_is_never_checkpointed`.
- [x] 1.18 Take the deadline instant for lock checks after every cancelled task has
      ended. Test: `::test_a_lock_left_by_a_git_the_cancel_killed_is_removed`.
- [x] 1.19 List the event's files after unstaging, limited to owned paths, and count
      them with `--shortstat`.
      Tests: `::test_a_list_cut_exactly_at_an_entry_boundary_is_still_counted_whole`,
      `::test_unowned_churn_does_not_push_the_owned_files_out_of_the_event`.
- [ ] (post-merge) On the operator's installed main, a real `verdict orchestrate` run that hits its deadline with a node mid-attempt leaves a commit with that node's owned files on its node branch and a `checkpoint` event with the same SHA in `events.jsonl`, and `verdict deliver` refuses the run.
