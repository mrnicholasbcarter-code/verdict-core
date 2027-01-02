# Spec Delta: Self-Build S06 proof runner

## Purpose

Prove installed Verdict can run labeled self-build proof, record S06 metrics, and recover from the four named faults.

## ADDED Requirements

### Requirement: SelfBuildProof SHALL run doctor, story lifecycle, and metrics

`verdict self-build-proof` SHALL refuse to start when doctor is not green, SHALL advance each selected issue through `verdict story run`, SHALL read closeout status, and SHALL write measurements plus `SELF_BUILD_PROOF.md`.

#### Scenario: Doctor is not green

- **WHEN** doctor reports unresolved issues
- **THEN** the proof run fails closed and does not start a story

#### Scenario: Single issue proof writes a report

- **WHEN** `verdict self-build-proof --issue 10` completes with recorded evidence
- **THEN** the output directory contains measurements and `SELF_BUILD_PROOF.md` with the command, formulas, limitations, recovery, and a reviewer sign-off section

### Requirement: S06 metrics SHALL follow documented formulas and fail closed

Each proof run SHALL record `issue_to_ready_seconds`, `issue_to_merge_seconds`, `issue_to_done_seconds`, `accepted_work_per_paid_quota`, `free_worker_contribution_pct`, `failed_attempt_tokens`, `first_pass_rate`, `repeated_research_bytes`, `interventions_manual`, and `interventions_authorized`. Missing `issue_created_at` or intervention counts SHALL fail closed. Missing timestamps or token usage SHALL be null, never zero-filled. Injected-fault attempts SHALL be excluded from failed-attempt tokens and first-pass retry detection.

#### Scenario: Known inputs match formulas

- **WHEN** a run records ready one hour after issue creation and a repeated 40-byte research fetch
- **THEN** `issue_to_ready_seconds` is 3600 and `repeated_research_bytes` is 40

### Requirement: S06 faults SHALL be real, labeled, and recoverable

The harness SHALL support `planner_timeout`, `worker_crash`, `ci_failure`, and `network_partition`. Each injection SHALL set `fault_injected: true` and `fault_type`. Recovery SHALL be recorded after the fault is cleared.

#### Scenario: Worker crash labels the fault

- **WHEN** `worker_crash` SIGKILLs a live worker pid
- **THEN** evidence records `fault_injected: true` and `fault_type: worker_crash`, and a recovery probe runs

### Requirement: Autonomous claim SHALL require zero manual interventions

A run SHALL be autonomous only when `interventions_manual == 0`, no DAG or route scope was supplied, authorized approvals are recorded, and any requested fault is labeled.

#### Scenario: Manual intervention labels assisted

- **WHEN** `interventions_manual > 0`
- **THEN** the run is labeled `assisted` and does not count toward repeatability

### Requirement: A run SHALL count only with verified completion

Before classification and aggregation the runner SHALL require story state `done` with `ok` true, a `COMPLETE` receipt of the same run that verifies against its events without repair, and `CLOSEOUT_PASSED` evidence bound to the delivered and merged pull request of that issue. A run that fails any of these SHALL be `failed` or `pending`, never `autonomous` or `assisted`, SHALL report no accepted work, first-pass rate or issue-to-done time, SHALL break repeatability, and SHALL make the command exit with status 2.

#### Scenario: Unfinished or unverified story

- **WHEN** a story waits for checks, has no receipt, has an events digest mismatch or lacks closeout evidence
- **THEN** the run is recorded as `pending`, is not counted as autonomous, and the command exits with status 2

### Requirement: Unauthorized merge SHALL be refused

The proof runner SHALL NOT merge. A merge request without explicit authorization SHALL be refused.

#### Scenario: Merge refused

- **WHEN** the runner finishes a story and merge is not authorized
- **THEN** the result records `refused: true` and `reason: unauthorized_merge`

### Requirement: orchestrate and closeout SHALL accept proof-mode flags

`verdict orchestrate` SHALL accept `--proof-mode`, `--fault`, and `--measurement-output`. `--fault` and `--measurement-output` SHALL require `--proof-mode`. `verdict closeout run --proof-mode` SHALL require a measurements file that contains all ten S06 metric keys.

#### Scenario: Proof-mode flags without proof-mode fail closed

- **WHEN** `verdict orchestrate --fault worker_crash` is requested without `--proof-mode`
- **THEN** the command is blocked
