# Tasks

## 1. Accounting

- [x] 1.1 Add the counters, `debit_move` and its validation. Verify: `tests/test_story_recovery_counters.py`.
- [x] 1.2 Charge and retry from the controller, and stop when a counter is used up. Verify: the retry and crash tests in the same file.

## 2. Evidence

- [x] 2.1 Class drafter, builder and reviewer failures from typed fields. Verify: `test_failures_are_classed_from_typed_fields_never_from_model_text`, `tests/test_spec_draft_builder_failover.py`.
- [x] 2.2 Keep an attempt charged when it met a real defect. Verify: `test_an_attempt_that_met_a_real_defect_is_not_refunded_as_an_outage`.
- [x] 2.3 Stop each model call at the drafting time left, and keep draft state readable after a crash between its two files. Verify: `tests/test_story_size_policy.py`.

## 3. Live check

- [ ] (post-merge) 3.1 On installed main, confirm one real provider failure during drafting is recorded as `debit_move`. Verify: that ledger entry.
