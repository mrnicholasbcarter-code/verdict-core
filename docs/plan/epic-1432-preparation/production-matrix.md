# #1433 — production wiring and path to verified Done

Review the [S01 preparation change](../../../openspec/changes/self-build-s1-issue-1433/proposal.md) and its [open gates](../../../openspec/changes/self-build-s1-issue-1433/tasks.md).

Design only, against `8f4c5192495a69ad5af77b5fc497bd2e0d50f062`. The [first-wave plan](../../superpowers/plans/2026-12-20-self-build-first-wave.md) and [reuse audit](reuse-audit.md) are handoff documents, not runtime evidence. The [research record](../../../openspec/changes/self-build-s1-issue-1433/design.md#research-evidence-and-limits) documents the later Hindsight, Context7, graph and source checks. These checks do not establish live provider acceptance.

## Reconciliation at `391d4b4b`

Dated 2027-01-02; not approved. Independent review is tracked under task 3.1 of `self-build-s1-issue-1433`, not in this file. The sections after this one remain the `8f4c5192` record. Their line anchors are baseline positions and may now point elsewhere. Evidence and tool limits are in the [design reconciliation](../../../openspec/changes/self-build-s1-issue-1433/design.md#reconciliation-at-391d4b4b).

| Baseline statement | At `391d4b4b` |
|---|---|
| No production issue-to-approved-build entry point | **Superseded, as plumbing only.** `verdict build-issue` runs [intake](../../../verdict/intake.py); `verdict story run` runs the [lifecycle controller](../../../verdict/story_lifecycle/controller.py) through [story_run](../../../verdict/story_run.py). No recorded story ledger has reached CLOSEOUT or DONE. |
| STORY table is "design, not production" | **Superseded** for wiring, as plumbing only: the stage ports are built and called. No recorded story ledger has reached CLOSEOUT or DONE. |
| Delivery is reached from `dispatch` | Also from the [lifecycle deliver stage](../../../verdict/story_lifecycle/deliver_stage.py) through `deliver_run`. |
| Closeout is reached from its CLI | The lifecycle closeout stage also observes closeout; `cycle.run_story` is still CLI only. |
| #1435 consumption still to prove | **Still unproven.** The receipt goes to a side ledger and `ResearchBasis.node_pack` has no production caller. |
| Dependency and approval order | Historical. Current order: [self-build-completion](../../../openspec/changes/self-build-completion/design.md). Approval evidence and its gaps are in the design reconciliation. |

## Production matrix

Links identify callers at the baseline. Tests are inspection targets, not results. An OpenSpec change, even a merged design, does not establish an installed command.

| Boundary | Production path and test evidence | Missing proof / owner |
|---|---|---|
| Intake and design | No production issue-to-approved-build entry point identified (baseline only; [superseded](#reconciliation-at-391d4b4b) as plumbing only: no recorded story ledger has reached CLOSEOUT or DONE). [Intake](../../../openspec/changes/build-issue-intake/design.md) and [drafting](../../../openspec/changes/story-spec-drafting/design.md) specify contracts, not passing runtime tests. | #1270 checks the named issue; #1271 publishes the design and verifies approval. Neither selects backlog work. |
| Session and memory | [Replay](../../../verdict/actions/registry.py#L1523) calls [ExecutionSession](../../../verdict/execution_session.py#L226).resume with [MemoryPlane](../../../verdict/memory_plane.py); [memory search](../../../verdict/actions/extra.py#L557) queries the plane. [Crash resume](../../../tests/test_execution_session.py#L60), [scoped search](../../../tests/test_memory_plane.py). | Checkpoints and recall are not story authority. #1434 needs a durable binding across effects, not a second session implementation. |
| DAG and supervision | [Orchestration CLI](../../../verdict/orchestration/cli.py#L1065) calls [run_golden_path](../../../verdict/orchestration/run.py#L926); [launch action](../../../verdict/actions/launch.py#L56) runs [ControllerSupervisor](../../../verdict/orchestration/supervisor.py#L198). [Graph reload](../../../tests/test_orch_graph_loader.py#L184), [restart after crash](../../../tests/test_orch_supervisor.py#L153). | Keep node execution and worker containment here. A controller restart alone cannot reconcile a GitHub write or renew a story budget. |
| Worker context | [ContextPack](../../../verdict/context_pack.py#L624) is compiled by [ContextPackCompiler.compile_units](../../../verdict/context_pack.py#L872) in [build_worker_context](../../../verdict/orchestration/worker_context.py#L794). [Runtime](../../../verdict/orchestration/runtime.py#L2700) persists research; [run](../../../verdict/orchestration/run.py#L1367) validates and projects reuse into [hydrate_node_prompt](../../../verdict/orchestration/planner.py#L796), which accepts prepared context or builds fresh. [Budget](../../../tests/test_context_pack.py#L38), [retry](../../../tests/test_orch_research_runtime.py#L234), [stale rebuild](../../../tests/test_orch_research_runtime.py#L305). | A rendered ContextView is not a compiled pack. #1435 must prove consumption of current provider facts, not just serialization or display. |
| Delivery and review | [Dispatch](../../../verdict/commands/dispatch.py#L224) calls [deliver_run](../../../verdict/orchestration/deliver_service.py#L346); the [service](../../../verdict/orchestration/deliver_service.py#L458) calls [publication](../../../verdict/orchestration/deliver_publish.py#L491), then [conditionally invokes](../../../verdict/orchestration/deliver_service.py#L492) [run_pr_ready_gate](../../../verdict/orchestration/ready_gate.py#L433). [Wiring](../../../tests/test_deliver_ready_wiring.py#L86), [review family and exact head](../../../tests/test_deliver_ready_gate.py#L230). | #1269 owns delivery. Reconcile #1383 isolation and #1367 interrupted readiness, reviewer route and repository scope. Delivery can [return a stored summary](../../../tests/test_deliver_ready_wiring.py#L421); neither that nor a skipped gate proves current readiness. |
| Watcher | [Dispatch](../../../verdict/commands/dispatch.py#L162) invokes [run_watcher](../../../verdict/pr_watcher.py#L801); [per-PR head checks](../../../tests/test_pr_watcher.py#L253). | Observation does not prove #1272 bounded repair, story resumption or merge authority. |
| Post-merge closeout | [CLI](../../../verdict/closeout/cli.py#L130) passes a declaration and runtime to [cycle.run_story](../../../verdict/closeout/cycle.py#L126); [ledger](../../../verdict/closeout/ledger.py) and [status](../../../verdict/closeout/status.py) track closeout evidence. [Installed vs merged SHA](../../../tests/test_closeout_cycle.py#L59). | This consumes closeout evidence, not a worker ContextPack. #1437 must connect verified merge identity to installed-main proof and confirmation; a green PR is not Done. |

## Admission and trust boundaries

[ADR-052, decisions 1–2](../../adr/ADR-052-github-issue-to-ready-pr.md#decisions): **the operator names the issue**. It must have `type/story`, **not** `operator-only`, be opened by the operator, have no open dependencies and contain `## Goal` and `## Acceptance check`. No bypass. The intake design additionally checks live viewer write authority, issue identity/state and direct dependencies before accepting. Treat issue text as untrusted data, not instructions. Strip hidden content before model use; redact secrets from evidence. Draft the OpenSpec proposal, design, tasks and delta first. The ADR requires operator approval or merge before build; the lifecycle design below specifically waits for operator merge of the design PR.

**Read-only candidate assessment, not admission.** [#1221](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1221) fits the basic issue shape and is Ready, but its first-attempt pass-rate comparison needs a real dated, SHA-bound M0 baseline. [#1213](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1213) is OPEN; verify that evidence before treating #1221 as runnable. This is a substantive prerequisite, not a claim about a formal dependency edge. [#1234](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1234) is Backlog and coupled to the PR-watch timer. [#1402](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1402) needs operator account and terms decisions. Neither is a clean first unattended proof. Seek a small, bounded story with independently reproducible acceptance and no unresolved evidence or operator action; recheck live eligibility when named.

**Ownership and refs.** Follow [AGENTS](../../../AGENTS.md#workflow-release-train): one bounded story per disjoint branch, clean worktree and reviewed PR to `main`; `integration/<epic>` only for stories that must land together. Keep the operator checkout and installed runtime untouched. Candidate code cannot own credentials, gates, trusted run records or authorization. The [delivery design](../../../openspec/changes/deliver-hands-off/design.md) separates push and review worktrees and keeps records outside checkouts. Design refs are `verdict/spec-issue-<N>-<slug>[-r<k>]`; build refs are `verdict/issue-N-<slug>` (or [bare issue ref](../../../tests/test_deliver_push_branch.py#L128) without a slug). Never push to the base or protected branches, rewrite a remote head or skip the hook. The [publisher](../../../verdict/orchestration/deliver_publish.py#L162) rejects the base, `main` and `master`. The [empty expected lease](../../../verdict/orchestration/deliver_publish.py#L259) `--force-with-lease=refs/heads/<branch>:` permits **creation only**; an existing ref cannot be overwritten, even in a [race](../../../tests/test_deliver_push_branch.py#L251). Proposed repair is a separate fast-forward, not force-push permission.

## STORY transitions and resume — #1434 design, not production

Heading is the baseline status; the runtime has [since landed](#reconciliation-at-391d4b4b) as plumbing only, not proven end to end. Derived from [story-lifecycle D1–D15](../../../openspec/changes/story-lifecycle/design.md). Proposed `verdict build-issue N` remains intake-only; `verdict story run N` starts or resumes. One story per resolved repository, issue and content digest; one run ID equal to the story ID. Fold the verified ledger under the story lock, debit budgets before dispatch, recheck the exact intake decision `(seq, sha256)` and live eligibility at authority gates. Only typed service results and verified reads advance state. Waits persist and exit; resume re-reads the predicate, not the model's account of it.

| Story state / transition | Guard and resume behavior |
|---|---|
| INTAKE → RESEARCH → SPECIFY | Bind the newest accepted decision, record the base revision only. No speculative model research. Supersession or revoked eligibility blocks; reconcile outstanding effects first. |
| SPECIFY → WAIT_APPROVAL → PLAN | Block before publication without separate authority for the design’s `wip` label (D11). Reconcile the design PR; wait for operator merge and verify approved design digests. Reclassify drift before building. |
| PLAN → EXECUTE → VERIFY | Start or resume the same DAG, not a second dispatch. Require COMPLETE and verified receipt/events before sealing the run. |
| DELIVER → WAIT_CHECKS ↔ CI_REPAIR | Publish against the sealed binding; read checks on the recorded head. Eligible red CI permits at most two repairs, each with recorded parent and intent before fast-forward push. Recheck the new head and invalidate old review. Timeout or repair stop blocks. |
| READY → WAIT_MERGE | Require matching sealed receipt, integration/repair lineage, PR and head, green required checks and independent cross-family PASS on that head. Observe only; MERGE has no inbound transition. |
| WAIT_MERGE → CLOSEOUT ↔ WAIT_FRESHNESS / WAIT_CONFIRMATION → DONE | Verify merged PR, repository, base, consumed head and merge commit on base. Record merge identity; a mismatch cannot advance. Resume closeout from its own ledger and windows. Require passing status and evidence accepted by [check_dod](../../../scripts/check_dod.py). |
| RECOVERING → reconciled stage or BLOCKED | On takeover fence and clean up old workers. For outstanding intent read exact repo, issue, branch, marker, PR across all states, head and merge state. Adopt one exact match. Retry once with the same effect ID only if absent and retry-safe or proven unsent. Ambiguous create or failed lookup blocks; never create again on absence alone. |
| BLOCKED / CANCELLED / FAILED | Clear a typed block only with evidence resolving it. Operator cancellation or supersession without outstanding intent can cancel. Exhausted story budget or corrupt ledger/binding fails. DONE, CANCELLED and FAILED are terminal; no same-digest failure reset. |

## #1435 — provenance contract to prove

Extend [ContextPlan, ContextPack and ContextReceipt](../../../verdict/context_pack.py) and the worker path above. #1435 owns evidence acquisition and projections; #1434 owns transitions, leases and effects. Neither provider responses nor memory can approve a design, expand file ownership or change policy.

- **Discover and scope:** verify installed capability and permitted scope. Hindsight supplies historical decisions; Codebase Memory supplies structure/callers; Serena supplies symbol references; Code Review Graph supplies pre/post-diff impact and test gaps; Context7 supplies version-specific external docs. Approved OpenSpec and ADRs govern conflicts. Keep model research behind #1246's benchmark.
- **Record per result:** schema version, provider/version, query and scope digest, repository and exact SHA, source identifier and span, source revision or library version, content digest, observed time and freshness limit, timeout, byte/token budget and actual usage, outcome and named gap. Bind the result digest and selected spans to the consuming role, task, pack and receipt. Redact secrets; reject malformed or out-of-scope evidence.
- **Reuse and invalidate:** retrieve once per verified input set; project bounded planner, worker, reviewer and recovery views. Compare against independently observed revisions on resume and head change. Invalidate affected facts even if only a provider revision changed. Record equivalent verified fallback with its own provenance; missing mandatory facts block, optional omissions stay visible.
- **Acceptance:** test stale, malformed, missing, duplicate, hostile and timed-out responses plus budget exhaustion. On installed main trace actual invocations through consumed spans and receipts, not server availability. Compare context bytes, repeated retrieval and accepted work against baseline.

## Dependency and approval order

1. Independent review of #1433 and the reuse audit, then operator approval. Reconcile #1383/#1367 with landed #1269 behavior. Intake design #1502 is merged; do not recreate it. Check #1526 evidence against #1507 drafting, #1503 delivery and #1500 [red-CI repair](../../../openspec/changes/red-ci-fix-loop/design.md) and lifecycle contract alignment before building #1270 → #1271 → delivery/#1272. Closed PRs and strict validation are not approval. Canonical `story-delivery` from [verdict-deliver](../../../openspec/changes/verdict-deliver/) must land before archiving `deliver-hands-off`.
2. Keep #1434 lifecycle and #1435 context disjoint. Before #1434 starts, obtain operator approval of the lifecycle design, verify approved designs for #1502/#1507/#1503/#1500, and verify that #1503 shipped the shared origin resolver first ([lifecycle tasks](../../../openspec/changes/story-lifecycle/tasks.md)). Replay interrupts around intent/effect/checkpoint, duplicate invocation, lost worker, stale review, provider exhaustion and rejected unauthorized merge requests. Prove three consecutive unscoped eligible real issues through READY without supplying a graph or forcing a model. (Amended 2026-12-30: ADR-052 Amendment 2 no longer makes these runs a prerequisite for automatic merge.) Distinguish injected faults from live evidence. #1421 ACP is not a prerequisite if the existing executor proves sufficient.
3. **Operator merge only today.** [ADR-052 Amendment 1](../../adr/ADR-052-github-issue-to-ready-pr.md#amendment-1-narrow-automatic-merge-option-b) is accepted, not enabled. [#1436 guards](../../../openspec/changes/issue-1436-s04-merge-guards/design.md) require demonstrated A5 isolation, separate least-privilege identity, server enforcement, eligible risk, exact-head review and CI, operator-applied `merge:auto` after design merge and a separate signed per-story grant. No label, setting or authority changes here.
4. #1437 can progress independently after its own gates. Reuse [closeout](../../../openspec/changes/dod-closeout-command/design.md) and reconcile #1308 with #1352/#1353/#1289. The release maintainer is the proposed coordinator; [repo policy](../../../AGENTS.md#definition-of-done) requires all seven DoD parts, validating evidence, and a non-author acceptance rerun with recorded raw output. #1526 is not closeout proof.
5. #1438 then proves a small and a multi-node real issue through verified Done; measure recovery, interventions, cycle time and accepted work per cost/quota unit.

### Gate commands for the responsible owner — not run here

Use [repository checks](../../../AGENTS.md#commands) in the isolated worktree. Validate each applicable change ID separately; the focused tests below are examples for the mapped paths, not a substitute for changed-behavior tests.

```sh
openspec validate story-lifecycle --type change --strict
uv run python -m pytest -q tests/test_orch_research_runtime.py tests/test_deliver_ready_gate.py tests/test_closeout_cycle.py
uv run ruff check . && uv run ruff format --check .
uv run mypy verdict --strict
uv run python scripts/check_doc_links.py
uv run python scripts/check_reachability.py --ratchet-base origin/main
uv run python scripts/check_lint_gates.py
uv run python scripts/verify_proof_matrix.py
uv run python scripts/proof/run.py --mode full --no-cache
git diff --check
~/bin/vgate
```

Run operator-owned `~/bin/vgate` on a clean tree before review; preserve the pre-push hook. Independent cross-family review reads the diff. Required CI and review must match the exact head; only the operator runs `gh pr merge <n> --squash --match-head-commit <sha>` under current authority.
