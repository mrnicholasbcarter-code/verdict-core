# Tasks

## 1. Limits

- [x] 1.1 Derive limits from the verified size label and refuse unusable sizes before any write. Verify: `tests/test_story_size_policy.py`.
- [x] 1.2 Accept `size:L` at intake and draft every accepted size. Verify: `tests/test_build_issue_reads.py`, `tests/test_spec_draft_state.py`.

## 2. Durability

- [x] 2.1 Keep earlier ledgers' limits, deadline and bytes. Verify: `test_an_older_ledger_keeps_its_limits_deadline_and_bytes`.
- [x] 2.2 Count draft calls and time across attempts, including returned and crashed ones. Verify: the drafting tests in `tests/test_story_size_policy.py`.
- [x] 2.3 Reserve each step's longest time before it starts. Verify: `test_a_crash_in_any_step_is_charged_the_time_that_step_may_take`.
- [x] 2.4 Refuse a size label the operator did not apply. Verify: `test_only_the_operator_may_set_the_size`.

## 3. Live check

- [ ] (post-merge) 3.1 On installed main, bind one new labelled story and confirm its `story_bound` entry holds the limits for its size. Verify: that ledger entry.
