# Design: Self-Build S06 — Prove Autonomous Self-Build End-to-End, Fault Recovery and Repeatability

## Context

S01–S05 provide all components: audit/design (S01), lifecycle controller (S02), context providers (S03), trusted review/merge (S04), closeout integration (S05). S06 proves they work together autonomously on real stories.

## Goals / Non-Goals

**Goals:**
- Execute full pipeline on real GitHub issues using `verdict orchestrate` from installed main
- Smallest eligible real story first (single-node, proven executor); then multi-node story
- No manually supplied DAG, model/provider scope, code, CI repair, delivery, or merge on authorized path
- Exercise interruption/resume and failure recovery with clearly labeled injected faults
- Refuse unauthorized merge; no bypass of vgate or cost rules
- Verify exact-head review/CI, receipt integrity, installed main, independent confirmation, freshness, all seven DoD parts
- Repeat on consecutive eligible stories
- Record manual intervention separately from authorized approvals
- Any implementation/coordination intervention disqualifies fully autonomous claim
- Measure and report: issue-to-ready/merge/Done, accepted work per paid quota, free-worker contribution, failed-attempt tokens, first-pass rate, repeated research, interventions
- Document actual supported command, limitations, recovery procedure
- Independent review of proof

**Non-Goals:**
- No new runtime code (only orchestration script and CLI command)
- No changes to S01–S05 components (they must work as-is)
- No manual intervention on the authorized path
- No unsupported savings claims

## Decisions

1. **Proof story selection:** Use the smallest eligible real GitHub issue (size:S, horizon:next, type:story) that:
   - Has approved OpenSpec change (or no behavior change)
   - Can be implemented with existing executor (OpenCode or ACP)
   - Does not require new dependencies or paid spend
   - Has clear acceptance criteria

2. **Execution command:** `verdict self-build-proof --issue <number> --consecutive <n>` runs:
   - `verdict doctor` (verify installed main health)
   - `verdict orchestrate --openspec-change <id> --lifecycle --merge-authorized` (if ADR-052 approved)
   - `verdict closeout run` (automatic via lifecycle)
   - Records all evidence, timings, token usage

3. **Fault injection:** For recovery testing, inject labeled faults:
   - `--fault planner_timeout` (kill planner at 300s)
   - `--fault worker_crash` (SIGKILL worker mid-execution)
   - `--fault ci_failure` (inject test failure in CI)
   - `--fault network_partition` (block `verdict serve` temporarily)
   - Each fault labeled in receipt and evidence; not counted as "real" failure

4. **Measurement collection:** Each proof run records:
   - Issue-to-ready time (issue created → PR ready)
   - Issue-to-merge time (if merge authorized)
   - Issue-to-Done time (closeout complete)
   - Accepted work per paid quota (tokens on paid routes / accepted work units)
   - Free-worker contribution (% of work on FREE routes)
   - Failed-attempt tokens (tokens on routes that ultimately failed)
   - First-pass rate (stories completing without retry)
   - Repeated research (context bytes re-fetched)
   - Interventions (manual vs authorized)

5. **Autonomous claim criteria:** A run is "fully autonomous" only if:
   - Zero implementation/coordination interventions
   - All authorized approvals (ADR-052 amendment, risk tier, opt-in) pre-recorded
   - No manual DAG, model scope, code, CI repair, delivery, or merge on authorized path
   - Fault injection labels present for any injected faults

## Risks / Trade-offs

- **Risk:** Proof stories may not represent full complexity. Mitigation: run consecutive stories of increasing complexity.
- **Risk:** Fault injection may mask real bugs. Mitigation: clear labeling; separate metrics for injected vs real faults.
- **Risk:** Measurement methodology may be challenged. Mitigation: document exact formulas; independent review.
- **Trade-off:** No new code means S06 validates S01–S05 as-is. If gaps found, they become follow-up issues, not S06 scope.
- **Trade-off:** Independent review of proof required. Acceptable: operator or designated reviewer.

## Security / Trust Implications

- Proof runs use installed main (operator-controlled code)
- No additional credentials beyond normal `verdict orchestrate`
- Fault injection is controlled and labeled
- All evidence scrubbed before persistence

## Routing / Context / Memory Implications

- Uses all S01–S05 components in production configuration
- Hindsight receives proof outcomes as verified lessons
- Context providers (S03) exercised in real scenarios
- Measurements feed back into admission/ranking evidence (advisory)

## Migration Plan

S06 is the validation gate for the epic. No migration; S06 passes → epic complete. If S06 fails, gaps become follow-up issues for S01–S05 components.

## ADR Impact

- **ADR-052** (GitHub issue to ready PR): S06 proves the full pipeline works autonomously.
- **ADR-001** (invariants): S06 validates all invariants hold under autonomous operation.
- **ADR-050** (Hindsight): Proof outcomes written as verified lessons.
- **ADR-054** (ACP worker executor): Proof runs may use ACP executor if live check passed.