# Self-Build S06 — cheap local evidence and blockers

Base revision: `origin/main` at `328956170354e5c53d39b6f88854c0ae28b0c672`
(2026-12-25). Environment: Python 3.10.12, pytest 9.2.0. Only targeted
pytest files/subsets and read-only gates were run: no full test suite, no live
model calls, and no live self-build proof runs.

Machine-readable pointers for the S06 OpenSpec draft are in
[`evidence.md`](../../plan/epic-1432-preparation/openspec-drafts/self-build-s6-issue-1438/evidence.md).

## What S06 still lacks

1. **Proof orchestrator and CLI do not exist on main.** There is no
   `verdict/orchestration/self_build_proof.py`, no
   `verdict/commands/self_build_proof.py`, no `verdict self-build-proof`
   command, and no `--proof-mode`, `--fault`, or `--measurement-output` on
   `verdict orchestrate` or `verdict closeout`. There is no
   `SELF_BUILD_PROOF.md` generator or checked-in report.
2. **None of the 10 S06 metrics or their formulas are implemented.** The
   existing metric tests below cover adjacent receipt/headline/research metrics,
   not the S06 definitions: `issue_to_ready_seconds`,
   `issue_to_merge_seconds`, `issue_to_done_seconds`,
   `accepted_work_per_paid_quota`, `free_worker_contribution_pct`,
   `failed_attempt_tokens`, story-level `first_pass_rate`,
   `repeated_research_bytes`, `interventions_manual`, and
   `interventions_authorized`. In particular, existing `tasks_per_dollar` and
   `free_share` are not the S06 paid-quota/work-unit metrics, and
   `duplicated_research_tokens`/`share` are token-based, not
   `repeated_research_bytes`.
3. **None of the four S06 fault types are implemented or labeled as specified.**
   There is no `planner_timeout` (300 s kill), `worker_crash` (SIGKILL
   mid-execution), `ci_failure` (environment-injected test failure), or
   `network_partition` (temporary `verdict serve` port block). Existing
   `FaultInjectingExecutor` provides generic kinds (`quota`, `rate_limit`,
   `auth`, `server`, `timeout`, `malformed`, `hang`, etc.) and receipt attempts
   carry `fault_injected: true`, but there is no `fault_type` field and the
   receipt metric collector does not exclude injected-fault attempts from
   failure/attempt metrics.
4. **Live proof criteria cannot be proven in a cheap local run.** Real-story
   autonomous completion (single- and multi-node), three consecutive autonomous
   runs, per-fault live recovery, a live installed-main `doctor` result, an
   actual independent reviewer sign-off, and independent review of a proof
   report all require installed main, GitHub/model access, spend, and a
   reviewer. They are recorded as blocked rather than faked below.

## Commands and captured outputs

All outputs are captured below with host paths sanitized in this directory. Each command was run from
the clean `origin/main` worktree.

### Metrics (existing adjacent implementations, not S06's 10 metrics)

| Command | Result | Output |
| --- | --- | --- |
| `python -m pytest -q tests/test_orch_metrics.py tests/test_orch_research_metrics.py` | 20 passed in 3.74s | [`metrics.txt`](metrics.txt) |
| `python -m pytest -q tests/test_headline_metric.py` | 81 passed in 3.33s | [`headline-metric.txt`](headline-metric.txt) |

### Fault injection and interruption/recovery

| Command | Result | Output |
| --- | --- | --- |
| `python -m pytest -q tests/test_orch_executors.py -k "fault"` | 34 passed | [`fault-executors.txt`](fault-executors.txt) |
| `python -m pytest -q tests/test_orch_runtime.py -k "terminal_records_actual_executor_kind or quota_failure_reassigns or executor_crash_is_isolated or pool_exhaustion"` | 9 passed | [`fault-runtime-recovery.txt`](fault-runtime-recovery.txt) |
| `python -m pytest -q tests/test_orch_salvage.py -k "fault"` | 1 passed | [`fault-salvage.txt`](fault-salvage.txt) |
| `python -m pytest -q tests/test_orch_receipt.py -k "fault or tampered or roundtrip or persists"` | 5 passed | [`fault-receipt-field.txt`](fault-receipt-field.txt) |
| `python -m pytest -q tests/test_story_lifecycle_binding.py -k "crash or interrupted or resume"` | 3 passed | [`lifecycle-binding.txt`](lifecycle-binding.txt) |
| `python -m pytest -q tests/test_story_lifecycle_effects.py -k "interrupted or adopted or retry or reconcile"` | 5 passed | [`lifecycle-effects.txt`](lifecycle-effects.txt) |
| `python -m pytest -q tests/test_story_lifecycle_checkpoint_budget.py` | 16 passed | [`lifecycle-checkpoint-budget.txt`](lifecycle-checkpoint-budget.txt) |
| `python -m pytest -q tests/test_story_lifecycle_budget_integration.py -k "crash or restart or resume"` | 5 passed | [`lifecycle-budget-integration.txt`](lifecycle-budget-integration.txt) |
| `python -m pytest -q tests/test_story_lifecycle_lease.py -k "sigkill or takeover or replaced"` | 4 passed | [`lifecycle-lease.txt`](lifecycle-lease.txt) |
| `python -m pytest -q tests/test_story_lifecycle_run_start_gate.py` | 2 passed | [`lifecycle-run-start-gate.txt`](lifecycle-run-start-gate.txt) |
| `python -m pytest -q tests/test_story_deliver_stage.py -k "crash"` | 2 passed | [`lifecycle-deliver-stage.txt`](lifecycle-deliver-stage.txt) |

These prove existing generic executor fault handling, crash isolation, lease
takeover, checkpoint/budget persistence across restart, and `fault_injected`
receipt fields. They do not satisfy the S06 fault-type/label/metric-exclusion
requirements or live fault recovery.

### Receipt integrity and exact-head verification

| Command | Result | Output |
| --- | --- | --- |
| `python -m pytest -q tests/test_orch_receipt.py tests/test_bod203_attempt_usage.py` | 85 passed in 7.10s | [`receipt-integrity.txt`](receipt-integrity.txt) |
| `python -m pytest -q tests/test_proof_receipts.py tests/test_ci_repair_evidence.py -k "tampering or round_trip or manifest or exact_head or failing_jobs or secrets"` | 17 passed | [`proof-receipts-exact-head-ci.txt`](proof-receipts-exact-head-ci.txt) |
| `python -m pytest -q tests/test_story_wait_checks_stage.py tests/test_story_wait_merge_stage.py tests/test_merge_checks.py tests/test_merge_review.py tests/test_merge_decision_guard.py tests/test_merge_guard.py tests/test_merge_scope.py tests/test_merge_submit.py tests/test_merge_binding.py` | 87 passed in 17.37s | [`exact-head-merge-guards.txt`](exact-head-merge-guards.txt) |
| `python -m pytest -q tests/test_merge_guard_guards.py tests/test_deliver_ready_gate.py -k "exact_head or stale_head or moved_head or switch_off or guard or ready"` | 120 passed in 1.66s | [`merge-authorization-exact-head.txt`](merge-authorization-exact-head.txt) |

This includes `test_tampered_events_detected`,
`test_write_and_verify_receipt_roundtrip`, `proof_receipts` tamper checks,
exact-head review/check guards, stale/moved/failing-check refusals, and
high-risk/switch-off/policy merge-guard refusals.

### DoD, closeout, freshness, confirmation, and installed-main identity

| Command | Result | Output |
| --- | --- | --- |
| `python -m pytest -q tests/test_check_dod.py` | 178 passed in 36.00s | [`check-dod-full.txt`](check-dod-full.txt) |
| `python -m pytest -q tests/test_check_dod.py -k "fresh or window or complete_confirmation or structured_parent_confirmation"` | 19 passed | [`freshness-confirmation.txt`](freshness-confirmation.txt) |
| `python -m pytest -q tests/test_story_closeout_stage.py` | 7 passed | [`closeout-stage.txt`](closeout-stage.txt) |
| `python -m pytest -q tests/test_closeout_identity.py` | 55 passed in 10.48s | [`closeout-identity.txt`](closeout-identity.txt) |
| `python -m pytest -q tests/test_doctor_installed_state.py` | 36 passed in 1.66s | [`doctor-installed.txt`](doctor-installed.txt) |

`tests/test_check_dod.py` covers all seven DoD part checks, structured parent
confirmation, the freshness-window rejection
(`TestDraftMode::test_draft_still_rejects_a_fresh_run_inside_the_window`), and
run-citation reuse rules. `tests/test_closeout_identity.py` covers clean/dirty
installed-main identity and merge-ancestor checks; it is component evidence, not
a live installed-main doctor proof.

### S06 validation gates

| Command | Result | Output |
| --- | --- | --- |
| `python -m verdict.openspec_vendor.validate_openspec_change docs/plan/epic-1432-preparation/openspec-drafts/self-build-s6-issue-1438` | exit 0 (`validate_openspec_change` passes) | [`openspec-validate.txt`](openspec-validate.txt) |
| `python scripts/check_doc_links.py` | exit 0 (see `doc-links.txt`) | [`doc-links.txt`](doc-links.txt) |
| `python scripts/check_reachability.py --ratchet-base origin/main` | exit 0; 189 baselined findings, no new findings | [`reachability.txt`](reachability.txt) |
| `ruff check . && ruff format --check . && mypy verdict --strict` | ruff check and format pass; mypy fails 56 errors in 17 files | [`lint-type.txt`](lint-type.txt) |

The mypy failure is in this environment's missing optional stubs
(`prompt_toolkit`, `yaml`, `defusedxml`, etc.) plus pre-existing untyped
decorators; no Python files are changed by this evidence-only PR. It is not
claimed as a pass.

## Acceptance-criteria status

| Criterion | Status | Evidence / blocker |
| --- | --- | --- |
| Smallest eligible real story completes autonomously | **BLOCKED** | No `SelfBuildProof`/CLI, no live run, no live model spend allowed here. |
| Multi-node real story completes autonomously | **BLOCKED** | Same; implementation and live run absent. |
| Each fault type injected: recovery works, fault labeled, metrics correct | **BLOCKED (S06)**; existing generic components component-proven | Generic fault/executor and crash-recovery tests pass above; S06's four named fault types, `fault_type`, metric exclusion, and live injection are absent. |
| Unauthorized merge refused (high-risk, no ADR-052 approval, no opt-in) | **COMPONENT-PROVEN** | Merge guard/switch-off/risk-tier/policy refusal tests in `merge-authorization-exact-head.txt`, `exact-head-merge-guards.txt`; no live PR was exercised. |
| Exact-head review/CI verified (receipt SHA chain matches) | **COMPONENT-PROVEN** | `exact-head-merge-guards.txt`, `merge-authorization-exact-head.txt`, `proof-receipts-exact-head-ci.txt`; no live PR/CI evidence. |
| Receipt integrity verified (digest matches `events.jsonl`) | **COMPONENT-PROVEN** | `receipt-integrity.txt` (85 passed), `proof-receipts-exact-head-ci.txt` (17 passed); no live proof receipt. |
| Installed main verified (clean, SHA anchored, doctor green) | **PARTIAL / COMPONENT-PROVEN** | `closeout-identity.txt` and `doctor-installed.txt`; no live installed-main doctor/SHA-anchor proof recorded. |
| Independent confirmation recorded (non-author runs acceptance) | **PARTIAL / COMPONENT-PROVEN** | `check-dod-full.txt` structured parent-confirmation tests; no actual independent confirmation recorded. |
| Freshness window respected (closeout waits, re-runs) | **COMPONENT-PROVEN** | `check-dod-full.txt` (freshness-window rejection), `closeout-stage.txt`; closeout draft focused run was not counted (see note). |
| All seven DoD parts proven for each story | **PARTIAL / COMPONENT-PROVEN** | `check-dod-full.txt` covers the checker; no real story has all seven parts proven. |
| Measurements match documented formulas | **BLOCKED** | The 10 S06 metrics and their formulas are not implemented/documented in `SELF_BUILD_PROOF.md`; adjacent metric tests pass but are not S06 metrics. |
| Independent review of proof passes | **BLOCKED** | No proof report exists; no reviewer sign-off. |
| Three consecutive autonomous runs demonstrate repeatability | **BLOCKED** | No proof orchestrator and no live consecutive runs. |

## Note on an uncounted pre-existing test failure

A separate focused run of `tests/test_closeout_draft.py` failed on clean
`origin/main` before reaching assertions (`FileNotFoundError` for
`.../draft/docs/proof/dod/story-one.json`). It is not counted as evidence here;
freshness/confirmation coverage above relies on the passing
`tests/test_check_dod.py` and `tests/test_story_closeout_stage.py` runs.
