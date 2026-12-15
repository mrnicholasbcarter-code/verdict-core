# Tasks: run deadline checkpoint (#1566)

## 1. Implementation
- [x] 1.1 Add `checkpoint` to `EVENT_TYPES` in `verdict/orchestration/contracts.py`.
- [x] 1.2 In the run loop's deadline path, after the cancelled node tasks are awaited,
      call `DagRuntime._checkpoint` for each node that was in flight.
      Test: `tests/test_orch_deadline_checkpoint.py::test_deadline_checkpoints_owned_file_on_node_branch`.
- [x] 1.3 `_checkpoint` stages with `changed_files`, keeps owned paths only, re-adds them
      with `-f`, commits only when something is staged, and never raises.
      Tests: `::test_deadline_checkpoint_commits_owned_files_only`,
      `::test_an_owned_ignored_file_is_checkpointed_with_the_rest`,
      `::test_every_in_flight_node_gets_its_own_checkpoint`.
- [x] 1.4 Record each checkpoint, and each failed one, on a bounded `checkpoint` event.
      Tests: `::test_deadline_records_checkpoint_sha_in_event_log`,
      `::test_a_failed_checkpoint_is_recorded_and_the_run_stays_blocked`.
- [x] 1.5 Prove delivery still refuses the real checkpointed deadline run.
      Test: `::test_the_checkpointed_deadline_run_is_still_refused_by_delivery`.
- [ ] (post-merge) On the operator's installed main, a real `verdict orchestrate` run that hits its deadline with a node mid-attempt leaves a commit with that node's owned files on its node branch and a `checkpoint` event with the same SHA in `events.jsonl`, and `verdict deliver` refuses the run.
