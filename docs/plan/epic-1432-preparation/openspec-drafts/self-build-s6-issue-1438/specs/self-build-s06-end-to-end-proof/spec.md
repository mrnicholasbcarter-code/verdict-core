# Spec Delta: Self-Build S06 — Prove Autonomous Self-Build End-to-End, Fault Recovery and Repeatability

## Purpose

Prove that installed Verdict builds real stories autonomously on its own repository, with fault recovery, repeatability, and measurable outcomes.

## ADDED Requirements

### Requirement: `SelfBuildProof` SHALL execute full pipeline on real stories

A `SelfBuildProof` orchestrator SHALL:
- Accept `--issue <number>` and `--consecutive <n>` arguments
- Run `verdict doctor` to verify installed main health (clean, SHA anchored, green)
- Run `verdict orchestrate --openspec-change <id> --lifecycle --merge-authorized` for each story
- Run `verdict closeout run` (automatic via lifecycle controller)
- Record all evidence, timings, token usage, route selections
- Produce proof report with measurements

#### Scenario: Single story proof run
- **WHEN** `verdict self-build-proof --issue 1234` executes
- **THEN** full pipeline runs autonomously; proof report produced with all measurements

### Requirement: Fault injection SHALL be labeled and controlled

The proof orchestrator SHALL support `--fault <type>` for:
- `planner_timeout`: kill planner process at 300s
- `worker_crash`: SIGKILL worker mid-execution
- `ci_failure`: inject test failure in CI (via environment variable)
- `network_partition`: block `verdict serve` port temporarily
- Each fault SHALL be recorded in receipt and evidence with `fault_injected: true` and fault type
- Injected faults SHALL NOT count as "real" failures in metrics

#### Scenario: Fault injection labeled
- **WHEN** `--fault worker_crash` injected
- **THEN** receipt contains `fault_injected: true`, `fault_type: "worker_crash"`; metrics exclude from real failure rate

### Requirement: Measurements SHALL be recorded per run

Each proof run SHALL record:
- `issue_to_ready_seconds`: issue created → PR ready
- `issue_to_merge_seconds`: issue created → merge commit (if authorized)
- `issue_to_done_seconds`: issue created → closeout `DONE`
- `accepted_work_per_paid_quota`: paid route tokens / accepted work units
- `free_worker_contribution_pct`: % work units on FREE routes
- `failed_attempt_tokens`: tokens on routes that ultimately failed
- `first_pass_rate`: stories completing without retry / total stories
- `repeated_research_bytes`: context bytes re-fetched across retries
- `interventions_manual`: count of manual implementation/coordination interventions
- `interventions_authorized`: count of authorized approvals (ADR-052, risk tier, opt-in)

#### Scenario: Measurement formulas documented
- **WHEN** proof report is generated
- **THEN** each metric includes exact formula and data sources

### Requirement: Autonomous claim SHALL require zero implementation interventions

A run is "fully autonomous" IFF:
- `interventions_manual == 0`
- All authorized approvals pre-recorded (ADR-052 amendment, risk tier, opt-in label)
- No manually supplied DAG, model/provider scope, code, CI repair, delivery, or merge on authorized path
- Fault injection labels present for any injected faults

#### Scenario: Non-autonomous run disqualified
- **WHEN** `interventions_manual > 0`
- **THEN** run labeled `assisted`; does not count toward autonomous claim

### Requirement: Consecutive runs SHALL demonstrate repeatability

`--consecutive <n>` SHALL execute `n` eligible stories sequentially:
- Each story selected automatically (smallest eligible, then next)
- No manual story selection between runs
- Aggregate metrics across all runs
- Any `assisted` run breaks the autonomous streak

#### Scenario: Three consecutive autonomous runs
- **WHEN** `--consecutive 3` completes with all `autonomous`
- **THEN** repeatability demonstrated; aggregate metrics reported

### Requirement: Proof documentation SHALL capture command, limitations, recovery

The proof orchestrator SHALL produce `SELF_BUILD_PROOF.md` with:
- Exact command(s) used for each run
- Limitations discovered (e.g., "ACP executor not default", "high-risk changes gated")
- Recovery procedure for each fault type
- Independent reviewer sign-off

#### Scenario: Proof documentation completeness
- **WHEN** `SELF_BUILD_PROOF.md` is generated after a proof run
- **THEN** it contains exact commands for each run
- **THEN** it lists limitations discovered
- **THEN** it documents recovery procedure for each fault type
- **THEN** it includes independent reviewer sign-off section

## MODIFIED Requirements

### Requirement: `verdict orchestrate` SHALL support proof mode flags

The orchestrate command SHALL accept (for proof runs):
- `--proof-mode`: enables fault injection hooks, detailed measurement emission
- `--fault <type>`: injects labeled fault (passed to lifecycle controller)
- `--measurement-output <path>`: writes measurements JSON for proof report

#### Scenario: Proof mode flags work
- **WHEN** `verdict orchestrate --proof-mode --fault worker_crash --measurement-output /tmp/metrics.json` is run
- **THEN** fault injection hook triggers worker_crash at appropriate point
- **THEN** measurements written to /tmp/metrics.json with all 10 metrics

### Requirement: `verdict closeout` SHALL support proof mode

The closeout command SHALL accept:
- `--proof-mode`: includes measurement data in evidence file

#### Scenario: Closeout proof mode includes measurements
- **WHEN** `verdict closeout run --proof-mode` is called
- **THEN** evidence file includes measurement data from the run
- **WHEN** evidence file is inspected
- **THEN** it contains the 10 measurement fields

## DEPRECATED Requirements

None.

## Verification

- Smallest eligible real story completes autonomously (zero manual interventions)
- Multi-node real story completes autonomously
- Each fault type injected: recovery works, fault labeled, metrics correct
- Unauthorized merge refused (high-risk, no ADR-052 approval, no opt-in)
- Exact-head review/CI verified (receipt SHA chain matches)
- Receipt integrity verified (digest matches events.jsonl)
- Installed main verified (clean, SHA anchored, doctor green)
- Independent confirmation recorded (non-author runs acceptance)
- Freshness window respected (closeout waits, re-runs)
- All seven DoD parts proven for each story
- Measurements match documented formulas
- Independent review of proof passes
- OpenSpec validation passes
- Reachability gate passes