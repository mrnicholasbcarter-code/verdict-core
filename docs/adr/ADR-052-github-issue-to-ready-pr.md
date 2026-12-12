# ADR-052: Verdict builds a GitHub issue through to a ready PR

**Status:** Accepted — every decision agreed with the operator (2026-11-23, three rounds); not yet implemented. Decisions 3 and 6 and the first three Consequences are amended by [Amendment 1](#amendment-1-narrow-automatic-merge-option-b), which is PROPOSED (drafted 2026-12-12) and awaits operator approval of its wording. Until it is approved and its guards are built, the original text governs and Verdict never merges.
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
2. **Spec draft first, then operator approval (agreed, round 1).** Verdict drafts an OpenSpec change from the issue (proposal, design, tasks, spec delta) and opens it as a design PR. Building starts only after the operator approves or merges that PR.
3. **Draft PR, marked ready when green (agreed, round 1).** Verdict pushes through vgate to `verdict/issue-N-<slug>` and opens a draft PR that links the receipt. It marks the PR ready only when two things hold: a cross-family review has passed, and CI is green. The operator merges. Verdict never approves or merges. **Amended (proposed, Amendment 1):** Verdict still never approves; it may squash-merge a story's build PR only in the narrow case Amendment 1 defines. In every other case this decision stands.
4. **Red CI gets a bounded fix loop, 2 tries (agreed, round 1).** Verdict reruns known-flaky jobs. For a real failure, it feeds the failing log to a repair run and pushes the fix. It stops after 2 fix attempts and hands over with the evidence.
5. **Issue text is untrusted data (derived from decision 1 and AGENTS.md).** Only parsed sections (Goal, Outcome, Acceptance check) form the goal. Hidden content (HTML comments, zero-width characters) is stripped before anything reaches a model, as GitHub's filter does. Issue text is never interpolated into a shell command.
6. **Credential: the existing `gh` login (agreed, round 2).** Verdict uses the `gh` authentication already on this host. It needs no new token. Its actions show as the operator. Every push still goes through vgate, and Verdict never merges. **Amended (proposed, Amendment 1):** the merge itself, where Amendment 1 allows it, uses a separate least-privilege identity, not the operator's login. Everything else keeps this decision.
7. **Reviewer: a cross-family review before ready (agreed, round 2).** If the in-run reviewer fell back to the same model family, Verdict runs an extra OpenCodeReview pass on the PR from another family. If no other family is available, the PR stays draft and Verdict tells the operator.
8. **Trial story: #1214 L1g (agreed, round 2).** The first story through the pipeline is #1214: a pre-dispatch check for test runner, scope and owned files, the failure class behind real-story attempts 7–11.

9. **Post-merge: reinstall, check, draft the DoD file (agreed, round 3).** Verdict reinstalls installed main outside the :00/:20 runs, runs the story's acceptance check live, drafts the DoD evidence file from the raw output, and reports what passed. Confirmation by a non-author (DoD part 7) and committing the DoD file stay with the operator or another agent.
10. **Build delivery first (agreed, round 3).** Order: (1) `deliver` (push, draft PR, the ready gate with the extra cross-family review); (2) `build-issue` intake; (3) spec drafting; (4) the CI fix loop; (5) the trial on #1214.
11. **pr-watch moves to GitHub in the CI-loop story (agreed, round 3).** Status goes to the GitHub issue and PR instead of Linear.
12. **Verdict builds the pipeline itself (agreed, round 3).** Once a story's design is merged, Verdict builds it with `verdict orchestrate --openspec-change`. Until `deliver` exists, the controller pushes the branch and opens the PR by hand.

## Consequences

- Verdict takes work only when the operator names an issue. Merging stays with the operator. **Amended (proposed, Amendment 1):** merging stays with the operator except for a story the operator opted in with `merge:auto` that meets every condition of Amendment 1.
- Each story needs two operator touches: approving the design PR and merging the build PR. **Amended (proposed, Amendment 1):** for an opted-in story the two touches are approving the design PR, which also sets the risk tier, and applying the `merge:auto` label. All other stories keep the original two touches.
- Using the existing `gh` login means Verdict's GitHub actions run with the operator's full token scope, so they appear as the operator's own. The guardrails are vgate on every push, never approving or merging, and the bounded fix loop. **Amended (proposed, Amendment 1):** "never merging" becomes "never merging outside Amendment 1"; the one permitted merge uses its own identity.
- The first stories are built through `verdict orchestrate` while delivery is still manual, so gaps in Verdict's own build path show up early.

## Amendment 1: narrow automatic merge (Option B)

**Status:** Proposed — drafted 2026-12-12 for operator approval. The operator chose Option B on 2026-12-11 (comment on [#1436](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1436), epic [#1432](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432)). This wording is not agreed until the operator merges the pull request that carries it.
**Amends:** Decision 3 and Decision 6 above, and the first three Consequences.
**Does not change:** Decisions 1, 2, 4, 5 and 7–12. Verdict still never approves a pull request. The pull request that carries this amendment also edits AGENTS.md step 7, `docs/decisions/LOG.md` (D28, D37 and a new D40) and the ADR index row, as A4 lists. It does not edit ETHOS.md; the one line ETHOS.md would need is in A4.

### Context

Decisions 3 and 6 say Verdict never merges, so every story ends with one operator merge. The operator decided on 2026-12-11 to let Verdict squash-merge in one narrow case: a story the operator opted in, of low or medium risk, whose design the operator approved, reviewed by another model family and green on the exact head. Everything else stops at READY for the operator, as today.

### A1. When Verdict may merge

Verdict may squash-merge a story's build PR (`verdict/issue-N-<slug>`, Decision 3) only when all six conditions hold together, checked immediately before the merge, against the PR's current head SHA:

1. **Opt-in.** The story's GitHub issue carries the label `merge:auto`. **How it is applied, and by whom:** only the operator applies or removes it, by hand on the issue (GitHub UI, or `gh issue edit N --add-label merge:auto` under the operator's own login), after approving the design. The label does not exist in the repository today. The operator creates it when merge is enabled (A6); S04 does not create it. Verdict never applies `merge:auto`, and never creates, edits or removes any label definition or any label on any issue or PR. The only labels Verdict itself adds are the two fixed ones in A5 (`wip` on a design PR it opened, `acceptance-red` on an alert issue it opened); no worker, spec drafter or reviewer can apply `merge:auto`. **The opt-in must follow the approval.** The label counts only if its add event is later than the operator's approval of the merged design (condition 3) and later than the last time the effective tier changed (A2). A label that predates the approval, or that predates a tier change, counts as absent: the operator re-applies it by hand after re-approving. **Provenance:** Verdict reads the issue's label events from GitHub and accepts the label only if the most recent event for it is an add whose actor is the operator's login. A label added by any other actor, including the merge identity of A5, an app or a bot, or with no readable event, counts as absent. The label is per story, with no repository-wide or epic-wide default. Verdict re-reads it at merge time, so removing it stops a merge that has not started. **Until then:** the label has no effect. Before the amendment is approved and S04 (#1436) is built and enabled, a `merge:auto` label changes nothing and Verdict never merges.
2. **Risk tier low or medium.** The effective tier on that head, as A2 defines it. High never merges automatically. Any unresolved raise above the approved tier, including low to medium, disqualifies automatic merge even before first opt-in. Require a changed design approved at the new tier and a subsequent operator reapplication of `merge:auto`.
3. **Operator-approved design.** The operator approved the story's OpenSpec change or ADR under Decision 2, and that design is merged on `main` (it declares the story's risk tier, A2), and the build PR leaves that change's proposal, design and spec-delta files as approved (ticking `tasks.md` is allowed). A story with no approved design is not eligible.
4. **Cross-family review passed on the exact head.** The review records the head SHA it read, and that SHA equals the PR head. Its verdict is a pass: a skipped, empty or errored review is an error, not a pass. Its model family differs from the family of every model that authored a commit on the branch, including CI-repair runs (Decision 4). Any push invalidates the review; a new head needs a new review. **CI repair is recorded before it is pushed.** Verdict records its repair intent (run, story, base head, target head) in the run's event log before it pushes a repair commit. Only a verified recorded chain counts: every commit on the branch since the approved design is either the worker's recorded commit or a repair whose intent was recorded first and whose pushed head matches it. A commit that is not on a recorded chain, a gap, or a mismatch makes the story ineligible for automatic merge and stops it at READY for the operator.
5. **Required checks green on the exact head.** Every check GitHub lists as required for `main` at merge time has succeeded on that SHA. The list is read from branch protection then, not hardcoded (today `ci-ok` and `osv-security / osv-scan`). vgate passed for that push. A check that is pending, missing, skipped or cancelled is not green. If `main` moved after the checks ran, Verdict does not merge on the old result: the checks must have run on a head that includes the current tip of `main`.
6. **Pinned merge.** `gh pr merge <n> --squash --match-head-commit <sha>`, with the SHA that conditions 4 and 5 verified. No `--admin`, no GitHub auto-merge flag, no branch-protection bypass. If GitHub rejects the pin because the head moved, Verdict does not retry with the new SHA in the same pass; it starts again from condition 1.

Anything unknown, unreadable or ambiguous counts as not met. Unknown is never healthy.

After a merge Verdict records the reviewed head SHA and the landed commit SHA separately and then runs the post-merge work of Decision 9. If the merge call times out or reports a duplicate, Verdict reads the PR state from GitHub and reconciles. It never merges the same PR a second time on a guess.

### A2. Risk tiers

**Who sets the tier.** Three parties can set it, and none of them can lower it afterwards:

- The **merged design** declares it (`Risk tier: low | medium | high` in the story's OpenSpec proposal or ADR). The operator approves the tier by merging the design PR (Decision 2). Verdict's spec drafter may propose a tier in the draft, but a proposal has no effect until the design is merged. A design with no tier, or whose tier cannot be parsed, counts as high.
- A **deterministic classifier** in Verdict's trusted runtime computes a floor from the PR's actual diff on the exact head, using the rules below. It is code reading a policy file that lives outside the candidate checkout. It is not a model.
- The **cross-family reviewer** may raise the tier: a review finding that the change is riskier than declared makes the effective tier high.

The effective tier is the highest of the declared tier, the classifier floor and any reviewer raise. No model, worker or Verdict run can lower it. Only the operator can lower it, by approving a changed design. If the effective tier is above the declared one, or is high, **automation stops**: Verdict does not merge, stops the story at READY, and names the rule that raised it. A raise at any time, including after the label was applied, stops automatic merge for that story. It resumes only after the operator approves a changed design and applies the label again (A1, condition 1: the opt-in must follow the approval). The operator can always merge by hand.

**What makes a story high risk.** Any one of the following does, and so does anything the classifier cannot place:

- **H1, slow-lane subject.** It changes eligibility, spend or cost accounting, account risk, credentials, or any invariant in the AGENTS.md table or ADR 0001, or a test that enforces one. These are the slow-lane subjects of the [way-of-working guide](../guides/way-of-working.md) and AGENTS.md step 1. Examples in the tree: `verdict/eligibility.py`, `verdict/cost_ledger.py`, `verdict/expected_cost.py`, `verdict/credentials_registry.py`, `verdict/credentials_store.py`.
- **H2, the merge path and its guards.** It changes anything that decides whether a PR may merge or be marked ready: vgate and `verdict/gate.py`, `proof/`, `.github/` (workflows, CODEOWNERS), the delivery, ready-gate, review and PR-watch modules (`verdict/orchestration/deliver*.py`, `verdict/orchestration/ready_gate.py`, `verdict/orchestration/repo_gates.py`, `verdict/orchestration/review.py`, `verdict/pr_watcher*.py`), review admission (`verdict/admission.py`), the tier policy file and classifier, or the merge identity and its configuration.
- **H3, release and supply chain.** It changes release, publish or container workflows, `pyproject.toml` dependencies or `uv.lock`.
- **H4, governance text.** It changes an ADR, `AGENTS.md`, `ETHOS.md`, `CLAUDE.md` or `docs/decisions/LOG.md`.
- **H5, over a slice.** It is larger than one story slice: more than 400 changed lines or more than 5 files (way-of-working, section 3).
- **H6, weakened proof.** It deletes or skips a test, adds an `xfail`, loosens an assertion, or touches `docs/proof/` bundles.
- **H7, a train.** It is an `integration/<epic>` PR (AGENTS.md step 5).
- **H8, not placeable.** The issue is `operator-only`, the tier is missing or unparseable, or the classifier fails or cannot read its policy.

**Medium** means all of these hold and no H-rule fires: the diff changes runtime behaviour under `verdict/` (outside the H1 and H2 files) with tests under `tests/`; the change carries its OpenSpec delta in the same PR (AGENTS.md step 1); it is at most 400 changed lines and 5 files; and a revert of the one squash commit undoes it (way-of-working, section 2, fast lane). **Low** means no H-rule fires and every changed file is documentation outside H4, an added or extended test, or a comment, with no change to any non-test Python, TypeScript, workflow or configuration file. Anything that is neither low nor high by these tests is medium only if it meets the medium tests; if it meets neither, it is high. At launch low and medium are treated the same; the distinction is recorded so the operator can later narrow the opt-in to low only without a new amendment.

The H-rules above are the categories the operator approves. The exact path globs live in the trusted policy file S04 builds, and they are reviewed in S04's OpenSpec change. Changing that file is itself H2.

### A3. Who merges


**READY has its own bar.** A story reaches READY, for the operator or for Verdict, only with every required check green on the exact head and an independent (cross-family) review of that head that passed (A1, conditions 4 and 5). Without both it is not READY, whatever the label or tier says.
| Case | Merging actor |
|---|---|
| Build PR meets all six conditions of A1 | **Verdict**, through the separate least-privilege merge identity |
| Head or base moved, independent review missing or not passed, or required checks missing or not green | **Neither.** Not READY. Revalidate the current head and base; wait, repair or block until both gates pass |
| READY build PR fails a merge-only condition, including high risk, an unresolved tier raise, missing opt-in or missing approved design | **Operator.** Verdict does not merge and names the failed condition |
| Design PR, ADR, OpenSpec change, or any PR touching governance text (H4) | **Operator**, always. These are approvals, not story builds |
| `integration/<epic>` train PR (H7) | **Operator**, after the D28 checks below |
| Urgent single fix straight to `main` (D28) | **Operator** |
| Amendment not yet approved, S04 guards not built, or the enable switch off | **Operator.** Verdict never merges |

### A4. Reconciliation with D28 and AGENTS.md step 7

**AGENTS.md step 7** gave the mechanics (squash-merge pinned to the checked SHA with `gh pr merge <n> --squash --match-head-commit <sha>`) and did not say who runs them. Steps 3 and 6 are conditions 4 and 5 here, and step 7 is condition 6. This pull request edits step 7 to say who: the operator, except in the one case A1 defines, where Verdict does, and that exception is off until S04 is built and enabled (A5, A6). The mechanics are unchanged. Because the exception is disabled, the edit does not contradict the code on `main`: AGENTS.md says the code wins when they disagree, and until S04 ships no code lets Verdict merge. The step 7 text says so.

**D28 (merge flow)** governs trains: when two or more reviewed stories are ready, they merge into `integration/train-<n>`, CI runs once, and one PR goes to `main` pinned with `--match-head-commit`. Its amendment adds, before that merge, a live `verdict autodev --allow-live` from the train head, `verdict doctor` from the train head, and a whole-repo review by a family different from every story author. Automatic merge does not touch D28:

- A train PR is high risk (H7), so it is always an operator merge, and the three D28 checks remain required before it.
- The whole-repo behaviour review exists because per-diff review misses what only the integrated head shows. A story that merges alone has no integrated head, so condition 4 (a cross-family review of the exact diff) is the review D28 asks for per story ("each story keeps its own branch and its own cross-family review").
- D28's allowance for a single urgent fix straight to `main` stays an operator action.

Where D28 says "the controller merges", it means the operator's controller acting on the operator's instruction, as it did when D28 was written. That does not become Verdict's own authority. D28 itself is not rewritten. This pull request records the decision in `docs/decisions/LOG.md` as D40 and adds a short dated note under D28 (and one under D37, which says "The operator merges") that point here and state the narrow exception.

**ETHOS.md** (the operator edits it; this pull request does not). Its Focus line says a story ends as "a PR ready for the operator's merge". That stays true for every case except A1. If the operator wants the line to match, the proposed wording is: "... a GitHub issue through to a PR ready for the operator's merge (or, for a story the operator labelled `merge:auto` that meets ADR-052 Amendment 1, merged by Verdict; off until #1436 S04 is built) ...". Until the operator changes it, the unchanged line is accurate, because merge authority is off.

### A5. What must exist before merge is enabled

Authorization and implementation are separate pull requests (S04). Before Verdict can merge anything:

- The merge runs in a trusted runtime outside the candidate checkout. Workers cannot modify the active policy, credentials, gates, the tier classifier or the merge authority.
- The delivery GitHub client keeps its no-merge, no-approve and no-close surface, and the test that enforces it stays (`tests/test_deliver_github_surface.py`). Its label surface is an allow-list of exactly two additions: `wip` on a design PR Verdict opened itself, and `acceptance-red` on an alert issue Verdict opened itself, each only in the call that opens that PR or issue. It never creates or edits a label definition, never removes a label, never labels anything it did not just open, and never adds `merge:auto` or any other label. The implementing story changes that test to pin this allow-list; until it does, the current no-label test stands. The merge is a separate component in the trusted runtime, not a new method on that client.
- #1434 owns the durable binding from (repository, issue, content digest) to a run, the run's stages, reconciliation and closeout. The merge component reads that binding; it does not keep its own, and closeout after a merge belongs to #1434, not to this amendment.
- The Verdict home is per repository and is never taken from the current working directory. The repository's origin is resolved by the one shared origin resolver, which the delivery component owns; the merge component calls it and does not parse remotes itself. If the origin cannot be resolved or does not match the bound repository, merge stays off for that run.
- The merge identity is least-privilege and separate from the operator's login, so that GitHub's record can tell an operator `merge:auto` label from a Verdict action. If Verdict cannot show it is using that separate identity, merge stays off.
- Tests cover: an unauthorized merge, a changed head, a changed base, a missing required check, a same-family reviewer, a tampered policy file, a duplicate or ambiguous merge, and an interrupted CI repair.
- The live authorized-merge proof runs only after this amendment is approved, in the order the operator set on #1432.

### A6. Enablement, measure, reversal

Merge authority is off by default. Turning it on is a separate operator act in the trusted policy, taken after A5 is met. The amendment alone does not turn it on.

Measure: operator interventions per merged story; READY stops by failed condition; auto-merged stories later reverted or followed by a fix. Reversible: remove `merge:auto` from a story, switch merge authority off, or revert this amendment. Any of the three returns Verdict to Decision 3 as originally written.
