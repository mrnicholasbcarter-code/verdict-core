# S06 closeout evidence (cheap local checks only)

Base: `origin/main` at `328956170354e5c53d39b6f88854c0ae28b0c672`
(2026-12-25). Full commands, captured outputs, and acceptance table:
[`docs/proof/s06-self-build-issue-1438/README.md`](../../../../proof/s06-self-build-issue-1438/README.md).

Scope: targeted pytest files/subsets and read-only gates only. No full suite,
no live model spend, no live self-build proof runs.

## Missing S06 proofs

- **Proof orchestrator/CLI absent:** no `SelfBuildProof`, no
  `verdict/commands/self_build_proof.py`, no `self-build-proof` command, no
  `--proof-mode`, `--fault`, or `--measurement-output` flags on
  `orchestrate`/`closeout`, and no `SELF_BUILD_PROOF.md`.
- **Measurements absent:** none of the 10 S06 metrics
  (`issue_to_ready_seconds`, `issue_to_merge_seconds`,
  `issue_to_done_seconds`, `accepted_work_per_paid_quota`,
  `free_worker_contribution_pct`, `failed_attempt_tokens`, story-level
  `first_pass_rate`, `repeated_research_bytes`, `interventions_manual`,
  `interventions_authorized`) or their formulas are implemented/documented.
  Existing tests cover adjacent receipt/headline/research metrics only.
- **Fault injection absent for S06's four types:** no `planner_timeout` (300 s
  kill), `worker_crash` (SIGKILL), `ci_failure` (environment-injected failure),
  or `network_partition` (serve-port block); no `fault_type` receipt field; no
  injected-fault exclusion from failure/attempt metrics. Existing generic
  `FaultInjectingExecutor`/crash-recovery tests pass, but do not satisfy S06.
- **Live proof criteria blocked:** autonomous real-story runs (single/multi-node),
  three consecutive autonomous runs, per-fault live recovery, live installed-main
  doctor proof, independent confirmation, and independent proof review require
  installed main, GitHub/model access, spend, and a reviewer; not run here.

## Evidence by acceptance criterion

| Criterion | Status | Captured output |
| --- | --- | --- |
| Smallest eligible real story completes autonomously | **BLOCKED** — proof CLI and live run absent | — |
| Multi-node real story completes autonomously | **BLOCKED** — proof CLI and live run absent | — |
| Each fault type injected: recovery works, fault labeled, metrics correct | **BLOCKED (S06)**; generic components component-proven | [`fault-executors.txt`](../../../../proof/s06-self-build-issue-1438/fault-executors.txt), [`fault-runtime-recovery.txt`](../../../../proof/s06-self-build-issue-1438/fault-runtime-recovery.txt), [`fault-salvage.txt`](../../../../proof/s06-self-build-issue-1438/fault-salvage.txt), [`fault-receipt-field.txt`](../../../../proof/s06-self-build-issue-1438/fault-receipt-field.txt), [`lifecycle-lease.txt`](../../../../proof/s06-self-build-issue-1438/lifecycle-lease.txt) |
| Unauthorized merge refused (high-risk, no ADR-052 approval, no opt-in) | **COMPONENT-PROVEN** | [`merge-authorization-exact-head.txt`](../../../../proof/s06-self-build-issue-1438/merge-authorization-exact-head.txt), [`exact-head-merge-guards.txt`](../../../../proof/s06-self-build-issue-1438/exact-head-merge-guards.txt) |
| Exact-head review/CI verified (receipt SHA chain matches) | **COMPONENT-PROVEN** | [`exact-head-merge-guards.txt`](../../../../proof/s06-self-build-issue-1438/exact-head-merge-guards.txt), [`merge-authorization-exact-head.txt`](../../../../proof/s06-self-build-issue-1438/merge-authorization-exact-head.txt), [`proof-receipts-exact-head-ci.txt`](../../../../proof/s06-self-build-issue-1438/proof-receipts-exact-head-ci.txt) |
| Receipt integrity verified (digest matches events.jsonl) | **COMPONENT-PROVEN** | [`receipt-integrity.txt`](../../../../proof/s06-self-build-issue-1438/receipt-integrity.txt), [`proof-receipts-exact-head-ci.txt`](../../../../proof/s06-self-build-issue-1438/proof-receipts-exact-head-ci.txt) |
| Installed main verified (clean, SHA anchored, doctor green) | **PARTIAL / COMPONENT-PROVEN** | [`closeout-identity.txt`](../../../../proof/s06-self-build-issue-1438/closeout-identity.txt), [`doctor-installed.txt`](../../../../proof/s06-self-build-issue-1438/doctor-installed.txt) |
| Independent confirmation recorded (non-author runs acceptance) | **PARTIAL / COMPONENT-PROVEN** | [`check-dod-full.txt`](../../../../proof/s06-self-build-issue-1438/check-dod-full.txt), [`freshness-confirmation.txt`](../../../../proof/s06-self-build-issue-1438/freshness-confirmation.txt) |
| Freshness window respected (closeout waits, re-runs) | **COMPONENT-PROVEN** | [`check-dod-full.txt`](../../../../proof/s06-self-build-issue-1438/check-dod-full.txt), [`closeout-stage.txt`](../../../../proof/s06-self-build-issue-1438/closeout-stage.txt) |
| All seven DoD parts proven for each story | **PARTIAL / COMPONENT-PROVEN** | [`check-dod-full.txt`](../../../../proof/s06-self-build-issue-1438/check-dod-full.txt) |
| Measurements match documented formulas | **BLOCKED** — S06 metrics/formulas absent; adjacent metrics pass | [`metrics.txt`](../../../../proof/s06-self-build-issue-1438/metrics.txt), [`headline-metric.txt`](../../../../proof/s06-self-build-issue-1438/headline-metric.txt) |
| Independent review of proof passes | **BLOCKED** — no proof report or reviewer sign-off | — |
| Three consecutive autonomous runs demonstrate repeatability | **BLOCKED** — proof CLI and live runs absent | — |

## Validation gates

- OpenSpec validation: passes — [`openspec-validate.txt`](../../../../proof/s06-self-build-issue-1438/openspec-validate.txt).
- Reachability gate: exit 0, 189 baselined findings, no new findings —
  [`reachability.txt`](../../../../proof/s06-self-build-issue-1438/reachability.txt).
- Doc links: passes — [`doc-links.txt`](../../../../proof/s06-self-build-issue-1438/doc-links.txt).
- Ruff check/format: pass; **mypy --strict fails** 56 errors in 17 files from
  missing optional stubs/untyped decorators in this environment —
  [`lint-type.txt`](../../../../proof/s06-self-build-issue-1438/lint-type.txt).

A focused run of `tests/test_closeout_draft.py` failed on clean `origin/main`
before reaching assertions (missing draft evidence file) and is not counted;
freshness/confirmation evidence uses the passing DoD and closeout-stage tests.
