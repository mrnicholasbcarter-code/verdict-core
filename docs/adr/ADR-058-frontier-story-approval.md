# ADR-058: Autonomous story delivery with cross-family frontier approval

**Status:** Proposed (not in force)
**Date:** 2026-12-28
**Deciders:** Operator
**Proposed amendment to:** [ADR-052](ADR-052-github-issue-to-ready-pr.md), Decisions 2, 3, 6 and 12 and Amendment 1

## Context

Decision 2 says “approves or merges”; Decision 12 builds from a merged design.
Today [spec_draft.py](../../verdict/orchestration/spec_draft.py) requires a verified
operator merge into `main`, validation at that commit and a matching intake digest.
The [story lifecycle](../../openspec/changes/story-lifecycle/specs/story-lifecycle/spec.md)
denies merge authority. Even reversible stories wait for human action twice.

## Decision

After operator intake, automate design through merge with two independent
cross-family frontier approvals. Only ordinary, standalone [fast-lane](../guides/way-of-working.md#2-two-lanes)
stories explicitly allowed by trusted policy qualify. Exclude `operator-only` and
slow-lane work, high or uncertain risk, unresolved tier raises, ADRs (including
this one), governance changes and changes to approval rules or their enforcement.

- **Independence.** Require an admitted route with current proof for the task.
  The approver must not have drafted, revised or implemented the story and must
  be outside every contributing model family. Verify the actual serving model
  against the admitted route and [ADR-051](ADR-051-planner-frontier-from-ratings.md)
  frontier band: the top 20% of distinct rated inventory models by fresh, exactly matched
  `aa_intelligence` from the newest fetch (variants count once, cutoff ties included).
  No top-30% planner fallback. On transient call failure, Verdict may automatically
  reassign within existing budgets to another equally eligible, proven, independent
  frontier route, but must recheck actual identity and never downgrade or retry
  a substantive rejection as a route failure.
- **Design.** A verified frontier `APPROVE` with no unresolved findings replaces
  operator design approval. Build before design merge. Bind the receipt to the
  repository, issue, accepted intake revision and digest, change ID, design PR
  number, base and head SHAs, validated OpenSpec delta digest, scope and risk.
  Carry that exact delta unchanged in the implementation PR.
- **Merge.** Require a fresh, independent cross-family frontier `APPROVE` on the
  complete implementation diff, bound to the run, repository, PR, reviewed `main`
  base and exact head SHA. Design sign-off never counts. With zero unresolved
  blocking findings, vgate passed and every required CI check completed and
  passing on that head, the trusted merge component acts on Verdict’s verified
  structured approval receipt and automatically runs
  `gh pr merge <n> --squash --match-head-commit <sha>` under its separate
  least-privilege identity. No model submits a GitHub PR review (including
  `gh pr review --approve`) or merges. Automation never uses the operator’s
  shared `gh` login to approve or merge.

Both receipts record actual model, family, route, admission, proof, band,
independence evidence, findings and verdict. Recheck every applicable binding
before build, resume, READY and merge. Any drift, including intake revision or
digest, change ID, delta digest, base or head SHA, scope or risk, invalidates
the receipt and blocks build, READY and merge until fresh approval. On drift,
rejection, missing proof or exhausted routes or budgets, stop and report why.

## Consequences

This removes both human waits but risks rework and an erroneous merge.
For this path only, operator adoption would expressly supersede these
[Amendment 1](ADR-052-github-issue-to-ready-pr.md#amendment-1-narrow-automatic-merge-option-b)
requirements: a separately operator-approved merged design, the per-story
`merge:auto` label and the signed grant. The two receipts would replace them.
Only the pinned story delta is excepted from H4. Trusted
policy must verify reversibility instead of relying on operator attestation.
Retain independent risk checks, single-use authorization and server enforcement of
all gates through merge. A head pin alone is insufficient.

This ADR cannot adopt itself. Separate operator adoption, implementation,
proof and enablement are required before anything changes.
[Story drafting](../../openspec/changes/story-spec-drafting/specs/story-spec-drafting/spec.md),
[pinned rechecks](../../openspec/changes/recheck-pinned-story-design/specs/story-lifecycle/spec.md),
[self-build launch](../../openspec/changes/self-build-completion/specs/self-build-completion/spec.md)
and lifecycle `WAIT_APPROVAL` must recognize the receipt. The deny-only merge
port needs separate authorization; [delivery](../../openspec/changes/verdict-deliver/specs/story-delivery/spec.md) itself never merges.
