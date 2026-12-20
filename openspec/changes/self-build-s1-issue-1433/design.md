# Design: what remains between a named issue and verified Done

## Context

Baseline `8f4c5192495a69ad5af77b5fc497bd2e0d50f062`. Read the [matrix](../../../docs/plan/epic-1432-preparation/production-matrix.md) as part of this review: its production rows link callers and tests; its STORY table maps guards, effects and resume outcomes to the [lifecycle design](../story-lifecycle/design.md). The table is a review aid, not a second definition. The [first-wave plan](../../../docs/superpowers/plans/2026-12-20-self-build-first-wave.md) records 207 wiring tests and 188 release-lane tests passing previously. Neither is a rerun here or installed-main proof.

The [earlier audit](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433#issuecomment-7296152506) concerns an older head. In particular, do not carry forward missing-closeout claims or treat graph counts as coverage. The [integration receipt](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1433#issuecomment-7684169720) records #1526; `5153487c` is an ancestor of this baseline. Its review and CI belong to that integration, not S01 or the remaining builds.

## Research evidence and limits

1. **Hindsight 1.3.2:** Searched the `shared` bank for `Verdict #1432 self-build ADR-052 operator merge #1433 lifecycle` (five results). Read the ADR-052 initiative (`kp-b973769fa2fe4195ac7ccae41c782ab8`) and component map (`kp-27b60d867d8c45498c2a558c0a627c74`). They orient the review; the pinned ADR and source, not the recalled pages, govern authorization and production claims.
2. **Context7 4.9.15:** Resolved `/websites/github_en_rest` and queried exact-head checks and commit statuses. GitHub's [check-run](https://docs.github.com/en/rest/checks/runs#list-check-runs-for-a-git-reference) and [combined-status](https://docs.github.com/en/rest/commits/statuses#get-the-combined-status-for-a-specific-reference) endpoints both accept a SHA as the ref. A branch query can observe a different head; a SHA query is necessary but not itself readiness evidence.
3. **Codebase Memory 0.13.0:** `list_projects` did not establish the baseline; two isolated `index_repository --mode fast` attempts failed against the existing daemon. The read-only cache yielded two caller edges into `build_command_factory`. `git diff --exit-code` verified both caller files unchanged from the cache's recorded checkout `072e7ee1eff71da33b55d1c0cdf7c08dbabfb547` to the baseline; source verifies [improvement:539](../../../verdict/orchestration/improvement.py#L539) and [supervisor:691](../../../verdict/orchestration/supervisor.py#L691). This corroborates those edges, not a fresh repository-wide index.
4. **Serena 2.1.0:** `project index-file` on the tracked baseline copy of `verdict/execution_session.py` indexed 137 symbols, including [resume](../../../verdict/execution_session.py#L292) and [_persist](../../../verdict/execution_session.py#L448). Direct source inspection connects [the replay caller](../../../verdict/actions/registry.py#L1523) and its MemoryPlane writes. Other files were not indexed by Serena for this check.
5. **Code Review Graph 2.4.0:** Built a local graph of `verdict/` and `tests/` from `git archive` of the baseline (1,441 indexed files); scoped `callers_of` queries corroborated [DAG launch](../../../verdict/orchestration/cli.py#L1065), [context compilation](../../../verdict/orchestration/worker_context.py#L800), [delivery publication](../../../verdict/orchestration/deliver_service.py#L458), [watcher dispatch](../../../verdict/commands/dispatch.py#L162), and [closeout](../../../verdict/closeout/cli.py#L130). The watcher query was truncated. Static edges do not show recovery at effect boundaries, automatic watcher-to-closeout handoff, or live exact-head readiness; the acceptance plan covers those gaps.

## Goals / Non-Goals

Find the smallest independently verifiable vertical slice using existing components. Preparation has **no runtime dependency**. Do not turn the epic into one PR, retire supported commands, import a framework, build an executor, enable automatic merge or require live S06 results for S01 review.

## Decisions

### Reuse the existing execution and GitHub paths

- Keep [replay](../../../verdict/actions/registry.py) and [session checkpoints](../../../verdict/execution_session.py) over [MemoryPlane](../../../verdict/memory_plane.py) distinct from DAG events and signed authority. Local recall is not Hindsight. Keep `run_golden_path` and `DagRuntime` for node work, and the supervisor for process recovery; restarting a child cannot establish whether GitHub accepted a write.
- Reuse worker context compilation, research reuse and prompt hydration from the matrix. Prove which spans reach each consumer, not merely that a pack renders. Follow [orchestration](../../../docs/adr/ADR-036-goal-to-receipt-orchestration.md), [cost policy](../../../docs/adr/ADR-049-cost-policy-and-unknown-handling.md), [memory](../../../docs/adr/ADR-050-hindsight-memory-of-record.md), [planner selection](../../../docs/adr/ADR-051-planner-frontier-from-ratings.md) and existing [worker](../../../docs/adr/ADR-053-opencode-worker-adapter.md) and [ACP](../../../docs/adr/ADR-054-acp-worker-executor.md) boundaries. Prove the existing executor first; #1421 is conditional, not on the critical path by default.
- [Publication](../../../verdict/orchestration/deliver_publish.py) looks for an open PR; [readiness](../../../verdict/orchestration/ready_gate.py) is conditional. [Watcher reads](../../../verdict/pr_watcher_github.py) and [closeout identity](../../../verdict/closeout/identity.py) are separate consumers. The [GitHub surface test](../../../tests/test_deliver_github_surface.py) inspects forbidden verbs in named modules; it proves neither live permissions nor server enforcement. Never infer repair, merge or Done from observation, a cached summary or a skipped check.
- The [ten-lead audit](../../../docs/plan/epic-1432-preparation/reuse-audit.md) is the source/test/license decision record. Reuse patterns and negative tests, not code or services. Preserve candidate identities, missing tests and license differences (notably Gem Team); Dagger's inherited workflow input is not its source pin. Resolve ambiguous leads with the operator before adoption, or keep deferred. None blocks the vertical slice as a software dependency.

### Dependency graph and handoff boundaries

`#1433 → (#1434 ∥ #1435) → #1436 → #1437 → #1438` is integration order. Independent closeout preparation can proceed after its own gates. Each owner takes one bounded change, clean worktree, branch and reviewed PR at a time. Recheck the [contract alignment](../story-lifecycle/design.md#contract-alignment-what-the-drafts-must-keep-or-change) against exact approved revisions before implementation.

| Owner / existing change | Evidence and decision before proceeding |
|---|---|
| #1270 [intake](../build-issue-intake/tasks.md) → #1271 [drafting](../story-spec-drafting/tasks.md) | #1502 design merged; do not recreate it. Verify approvals including #1507. Prove immutable intake and locked eligibility recheck with decision sequence/digest; drafting integration waits for intake on main. Bind merged design, tasks fingerprint, spec revision and declared risk to the story, not PR prose. |
| #1269 [delivery](../deliver-hands-off/tasks.md), #1383 worktree, #1367 interrupted effects | Reconcile landed behavior before opening gaps. #1503's shared [resolver](../../../verdict/repository_identity.py) **is present** from #1526 with [tests](../../../tests/test_repository_identity.py) and a [doctor caller](../../../verdict/doctor_diagnostics.py). That checks the resolver prerequisite, not bound delivery. Verify distinct push/review roots, normalized fetch/push identity, `read_run_binding`, identity-only pending state and `delivery.json` binding; missing binding stops push. No manual-unbound launcher. [Base delta](../verdict-deliver/specs/story-delivery/spec.md) is not yet canonical under `openspec/specs/story-delivery`; archive it before [dependent delta](../deliver-hands-off/specs/story-delivery/spec.md). |
| #1434 [lifecycle](../story-lifecycle/tasks.md) ∥ #1435 context | Before #1434 build obtain operator approval of its slow-lane design **and** verify approvals for #1502/#1507/#1503/#1500. A closed PR or integrated file is insufficient. One controller owns the ledger; context owns evidence projections, never stage writes. Verify independent resolver import, binding and crash recovery; prove actual provider consumption separately. |
| #1272 [repair](../red-ci-fix-loop/tasks.md) → #1436 [guards](../issue-1436-s04-merge-guards/tasks.md) | Confirm #1500 alignment: persist intended parent/tree/attempt before push, expose intent digest and new head, reject unrecognized autofix, exclude fixer families from review. Watcher observes; bounded repair invalidates stale checks. Prove exact-head review and CI first. No lifecycle merge edge. |
| #1437 [closeout](../dod-closeout-command/tasks.md) → #1438 live proof | Reconcile closed #1308 with #1352/#1353/#1289, not a new ledger. Release maintainer to coordinate subject to confirmation. Bind merged identity to installed revision, freshness, non-author rerun, seven-part evidence and archive. Coordinate #1309 standing acceptance; #1438 measures repeatability. |

### Minimum story and three illustrative traces

Target one operator-named, single-node, low-risk change with an offline deterministic acceptance command and no account, policy or baseline work. The matrix's **#1221** is a conditional measurement candidate, not a selection: obtain dated SHA-bound M0 evidence from #1213 first. #1234 has watcher coupling; #1402 needs operator decisions. If the evidence is missing, request another eligible story, never auto-pick one.

For every trace, check live repository, viewer write authority, open issue identity and digest, operator authorship and nomination, `type/story`, absence of `operator-only`, `## Goal`, `## Acceptance check` and no open dependencies. Recheck before effects. A changed issue or unverifiable dependency stops admission. The following are paper examples, **not** receipts:

1. **Admitted, normal path.** With prerequisites proven, intake binds the issue; research produces scoped evidence; drafting opens a design PR. WAIT_APPROVAL ends only on verified operator design merge for this binding. Plan without a supplied DAG, execute, verify, deliver one draft. Matching receipt, current required checks and independent review yield READY. Observe the operator merge, verify the consumed head and merge commit on base, then wait for installation, freshness and independent confirmation. Only validated evidence permits Done.
2. **Lost response after publication.** A worker dies after PR creation but before checkpoint. A concurrent start gets `story_busy`; recovery fences the old owner, reads the intent and queries the exact repository, branch, head and PR. Adopt one matching result without a second write or budget reset; ambiguous identity blocks. Resume at checks, not intake. Verify one PR and one effect receipt.
3. **Repair and revoked authority.** Required CI fails on H1. A bounded intended repair produces H2; reject H1 approval, checks and any old grant. Require verified lineage, fresh independent non-fixer review and CI on H2. Exhaustion, unknown ancestry or unauthorized merge request stops advancement. A manually readied PR is not evidence. If the operator merges H2 but installed main is stale, wait for freshness, not Done.

## Risks / Trade-offs

### Security / trust implications

| Threat at boundary | Control and observable rejection |
|---|---|
| Hostile issue, memory or provider text | Strip hidden instructions, scope reads, redact secrets; evidence cannot choose tools, policy, spend or permissions. Reject malformed or out-of-scope facts. |
| Candidate controls checkout, remote or credentials | Trusted policy, keys, gates and ledger outside candidate roots; compare resolved origins and refs, isolate workers and review. Wrong root, changed push target or leaked authority blocks mutation. |
| Duplicate writer, crash or replay | Lock and fence by story and lease; persist intent before effect, reconcile before retry. Preserve cumulative limits across restarts; ambiguous outcome stays blocked. |
| Stale proof, collusion or head substitution | Bind independent cross-family verdict and required CI to current head and base; exclude authors and fixers. Revalidate live state, reject stale or partial responses. |
| Unbounded repair or provider failure | Bound attempts, time, tokens and cost; no new paid spend, hardcoded model or silent downgrade. Unknown mandatory evidence blocks; retain typed reason and consumed budget. |
| Premature closure | Compare live merge, installed SHA and fresh evidence, not labels. Require non-author raw output and [DoD validation](../../../scripts/check_dod.py); mismatch remains waiting or blocked. |

## ADR impact

[ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md) Amendment 1 is accepted, **not enabled**. Operator merge remains the route. A2 classifies the whole diff at the highest applicable tier; unknown or high risk (including this OpenSpec design, policy, credentials and spend) stays manual. Even eligible low/medium work needs merged approved design, A5 isolation and demonstrated server enforcement, current exact-head gates, operator-applied `merge:auto` after design merge and a separate signed, single-use binding outside the checkout. A label alone never authorizes. Reconcile timeout without resubmission. No enablement, bypass or ADR change here.

## Routing / context / memory implications

The audit changes no routing, stored memory or provider choices. For #1435, evidence must show which scoped context the worker actually consumed. A retrieved memory or a generated ContextPack alone proves neither consumption nor authority.

## Migration / rollback

No runtime state or schema changes. If a caller or dependency is disproved, withdraw the affected recommendation, correct the matrix and repeat independent review before dispatch. Reverting the documents requires no data migration.

## Evidence and acceptance contract

For #1435 apply the matrix's provider contract: Hindsight history first, relevant official docs/Context7 next, Codebase Memory for caller paths, Serena for symbol references and Code Review Graph for impact and test gaps. Check against source and record disagreements. The [S01 research record](#research-evidence-and-limits) documents the bounded checks performed here; it does not prove live provider availability or consumption.

For each attempt retain redacted query and scope, repository/revision and input digest, tool/version/index freshness, source locator and result digest, timestamp, limits, elapsed time, bytes/tokens/cost, outcome or fallback reason. Link fact IDs and consumed spans through pack, planner/worker/reviewer/recovery projection, run, stage, head and receipt. Verify revisions independently on resume; invalidate changed inputs even on a provider-only change. Deduplicate identical verified requests. Test missing, malformed, hostile, duplicate, stale, timed-out and exhausted inputs. Equivalent fallback needs its own provenance; surface optional omissions and block missing required facts. Availability and rendered views are not consumption.

For downstream owners: run [lifecycle live checks](../story-lifecycle/tasks.md) §9 on installed main, including lost ownership, missing binding and forbidden writes. Keep injected faults separate from real runs. Require three consecutive eligible unscoped real issues through READY without supplied graph, forced model/provider scope or controller edits; then demonstrate small and multi-node stories through authorized merge and verified Done for #1438. Record dated baseline and per-run raw evidence for time to READY/merge/Done, first-attempt acceptance, failed tokens, context bytes and repeated retrieval, free-worker contribution, interventions, recovery success and accepted work per quota or cost (report zero spend separately). Do not infer savings. See [handoff](tasks.md) for what remains open now.
