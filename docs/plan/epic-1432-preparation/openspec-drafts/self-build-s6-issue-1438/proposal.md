# Proposal: Self-Build S06 — Prove Autonomous Self-Build End-to-End, Fault Recovery and Repeatability

## Why

Epic #1432 culminates in demonstrating that installed Verdict, not GSD/Claude controller, builds real stories on its own repository. All prior slices (S01–S05) provide the components; S06 proves they work together autonomously, with fault recovery, repeatability, and measurable outcomes.

The mission link (BOD-342 D15): free tokens are a force multiplier. S06 proves Verdict can convert free tokens into accepted work without operator intervention, measuring accepted work per paid quota.

## What Changes

**No new runtime code.** S06 is a validation story that:
- Executes the full pipeline on real stories using installed Verdict
- Exercises interruption/resume and failure recovery with labeled injected faults
- Verifies exact-head review/CI, receipt integrity, installed main, independent confirmation, freshness, all seven DoD parts
- Repeats on consecutive eligible stories
- Records manual intervention separately from authorized approvals
- Measures and reports: issue-to-ready/merge/Done, accepted work per paid quota, free-worker contribution, failed-attempt tokens, first-pass rate, repeated research, interventions
- Documents actual supported command, limitations, and recovery procedure

**Modified modules (configuration only):**
- `verdict/orchestration/self_build_proof.py` (new) — orchestration script for proof runs
- `verdict/commands/self_build_proof.py` (new) — CLI command `verdict self-build-proof`

## Capabilities

### New Capabilities
- `self-build-s06-end-to-end-proof`: autonomous self-build proof on real stories
- `self-build-fault-recovery`: interruption/resume and failure recovery with labeled faults
- `self-build-measurement`: accepted work per paid quota, free-worker contribution, failed-attempt tokens, first-pass rate, repeated research, interventions
- `self-build-documentation`: supported command, limitations, recovery procedure

### Modified Capabilities
- `verdict-orchestrate`: used as the execution engine for proof runs
- `verdict-closeout`: validates DoD for proof stories
- `verdict-doctor`: verifies installed main health before proof runs

## Impact

Begins with smallest eligible real story using existing proven executor; next real multi-node story. No manually supplied DAG, model/provider scope, code, CI repair, delivery or merge on authorized path. Exercises interruption/resume and failure recovery; clearly labels injected faults; refuses unauthorized merge; no bypass of vgate or cost rules. Verifies exact-head review/CI, receipt integrity, installed main, independent confirmation, freshness, all seven DoD parts. Repeats on consecutive eligible stories; records manual intervention separately; any implementation/coordination intervention disqualifies fully autonomous claim. Measures and compares metrics; no unsupported savings claim. Documents actual supported command, limitations, recovery procedure. Independent review of proof. Depends on S02–S05 and applicable existing dependencies. ACP #1421 may proceed independently unless first slice genuinely requires it.

## Acceptance Criteria

- [ ] Smallest eligible real story completes autonomously (zero manual interventions)
- [ ] Multi-node real story completes autonomously
- [ ] Each fault type injected: recovery works, fault labeled, metrics correct
- [ ] Unauthorized merge refused (high-risk, no ADR-052 approval, no opt-in)
- [ ] Exact-head review/CI verified (receipt SHA chain matches)
- [ ] Receipt integrity verified (digest matches events.jsonl)
- [ ] Installed main verified (clean, SHA anchored, doctor green)
- [ ] Independent confirmation recorded (non-author runs acceptance)
- [ ] Freshness window respected (closeout waits, re-runs)
- [ ] All seven DoD parts proven for each story
- [ ] Measurements match documented formulas
- [ ] Independent review of proof passes
- [ ] Three consecutive autonomous runs demonstrate repeatability

## Evidence Boundary

- **KNOWN**: S01–S05 components (lifecycle controller, context providers, trusted review/merge, closeout integration), installed Verdict on main, real GitHub issues (size:S, horizon:next, type:story)
- **INFERRED**: Exact fault injection mechanisms, measurement formulas, autonomous claim criteria thresholds
- **NOT AVAILABLE**: Live proof runs (this is what S06 produces), independent reviewer sign-off (post-S06)