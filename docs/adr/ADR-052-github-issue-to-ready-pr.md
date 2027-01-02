# ADR-052: Verdict builds a GitHub issue through to a ready PR

**Original ADR:** Accepted by the operator on 2026-11-23. **[Amendment 1](#amendment-1-narrow-automatic-merge-option-b): Accepted by the operator on 2026-12-14.** It amends Decisions 3 and 6 and the first three Consequences. Acceptance enables nothing by itself: automatic merge also needs the implementation and the A5 prerequisites demonstrated, then the operator's separate signed grant for one story (A5, steps 2 and 3). Until then the original text governs and Verdict never merges. **[Amendment 2](#amendment-2-automatic-merge-from-the-first-delivery): Accepted by the operator on 2026-12-30.** It removes one waiting condition from Amendment 1 and enables nothing by itself.
**Date:** 2026-11-23
**Deciders:** Operator
**Relates to:** [ADR-036](ADR-036-goal-to-receipt-orchestration.md) (goal-to-receipt orchestration), [ADR-049](ADR-049-cost-policy-and-unknown-handling.md) (cost policy), [ADR-051](ADR-051-planner-frontier-from-ratings.md) (frontier planner), [AGENTS.md](../../AGENTS.md) (release train, Definition of Done)

## Context

`verdict orchestrate --openspec-change ID` runs plan → task graph → workers → review → receipt, and stops at a run-internal integration commit. Today the controller pushes the branch, opens the PR, watches CI and does the post-merge work.

One real story finished this way on 2026-11-20 (PR #1191), after the operator hand-tuned the goal over attempts 7–15.

The backlog is GitHub Issues, labelled `type/story`, `size:*`, `horizon:*` and `operator-only`. Research (2026-11-23) compared GitHub Copilot cloud agent controls from primary sources: docs.github.com/en/copilot/concepts/agents/coding-agent/about-coding-agent and docs.github.com/en/copilot/concepts/security-governance-and-network-settings/risks-and-mitigations. Under those docs, only users with write access trigger the agent; it pushes to its own branch under branch protection; it opens draft PRs and cannot approve or merge; hidden characters in issue text are filtered; fixing red CI ("Watch and fix") is opt-in. OpenHands and SWE-agent were compared from secondary sources only.

## Decisions

The operator agreed every decision below on 2026-11-23, in three rounds of researched options.

1. **The operator names the issue (agreed, round 1).** `verdict build-issue N` accepts an issue only if:
   - it is labelled `type/story` and not `operator-only`;
   - the operator opened it;
   - it has no open dependencies;
   - it has `## Goal` and `## Acceptance check` sections.

   Otherwise it refuses with a named reason. Verdict never picks an issue on its own.

   **Amended for checked intake (2026-12-18):** `verdict build-issue N` is a read-only, staged check and writes an append-only decision under the shared per-repository Verdict home. An accepted record is not permission to act later: every consumer calls `verify_intake` and then `recheck_eligibility` immediately before acting. Sections remain untrusted data; #1434 owns binding the accepted content digest to a run.
2. **Spec draft first, then operator approval (agreed, round 1).** Verdict drafts an OpenSpec change from the issue (proposal, design, tasks, spec delta) and opens it as a design PR. Building starts only after the operator approves or merges that PR.
3. **Draft PR, marked ready when green (agreed, round 1).** Verdict pushes through vgate to `verdict/issue-N-<slug>` and opens a draft PR that links the receipt. It marks the PR ready only when two things hold: a cross-family review has passed, and CI is green. The operator merges. Verdict never approves or merges. **Amended (Amendment 1, accepted 2026-12-14):** Verdict still never approves; it may squash-merge a story's build PR only in the narrow case Amendment 1 defines. In every other case this decision stands.
4. **Red CI gets a bounded fix loop, 2 tries (agreed, round 1).** Verdict reruns known-flaky jobs. For a real failure, it feeds the failing log to a repair run and pushes the fix. It stops after 2 fix attempts and hands over with the evidence.
5. **Issue text is untrusted data (derived from decision 1 and AGENTS.md).** Only parsed sections (Goal, Outcome, Acceptance check) form the goal. Hidden content (HTML comments, zero-width characters) is stripped before anything reaches a model, as GitHub's filter does. Issue text is never interpolated into a shell command.
6. **Credential: the existing `gh` login (agreed, round 2).** Verdict uses the `gh` authentication already on this host. It needs no new token. Its actions show as the operator. Every push still goes through vgate, and Verdict never merges. **Amended (Amendment 1, accepted 2026-12-14):** the merge itself, where Amendment 1 allows it, uses a separate least-privilege identity, not the operator's login. Everything else keeps this decision.
7. **Reviewer: a cross-family review before ready (agreed, round 2).** If the in-run reviewer fell back to the same model family, Verdict runs an extra OpenCodeReview pass on the PR from another family. If no other family is available, the PR stays draft and Verdict tells the operator.
8. **Trial story: #1214 L1g (agreed, round 2).** The first story through the pipeline is #1214: a pre-dispatch check for test runner, scope and owned files, the failure class behind real-story attempts 7–11.

9. **Post-merge: reinstall, check, draft the DoD file (agreed, round 3).** Verdict reinstalls installed main outside the :00/:20 runs, runs the story's acceptance check live, drafts the DoD evidence file from the raw output, and reports what passed. Confirmation by a non-author (DoD part 7) and committing the DoD file stay with the operator or another agent.
10. **Build delivery first (agreed, round 3).** Order: (1) `deliver` (push, draft PR, the ready gate with the extra cross-family review); (2) `build-issue` intake; (3) spec drafting; (4) the CI fix loop; (5) the trial on #1214.
11. **pr-watch moves to GitHub in the CI-loop story (agreed, round 3).** Status goes to the GitHub issue and PR instead of Linear.
12. **Verdict builds the pipeline itself (agreed, round 3).** Once a story's design is merged, Verdict builds it with `verdict orchestrate --openspec-change`. Until `deliver` exists, the controller pushes the branch and opens the PR by hand.

## Consequences

- Verdict takes work only when the operator names an issue. Merging stays with the operator. **Amended (Amendment 1, accepted 2026-12-14):** merging stays with the operator except for a story the operator opted in with `merge:auto` that meets every condition of Amendment 1.
- Each story needs two operator touches: approving the design PR and merging the build PR. **Amended (Amendment 1, accepted 2026-12-14):** opting in replaces manual build merge with applying `merge:auto` after design approval and merge, then independently confirming that label event (A1.1). All other stories keep the original two touches.
- Using the existing `gh` login means Verdict's GitHub actions run with the operator's full token scope, so they appear as the operator's own. The guardrails are vgate on every push, never approving or merging, and the bounded fix loop. **Amended (Amendment 1, accepted 2026-12-14):** "never merging" becomes "never merging outside Amendment 1"; the one permitted merge uses its own identity.
- The first stories are built through `verdict orchestrate` while delivery is still manual, so gaps in Verdict's own build path show up early.

## Amendment 1: narrow automatic merge (Option B)

**Status:** Accepted — approved by the operator on 2026-12-14 (recorded on [#1558](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1558)); drafted 2026-12-12. The operator chose Option B on 2026-12-11 (comment on [#1436](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1436), epic [#1432](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432)). This acceptance does not enable automatic merge; see A5.
**Amends:** Decision 3 and Decision 6 above, and the first three Consequences.
**Does not change:** Decisions 1, 2, 4, 5 and 7–12. Verdict still never approves a pull request. The pull request that carries this amendment also clarifies the separate-design path in AGENTS.md step 1 and edits step 7, `docs/decisions/LOG.md` (D28, D37 and a new D40) and the ADR index row, as A4 lists. It does not edit ETHOS.md; the one line ETHOS.md would need is in A4.

### Context

Decisions 3 and 6 leave every merge to the operator. On 2026-12-11 the operator chose one narrow exception: Verdict may squash-merge an opted-in, low- or medium-risk story with an approved design if it meets every condition in A1. A build that fails a readiness gate is not READY and neither actor merges it. Only an otherwise READY build that fails a merge-only condition stops at READY for the operator (A3).

### A1. When Verdict may merge

The sole standalone candidate is one ordinary, non-urgent build eligible for train assembly with no other assembly-eligible story and no train assignment (A4). This proposal explicitly allows that single-story case; it grants no authority over D28's urgent exception or trains. Bind the repository, PR number, head branch (`verdict/issue-N-<slug>`, Decision 3), target `main`, reviewed base SHA and checked head SHA to the run. A changed target or SHA invalidates readiness. With A5 and A6 enabled, Verdict may squash-merge only when all six conditions hold together:

1. **Opt-in.** Only the operator can apply or remove `merge:auto`, by hand on the story issue after design approval and merge. Verdict never writes this label. No repository or epic default counts. Require the current label and its latest event from all pages of `GET /repos/{owner}/{repo}/issues/{issue_number}/events`. Require an addition by the trusted operator account strictly after approval, design merge and the last effective tier change. Missing history, ambiguous ordering, removal or an unreadable actor fail closed. Because Decision 6 lets automation share the operator's login, the actor alone is insufficient. Require independent operator confirmation signing this exact label event, repository, issue, merged design SHA and effective tier. Verify it with the trusted operator key outside the checkout. The signing key must be inaccessible to every automated path. A changed binding requires a fresh opt-in. Without independent proof the label has no effect.
   Include the unique trusted run ID, build PR number, head repository and branch, target repository and branch, exact base and head SHAs and the run ledger's monotonic revision number in the signed payload. Require fresh confirmation on replacement or rebinding, even at identical SHAs. Advance the revision for every head push, target or base transition, including a return to a previous SHA. Require complete ordered history through the commit point for automatic merge. Incomplete history disables automation. Never reuse review, vgate, CI or signatures from an invalidated revision.
   The operator deposits the signed confirmation in the trusted policy store outside the checkout, keyed by repository, PR, run ID and revision. Read the unique current record from that store, verify the entire signed binding against the trusted ledger and live GitHub state, and reject missing, inaccessible, conflicting, stale or invalid records. Never accept a signature supplied by the worker or the PR body.
2. **Risk tier low or medium.** The effective tier on that head, as A2 defines it. High never merges automatically. Any unresolved raise above the approved tier, including low to medium, disqualifies automatic merge even before first opt-in. Require a changed design approved at the new tier and a subsequent operator reapplication of `merge:auto`.
3. **Operator-approved design.** Bind the build to its operator-approved OpenSpec change or ADR already merged on `main` under Decision 2, including the declared tier. No automatic merge may add, remove, rename or modify any design artifact, including another story's, anywhere in the tree. The sole OpenSpec exception is marking demonstrably completed tasks in that approved change's `tasks.md` from `[ ]` to `[x]` without other edits. Require evidence of the original task and completion; missing approval, unverifiable scope or a changed design goes to the operator.
4. **Cross-family review passed on the exact head.** Require an explicit pass bound to the verified base and candidate head. A skipped, empty or errored review is not a pass. Establish authorship for every commit reachable from the head but not the verified base (`base..head`), including CI repairs. Require a reviewer outside every contributing family. Any push or base change invalidates review. Missing authorship or unverifiable independence blocks READY for both actors.

   For automatic merge only, require the trusted run ledger (#1434) to bind each such SHA to the run, approved design and all author model families. Require a recorded worker commit and a continuous, verified chain for any repairs. Before each repair push, record its intent (run, story, previous head, target head) in the run event log. A gap, unrecorded commit or mismatch disqualifies automation. Unrelated commits already reachable from the verified base are not worker changes.
   The review must cover the full diff against the verified base, original specification and test intent, and Code Review Graph impact for that revision (#1436). Missing inputs or partial coverage block READY. This evidence requirement is separate from the research-gated OCR changes.
5. **Required checks green on the exact head.** At readiness and again at merge, enumerate the effective requirements for the target `main` from branch protection and all applicable rulesets, including required source identities. Match them against all pages of checks and statuses on the exact SHA. An empty, incomplete, unreadable or ambiguous requirement set blocks READY for both actors. Missing, pending, skipped, cancelled or wrong-source results are not green. Require vgate for that push. The reviewed base SHA must equal the current tip of `main`, and the checked head must include that exact base.
6. **Pinned merge.** Both actors use `gh pr merge <n> --squash --match-head-commit <sha>`, with the SHA that conditions 4 and 5 verified. The pin protects only the head. Automatic merge additionally requires server enforcement that the repository, PR target `main` and exact reviewed base SHA still match when the merge commits. An ancestry check cannot detect a rewind. No `--admin`, GitHub auto-merge flag or protection bypass. A changed binding stops the attempt; revalidate from condition 1 without retrying a different SHA in the same pass.

Throughout this amendment the verified base and reviewed base are the same exact `main` SHA; the checked head is the exact candidate SHA reviewed against it. Evidence for different pairs cannot be combined.

The authorization commit point is the server's atomic update of `main`, not the client's last read or request submission. The trusted authority must enforce all conditions through that point, including opt-in, review, effective checks, standalone eligibility and the enable switch. Label removal or disablement ordered before that update must prevent it; later revocation applies to subsequent attempts. Polling, a local lock or the head pin alone cannot supply this guarantee. If this coordination cannot be demonstrated, automatic merge stays disabled. No such enforcement is claimed for today's setup.

Anything unknown, unreadable or ambiguous counts as not met. Unknown is never healthy.

After a merge Verdict records the reviewed head SHA and the landed commit SHA separately and then runs the post-merge work of Decision 9. If the merge call times out or reports a duplicate, Verdict reads the PR state from GitHub and reconciles. It never merges the same PR a second time on a guess.

### A2. Risk tiers

**Who sets the tier.** Three parties can set it, and none of them can lower it afterwards:

- The **merged design** declares it (`Risk tier: low | medium | high` in the story's OpenSpec proposal or ADR). The operator approves the tier by merging the design PR (Decision 2). Verdict's spec drafter may propose a tier in the draft, but a proposal has no effect until the design is merged. A design with no tier, or whose tier cannot be parsed, counts as high.
- A **deterministic classifier** in Verdict's trusted runtime computes a floor from the PR's actual diff on the exact head, using the rules below. It is code reading a policy file that lives outside the candidate checkout. It is not a model.
- The **cross-family reviewer** may raise the tier: a review finding that the change is riskier than declared makes the effective tier high.

The initial effective tier is established at design merge. If there has been no subsequent change, use that instant for A1.1. Unknown history is not evidence of no change. A low-to-medium raise comes from the classifier floor, not a reviewer. Medium qualifies only when the approved tier is already medium and no raise is outstanding. Either kind of raise invalidates opt-in.

The effective tier is the highest of the declared tier, the classifier floor and any reviewer raise. No model, worker or Verdict run can lower it. Only the operator can lower it, by approving a changed design. If the effective tier is above the declared one, or is high, **automatic merge stops**. Verdict names the rule that raised the tier. The tier decision does not grant READY: if a readiness gate fails, neither actor merges. Only an otherwise READY build goes to the operator for manual merge (A3).

A raise at any time, including after the label was applied, invalidates the opt-in. Automatic merge can resume only after the operator approves a changed design and applies the label again (A1, condition 1), and only if all six conditions hold. High risk never qualifies.

Classify the entire diff, including both paths of renames and every change type. Every path and change must be covered by the approved design and the applicable tier definition. For medium builds the only permitted changes are in-scope runtime code under `verdict/`, corresponding tests under `tests/` and the task marks allowed by A1.3. A mixed diff containing any unmatched change, even one unrelated script or configuration edit, is high. Missing design scope or classifier evidence is high, never inferred from the PR title.

**What makes a story high risk.** Any one of the following does, and so does anything the classifier cannot place:

- **H1, slow-lane subject.** It changes eligibility, spend or cost accounting, account risk, credentials, or any invariant in the AGENTS.md table or ADR 0001, or a test that enforces one. These are the slow-lane subjects of the [way-of-working guide](../guides/way-of-working.md) and AGENTS.md step 1. Illustrative paths, not an exhaustive policy: `verdict/eligibility.py`, `verdict/cost_ledger.py`, `verdict/expected_cost.py`, `verdict/credentials_registry.py`, `verdict/credentials_store.py`.
- **H2, the merge path and its guards.** It changes anything that decides whether a PR may merge or be marked ready: vgate and `verdict/gate.py`, `proof/`, `.github/` (workflows, CODEOWNERS), the delivery, ready-gate, review and PR-watch modules (`verdict/orchestration/deliver*.py`, `verdict/orchestration/ready_gate.py`, `verdict/orchestration/repo_gates.py`, `verdict/orchestration/review.py`, `verdict/pr_watcher*.py`), review admission (`verdict/admission.py`), the tier policy file and classifier, or the merge identity and its configuration.
- **H3, release and supply chain.** It changes release, publish or container workflows, `pyproject.toml` dependencies or `uv.lock`.
- **H4, governance text.** It changes an ADR, `AGENTS.md`, `ETHOS.md`, `CLAUDE.md`, `docs/decisions/LOG.md`, any OpenSpec file or any other design artifact, except the completed-task marks allowed by A1.3. This amendment itself requires operator approval; high risk rules out automatic, not manual, merge.
- **H5, over a slice.** It is larger than one story slice: more than 400 changed lines or more than 5 files (way-of-working, section 3).
- **H6, weakened proof.** It deletes or skips a test, adds an `xfail`, loosens an assertion, or touches `docs/proof/` bundles.
- **H7, a train.** It is an `integration/<epic>` PR (AGENTS.md step 5).
- **H8, not placeable.** The issue is `operator-only`, the tier is missing or unparseable, or the classifier fails or cannot read its policy.

**Medium** means all of these hold and no H-rule fires: the build implements a separately approved and merged OpenSpec delta (A1.3), changes runtime behaviour under `verdict/` outside H1 and H2 with tests under `tests/`, changes at most 400 lines and 5 files, and the operator explicitly attests in the approved design that one squash revert undoes the build. The classifier checks the attestation, never infers reversibility. The ordinary fast lane (AGENTS.md step 1) still carries the delta in the same PR. Such a combined design and build PR needs operator approval and cannot use this exception. A story following Decision 2's separate design path does not resubmit that delta in the build.

**Low** means no H-rule fires and every changed file is documentation outside H4, an added or extended test, or a comment, with no change to any non-test Python, TypeScript, workflow or configuration file. A build meeting neither definition is high. At launch low and medium are treated the same; the operator can later narrow the opt-in to low only.

The H-rules above are the categories the operator approves. The exact path globs live in the trusted policy file S04 builds, and they are reviewed in S04's OpenSpec change. Changing that file is itself H2.

### A3. Who merges


**READY has its own bar.** A story reaches READY, for the operator or for Verdict, only with every required check green on the exact head and an independent (cross-family) review of that head that passed (A1, conditions 4 and 5). Without both it is not READY, whatever the label or tier says.

**Scope of the new controls.** Before enablement the existing operator workflow remains in force. After enablement the S04 signature, trusted run ledger and server-side automation controls are prerequisites for Verdict, not for the operator. Manual evidence cannot enable automatic merge.

For manual readiness use trusted GitHub ref history, check runs and independent review artifacts plus the matching host vgate push log. If earlier history is incomplete, start a new trusted interval: the operator records the full PR binding and GitHub audit cursor outside the checkout before the next legitimate gated push. Require the hook result for that push and newly generated review and CI for the resulting exact revision. Verify uninterrupted ref history from that boundary through the final read. No old artifact qualifies just because its SHA matches. Do not manufacture an empty push to recreate proof. If no fresh boundary can be established, or identity, freshness, routing or a required result remains unknown, block merge.
**Manual race.** The operator checks the full binding immediately before merge. That read is not atomic with the update. A base move or retarget in the gap may escape the head pin. Afterwards verify the actual destination repository and branch, PR number, source repository and branch, reviewed base and head, revision history and resulting squash commit against the recorded binding. Check the commit's parent and inclusion on the intended `main`. Any discrepancy or uncertainty blocks closeout and requires operator investigation and fresh proof. This residual manual risk is not permitted for automatic merge.

**Train routing takes precedence over the table.** Both actors need positive evidence of standalone eligibility to merge an ordinary story directly. If a train is required, or membership is unknown, changing or disputed, neither actor may merge the individual story. Reconcile routing first. Only D28's existing urgent single-fix exception remains available to the operator. An individual PR's green checks cannot substitute for the integration head's gates. For a PR targeting `main`, failure to include the current base or prove its exact match blocks readiness, not just automatic merge.

| Case | Merging actor |
|---|---|
| Standalone build allowed by D28 meets all six conditions of A1, with A5 and A6 enabled | **Verdict**, through the separate least-privilege merge identity |
| Head or base moved, authorship unverifiable, independent review missing or not passed, or required checks missing or not green | **Neither.** Not READY. Revalidate the current head and base; wait, repair or block until both gates pass |
| Otherwise READY build fails a merge-only condition, such as high risk, a tier raise, missing opt-in or no separately merged design on the ordinary fast lane | **Operator.** Verdict names the failed condition. Missing mandatory slow-lane approval blocks both actors; this is not a waiver |
| Design PR, ADR, new or revised OpenSpec proposal, design or spec delta, or any PR touching governance text (H4) | **Operator**, always. Recording completed tasks against the already approved change is not a new design approval (A1.3) |
| `integration/<epic>` train PR (H7) | **Operator**, after the D28 checks below |
| Urgent single fix straight to `main` (D28) | **Operator** |
| Amendment not yet approved, S04 guards not built, or the enable switch off | **Operator.** Verdict never merges |

### A4. Reconciliation with D28 and AGENTS.md step 7

**Train assembly is not READY for merge.** For D28, an assembly-eligible story is a completed branch with its required design authority, local proof and independent exact-head review. Count those stories for A1 before per-PR CI. Two or more go to the train even if no individual PR has run CI. The PR targeting `main` is the one that must pass the READY gates. For a train, run CI once on the integration head, require vgate, exact-head review and all three D28 checks, and leave merge to the operator. This distinction grants no new manual or automatic merge authority.

**AGENTS.md step 7** supplies the head-pinned command shared by both actors. It does not guarantee an atomic base check. Only the proposed automated path must also enforce the server-side conditions in A1.6. Steps 3 and 6 continue to require independent review and required checks. Count assembly-eligible branches before CI to choose the standalone or train path, then require CI on the chosen PR head and recheck routing before merge. One unchecked branch does not disappear from the train count.

**D28 (merge flow)** governs trains: when two or more reviewed stories are ready, they merge into `integration/train-<n>`, CI runs once, and one PR goes to `main` pinned with `--match-head-commit`. Its amendment adds, before that merge, a live `verdict autodev --allow-live` from the train head, `verdict doctor` from the train head, and a whole-repo review by a family different from every story author. Automatic merge does not touch D28:

- As an additional restriction on A1, require the trusted release controller to confirm standalone eligibility and exclude conflicting train decisions through merge. If that coordination is unavailable, membership changes or D28 requires a train, Verdict does not merge. Leave train assembly to the operator's controller under D28. This amendment gives Verdict no authority to create, change or merge a train.
- A train PR is high risk (H7), so it is always an operator merge, and the three D28 checks remain required before it.
- The whole-repo behaviour review exists because per-diff review misses what only the integrated head shows. A story that merges alone has no integrated head, so condition 4 (a cross-family review of the exact diff) is the review D28 asks for per story ("each story keeps its own branch and its own cross-family review").
- D28's allowance for a single urgent fix straight to `main` stays an operator action.

Where D28 says "the controller merges", it means the operator's controller acting on the operator's instruction. That does not become Verdict's own authority. The decision log records the proposal as D40, with a dated note under D28 and an inline qualification of D37's operator-merge bullet.

**ETHOS.md** (the operator edits it; this pull request does not). Its Focus line says a story ends as "a PR ready for the operator's merge". That stays true for every case except A1. If the operator wants the line to match, the proposed wording is: "... a GitHub issue through to a PR ready for the operator's merge (or, for a story the operator labelled `merge:auto` that meets ADR-052 Amendment 1, merged by Verdict; off until #1436 S04 is built) ...". Until the operator changes it, the unchanged line is accurate, because merge authority is off.

### A5. What must exist before merge is enabled

Authorization and implementation are separate pull requests (S04). The implementation depends on S02 (#1434) for the durable lifecycle and on the delivery and CI gates. Before Verdict can merge anything:

- The merge runs in a trusted runtime outside the candidate checkout. Workers and candidate code cannot read, invoke or modify the operator login, signing key, merge identity, credential helpers or privileged sessions. Keep policy, gates, classifier and authority outside their control. Decision 6 describes the trusted delivery identity, not worker access. Only trusted components may perform privileged operations through narrow interfaces; delivery cannot merge and workers cannot push directly. Test that candidate code cannot exercise either identity, label, approve, merge or bypass the trusted vgate push path.
- The delivery GitHub client keeps its no-merge, no-approve, no-close and no-label surface and the test that enforces it (`tests/test_deliver_github_surface.py`). This amendment grants no label writes. Any separate proposal for `wip` on a newly opened design PR or `acceptance-red` on a newly opened alert issue needs its own approval and tests and cannot authorize `merge:auto`. Neither #1507 nor #1499 may rely on this amendment for that permission. The #1434 lifecycle records the resulting effects but gains no label-write authority. Merge is a separate component in the trusted runtime, not a method on that client.
- #1434 owns the durable binding from (repository, issue, content digest) to a run, the run's stages, reconciliation and closeout. The merge component reads that binding; it does not keep its own, and closeout after a merge belongs to #1434, not to this amendment.
- The Verdict home is per repository and is never taken from the current working directory. The repository's origin is resolved by the one shared origin resolver, which the delivery component owns; the merge component calls it and does not parse remotes itself. If the origin cannot be resolved or does not match the bound repository, merge stays off for that run.
- The merge identity is least-privilege and separate from the operator's login. This does not authenticate the opt-in. Before enablement the operator pins the GitHub account ID and public verification key in operator-controlled policy outside the checkout, verifies the fingerprint independently and demonstrates that worker and merge identities cannot alter them or sign confirmations. Validate each A1.1 signature against that pin and the complete binding. Missing, revoked or changed trust anchors invalidate outstanding authorizations. Disable and drain before replacing an anchor.
- Before enablement, demonstrate with the actual merge identity and repository rules that a base advance, rewind, retarget, label removal or switch disablement between successful preflight and the commit point prevents the merge. Test concurrent train selection and changes to required checks or review, too. Record the effective protections and denied race cases. Do not assume GitHub provides this guarantee. If any cannot be enforced and verified, keep automatic merge disabled.
- Tests cover: a shared-login label without operator proof, a replayed confirmation, a label before design merge, incomplete event history, a changed head, a base advance or retargeting between validation and merge, missing server-side enforcement, a second ready story triggering D28, a ruleset-only check, a wrong check source, unknown authorship, a same-family reviewer, incomplete diff or impact coverage, a tampered policy file, a duplicate or ambiguous merge, and an interrupted CI repair.
- Exercise a medium build with an unrelated edit, a second reviewed story arriving before merge, unknown train membership and a stale reviewed base still reachable from the candidate head. None may automatically merge. Neither train case permits manual standalone fallback. Move the head and base away and back separately: reject replayed signatures, reviews and CI in both cases, including when a transition record is missing.
- Replace the build PR or rebind the run at identical SHAs. Reject the old signature. With the trusted ledger unavailable, reject automatic merge; verify that manual readiness still requires fresh independent review, all required CI and vgate and cannot reuse stale evidence.
- Raise low to medium before first opt-in and again after a valid opt-in. Reject signing alone, approval without a changed design, reuse of the old label after revised approval and reuse of the prior signature. Exercise successful requalification only after changed design approval and merge, a fresh operator label, a fresh valid signature and all other gates. Repeat refusal with an unreadable signature store.
- Race two controllers for the proof grant, interrupt before and after submission and lose the server reply. At most one submission can occur. Restart must reconcile, never resubmit. Simulate manual retargeting during the final gap and verify that the wrong destination blocks closeout.
- Respect the order on #1432: delivery fixes, intake and design/repair work, then three consecutive unscoped runs to a ready PR before S04. Those runs do not merge automatically and are distinct from the live merge proof in A6. **Amended (Amendment 2, accepted 2026-12-30):** the three runs are no longer required.

### A6. Enablement, measure, reversal

Merge authority is off by default. Today the server and authorization guarantees are unproven, so the exception cannot be used. The first authorized merge is validation **after** limited enablement, not a prerequisite for it:

1. The operator approves and lands this amendment. That alone enables nothing.
2. In a separate change, implement S04 and demonstrate every A5 prerequisite, including the denied race cases, with automatic merge still off.
3. Only after A5 demonstrates server enforcement may the operator switch on proof mode for one qualifying story. The grant is the operator's signed A1.1 confirmation, not a second credential. Give it a unique signed grant ID. Under every gate in A1–A6, atomically and durably consume that ID in the trusted store before submission, binding one exclusive attempt to the approved revision. Only the winner may submit once. A failed or uncertain claim permits no submission. Consumption prevents reuse, not revocation: require the live label, switch and all other checks through the commit point.
4. After the attempt, reconcile the full binding, PR, merge commit and `main` while proof mode is still on, then disable proof mode. **Amended (operator, 2027-01-02):** the order was the reverse. Verdict records a merge as its own only if the switch is on when it observes the result. Retain the evidence. On interruption, reconcile without resubmitting, even if the process may have stopped before sending. Failure or ambiguity blocks all further automation pending operator resolution. Never rearm a consumed grant. Any new attempt needs fresh operator authorization. Even a successful proof does not enable other stories: that requires a separate operator decision and each story's own opt-in.

The same single-use rule applies after proof mode. Interruption or timeout never restores a grant ID. Reconcile first; if no merge occurred, the operator must authorize another attempt with a new signed ID and current evidence. Reapply the label whenever A1 or A2 invalidated it. An unresolved outcome bars a new grant.

At enablement the operator pins the approved governance revision in the trusted policy. Require continuing agreement with the effective governance on `main` through the A1 commit point. A missing, superseded, reverted or mismatched authorization disables automation. Before reverting the amendment, switch off the trusted authority, drain or reconcile every in-flight merge and verify that none can commit under the withdrawn policy. A checkout edit alone cannot revoke an external credential.

Measure: operator interventions per merged story; READY stops by failed condition; auto-merged stories later reverted or followed by a fix. Remove `merge:auto` for one story or switch authority off globally to restore operator-only merging, subject to the commit point in A1.

## Amendment 2: automatic merge from the first delivery

**Status:** Accepted by the operator on 2026-12-30 (session instruction: automatic merges, not human merges; scope confirmed as both agent-handled pull requests and Verdict's own). This acceptance does not enable automatic merge.
**Amends:** the last bullet of Amendment 1, A5. It also replaces the merge half of the 2026-12-26 operator decision on [#1432](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432#issuecomment-8101862713), which kept operator merges for the first three Verdict deliveries. The rest of that decision stands: operator design approval, and three verified deliveries before delegated design approval is considered. Whether an automatically merged delivery counts toward those three is not decided here; until the operator decides, it does not count.

1. **No waiting count.** A story that meets every condition of A1 may merge automatically once A5 and A6 are satisfied, including the first story Verdict delivers. Three consecutive ready runs are not a prerequisite.
2. **Release proof.** #1602 and #1603 may use an automatic merge when A1, A5 and A6 all hold. Otherwise the operator merges and the proof records it as a manual step.
3. **Everything else stands.** The `merge:auto` label and its signed confirmation, the risk tiers, the operator-approved design, the cross-family review and green checks on the exact head, the pinned merge, the separate merge identity, the demonstrated server enforcement and the default-off switch are unchanged. If the A5 enforcement cannot be demonstrated, automatic merge stays off.
4. **Design approval is unchanged.** Decision 2 still needs the operator. [#1776](https://github.com/mrnicholasbcarter-code/verdict-core/pull/1776) proposes changing that separately and is not adopted here.

**Risk accepted:** automatic merge can start with less delivery history. The compensating controls are A1 to A6, and A6 still limits the first merge to one story under a single-use signed grant.

**Follow-up (done in #1436):** `_merge_binding_guard` in `verdict/orchestration/merge_guard.py` no longer counts ready runs.
