# Tasks

## 1. Blocking prerequisites

- [ ] 1.1 Verify the signal contract. Owner: implementer. Source: `expected_keys`, validation and signal definitions in `verdict/decision_signals/contracts.py` and `verdict/decision_signals/openjev.py` at the pinned base. Timing: before code changes. Pass: exactly one key exists for each named signal, its range is recorded, and larger values mean more of the named property. Stop: any mismatch or undefined polarity blocks implementation and returns the change to design.
- [ ] 1.2 Verify the call path. Owner: implementer. Source: callers of the signal client and of planner prompt assembly at the pinned base. Timing: before code changes. Pass: the existing result and mode can reach prompt assembly in process without another call. Stop: otherwise block and return to design.
- [ ] 1.3 Verify the invariant reading in design decision 11. Owner: change reviewer, with operator escalation for a policy conflict. Source: AGENTS.md, `tests/test_admission.py` and `tests/test_decision_signals_advisory.py`. Timing: before code changes. Pass: explicit recorded approval that prompt hints do not violate the candidate-only rule. Stop: rejection or no recorded decision blocks implementation.
- [ ] 1.4 Verify the M0 record. Owner: story owner. Source: MASTER-PLAN.md §2B and its referenced evidence. Timing: before merge. Pass: revision, sample size, value, metric method and eligibility rules are recorded, and the method can be applied to current receipts. Stop: a missing or non-comparable field blocks merge; do not estimate or reconstruct a value.

## 2. Hint rendering and planner integration

- [ ] 2.1 Add the pure renderer with the fixed template, contract keys, three-significant-digit formatting, whole-hint omission and 512-byte limit.
- [ ] 2.2 Add the optional prompt-assembly input in `verdict/orchestration/planner.py`, with an empty default that preserves the current prompt bytes.
- [ ] 2.3 Pass the existing signal result from the caller confirmed in 1.2. Render only in ADVISORY mode, once per planning operation, and reuse the text when the base prompt is rebuilt.
- [ ] 2.4 Test and verify rendering and integration. Owner: implementer. Source: focused pytest output for the exact change SHA. Timing: before review. Pass: tests cover valid values, missing values, booleans, non-numeric and non-finite values, oversized output, SHADOW, unknown mode, byte-identical no-hint prompts and reuse across repair rounds. Stop: any failure or uncovered case blocks review.

## 3. Regression proof

- [ ] 3.1 Test and verify zero added calls. Owner: implementer. Source: a call-counting test double around signal and planner transports. Timing: before review. Pass: hinted and unhinted cases with the same planner responses make equal numbers of calls to each transport. Stop: any added call blocks merge.
- [ ] 3.2 Test and verify unchanged boundaries. Owner: implementer. Source: `tests/test_admission.py`, `tests/test_decision_signals_advisory.py`, and focused planner and replan tests. Timing: before review. Pass: candidate sets and order, plan validation, persisted event shapes and replan reading are unchanged. Stop: any difference blocks merge.
- [ ] 3.3 Verify repository gates. Owner: implementer; the independent reviewer checks the evidence. Source: focused pytest, ruff check and format, strict mypy, reachability, lint gates, documentation links and `git diff --check`. Timing: on the final pre-merge SHA. Pass: every command exits zero. Stop: a failed, skipped or stale result blocks merge.

## 4. Rollout and acceptance

- [ ] 4.1 Verify the measurement plan. Owner: story owner. Source: the M0 record from 1.4 and the comparison rule in the design. Timing: before merge. Pass: the start rule, minimum sample, eligibility and exclusion reasons are recorded before any result is read. Stop: an incomplete plan blocks merge.
- [ ] (post-merge) 4.2 Verify rollout. Owner: operator. Source: installed revision, active mode and one run's existing signal and call evidence. Timing: after installation and before sample collection. Pass: the installed revision contains the change, mode is ADVISORY, usable signals are recorded and no additional signal call occurs. Stop: do not start the sample; use the rollback path if a call was added.
- [ ] (post-merge) 4.3 Verify acceptance: First-attempt node pass rate against M0 baseline. Owner: story owner, with independent review. Source: verified run receipts and the M0 record. Timing: when the predeclared sample is complete. Pass: the rate is strictly above M0, eligible nodes at least equal the M0 sample, and all exclusions are reported. Stop: missing evidence leaves the story open; a completed sample at or below M0 fails acceptance and triggers rollback.
