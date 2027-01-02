# Tasks: S01 review handoff

Use the [issue](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433), [design](design.md), [matrix](../../../docs/plan/epic-1432-preparation/production-matrix.md), [audit](../../../docs/plan/epic-1432-preparation/reuse-audit.md) and [plan](../../../docs/superpowers/plans/2026-12-20-self-build-first-wave.md) together. Checks below record artifact preparation, not issue acceptance. Baseline `8f4c5192495a69ad5af77b5fc497bd2e0d50f062`; refresh on revision change.

## 1. Preparation against the six issue checks

- [x] 1.1 Map production callers, tests, gaps and overlaps across execution session, memory plane, DAG, supervisor, ContextPack, delivery, GitHub and closeout. Distinguish the resolver from full bound delivery.
- [x] 1.2 Record the ordered Hindsight and official docs/Context7 checks and the three graph-tool results in [research evidence and limits](design.md#research-evidence-and-limits). The scope is explicit: Codebase Memory corroborates two source-checked edges, not a fresh full index; Serena indexed one file; Code Review Graph used the tracked baseline snapshot.
- [x] 1.3 Reference the existing ten-lead source/test/license audit and retain its reuse/defer decisions and unresolved identities. No fresh external analysis or adoption claimed.
- [x] 1.4 Supply the current/target matrix, transition and recovery table, threat model, provider evidence contract, dependency graph, OpenSpec owners, fault and acceptance plan and ADR-052 boundary.
- [x] 1.5 Identify the conditional minimum story and admission checks; map #1270, #1271, #1269, #1272, #1383, #1367, #1308 and #1421 to existing work. Include three illustrative traces, not live runs.
- [x] 1.6 Independent preparation review covered the six issue checks, then rechecked the research evidence, dependency gates and illustrative traces on the candidate diff (`3ac162a696a21a5fa0221c489c57e97a7157cc04c698c8620a9e2c98797f65cc`, SHA-256). No blocking content inconsistency remained. This is not the exact-commit approval or CI required by 3.1.

## 2. Local verification

Run from the repository root. Include untracked preparation files explicitly.

- [x] 2.1 Validate the named delta: `openspec validate self-build-s1-issue-1433 --type change --strict --no-interactive`.
- [x] 2.2 Check links: `python scripts/check_doc_links.py openspec/changes/self-build-s1-issue-1433/*.md openspec/changes/self-build-s1-issue-1433/specs/self-build-s01-shortest-path-audit/spec.md docs/plan/epic-1432-preparation/{production-matrix,reuse-audit}.md docs/superpowers/plans/2026-12-20-self-build-first-wave.md`.

## Definition of Done (BOD-316: scope and handoff)

#1433 is explicitly preparation only. No production caller, activation, runtime test or reachability change is introduced. The following decisions are not implied by document validation.

- [ ] 3.1 Change owner: include the four change files and three supporting documents in the scoped diff. Run applicable [repository gates](../../../AGENTS.md#commands) and clean-tree operator gate before PR review. Obtain independent cross-family review and required CI on the exact head. Record raw results, not inferred passes.
- [ ] 3.2 Operator: resolve outstanding S01 evidence and review findings, approve the design explicitly and record the approved revision under #1432 before any runtime dispatch. Keep merge operator-only. Follow [repo DoD](../../../AGENTS.md#definition-of-done) for applicable closeout evidence, including independent confirmation; do not close on merge alone.

**Recorded gap, keep:** preparation PR #1612 merged with zero submitted reviews and no recovered pre-merge approval ([retrospective](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433#issuecomment-8293713911)). Neither that retrospective nor the later S02 design permission satisfies 3.1 or 3.2.

**Next owners, not S01 completion tasks:** verify #1502/#1507/#1503/#1500 approval records and lifecycle alignment before #1434; prove #1435 consumption separately. Delivery owns binding and archive ordering, #1272 repair lineage, #1436 authorization prerequisites, #1437 installed closeout and #1438 measured live repeats. Use the design's acceptance contract; none of those results is asserted here.

## 4. Reconciliation at `391d4b4b` (draft, not approved)

- [x] 4.1 Recheck call paths, impact, critical path and dependency order, and record tool limits and merge evidence in [the reconciliation](design.md#reconciliation-at-391d4b4b).
- [x] 4.2 Record the #1434/#1435 handover and the supply-chain, diagnostic-secret and restart gaps. No gap is fixed here.
- [x] 4.3 Verify the edited files by rerunning 2.1 and 2.2 with OpenSpec 1.13.2.

Independent review of this reconciliation is tracked under 3.1, not in this section. The reconciliation is not approved.
