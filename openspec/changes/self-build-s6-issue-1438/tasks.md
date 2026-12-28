# Tasks

## 1. Proof runner and CLI

- [x] 1.1 Add `SelfBuildProof` with doctor pre-check, story run, closeout status, consecutive selection, and unauthorized-merge refusal.
- [x] 1.2 Add `verdict self-build-proof` with `--issue`, `--consecutive`, `--fault`, and `--output`.
- [x] 1.3 Write `SELF_BUILD_PROOF.md` with commands, formulas, limitations, recovery, and reviewer sign-off.

**Verification**: `tests/test_self_build_proof.py` covers doctor fail-closed, report generation, consecutive selection, assisted labeling, fault drills, and merge refusal.

## 2. S06 metrics

- [x] 2.1 Implement the ten metric formulas and document them in the proof report.
- [x] 2.2 Fail closed on missing `issue_created_at` or intervention counts; leave missing timestamps and tokens null.
- [x] 2.3 Exclude injected-fault attempts from failed-attempt tokens and first-pass retry detection.
- [x] 2.4 Aggregate consecutive runs.

**Verification**: `tests/test_s06_metrics.py` asserts known-input formulas, nulls, fail-closed errors, injected-fault exclusion, and three-run aggregation.

## 3. Fault injection harness

- [x] 3.1 Implement `planner_timeout` as a real deadline plus SIGKILL.
- [x] 3.2 Implement `worker_crash` as SIGKILL of a live pid.
- [x] 3.3 Implement `ci_failure` through `VERDICT_S06_CI_FAILURE`.
- [x] 3.4 Implement `network_partition` by occupying then releasing the serve port.
- [x] 3.5 Label receipts and evidence with `fault_injected` and `fault_type`.

**Verification**: `tests/test_s06_faults.py` and `tests/test_s06_receipt_fault_type.py` kill real processes, flip the CI env, bind a real port, and project receipt labels.

## 4. Proof-mode flags

- [x] 4.1 Add `--proof-mode`, `--fault`, and `--measurement-output` to `verdict orchestrate`.
- [x] 4.2 Add `--proof-mode` and `--measurement-output` to `verdict closeout run`.

**Verification**: `tests/test_s06_proof_mode.py` checks that proof-mode flags fail closed without the required inputs and accept a complete metrics file.

## 5. Live proof

- [ ] (post-merge) 5.1 Run `verdict self-build-proof` on installed main for consecutive eligible stories and record independent confirmation.

**Verification**: post-merge live run on installed main; fixture tests are not live proof.
