# Design: a recoverable self-build queue

## Context

Baseline `c76ca82da6b1ebdc1d77f42b379e4b8e217d8ca9`. Start at [#1432](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1432) and [the queue](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20label%3Aself-build). Read [AGENTS](../../../AGENTS.md), [ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md), the [earlier matrix](../../../docs/plan/epic-1432-preparation/production-matrix.md) and only the selected stage's spec and latest issue checkpoint. The matrix is historical, not live status.

Intake #1625, controller #1628, run-start effect #1630, detached publication #1631 and budget/checkpoint #1632 landed. #1623 is a refusing guard skeleton, not automatic merge. Installed non-editable Python 3.13 diagnostic with synthetic intake: intake exit 0, two starts exit 2, one story, one reserved unpopulated run and `RESEARCH → SPECIFY → BLOCKED` with `stage_not_installed`. A scoped installed orchestration attempt `20261224T131054Z` exited 1 before planning. `claimed_reason` identifies placeholder-only Decisions in drafting; final reason reports missing conformance. Preserve both. Neither run proves autonomous delivery.

## Goals / Non-Goals

The installed runtime must progress a real authorized story, wait where consent is required, resume after interruption and establish verified Done. No new framework, direct model routing around Verdict, synthetic proof substituted for live evidence, automatic approval, or manual implementation counted as autonomous.

## Decisions

Use the existing stage specs as contracts and this delta as their integration test. GitHub tracks ownership and evidence; the durable lifecycle ledger, not issue comments or memory, controls execution. A GitHub-only checklist would lose versioned acceptance; a second full copy of each spec would drift. The queue links the originals instead.

### Resume in a fresh session

1. Run `gh issue view 1432 --comments`, `gh issue list --label self-build --state open --limit 100`, `gh pr list --state open`, `git fetch origin main` and `git worktree list`. Check both open and recently merged PRs for the selected issue. If the label is absent, use the issue numbers in [tasks](tasks.md). Never use timestamps alone as proof.
2. Check the issue's latest checkpoint, read the selected OpenSpec proposal, design, specs and tasks. Check `git status -sb`, `git rev-parse --show-toplevel HEAD`, `git log origin/main -- <owned paths>` and any remote branch diff. Reuse work, never reset an operator checkout. If a claimed local SHA is missing, check the linked remote PR first. Do not infer a merge from a missing branch.
3. Claim one unblocked slice with owner, exact paths, base SHA and expected proof before taking intake. Each delegated task must include the absolute worktree and expected HEAD in the task itself. Verify both before editing; reject evidence from another checkout. One writer per path. Use at most eight concurrent, non-overlapping workers. A pending lease requires reconciliation, not takeover by assumption.
4. Work in a clean isolated branch. Prefer admitted capable free routes. For assisted implementation the operator prefers GPT-6-Luna or capable free alternatives, not cheap OpenCode Go routes. Never infer cost from a name. Stop on exhausted attempts. No new paid authority. A controller fix or route override is assisted work; never claim that as an S06 run.
5. Before quota exhaustion, on a blocker and at every PR state change, update the issue and epic with `owner | stage | base/head | remote branch/PR | files | commands + exits | installed SHA/run/receipt | failed hypothesis | next exact action | permission needed | assisted/autonomous`. Include a sanitized patch or permitted remote branch reference for unfinished work; never depend on a temporary path. Verify links from GitHub. Never edit receipts. On resumption validate artifacts again; historic checkboxes are not execution state.

### Order, concurrency and scope

#1633 → #1271 → #1434 design and build ports is the immediate path. In parallel finish #1383 retry safety, #1435 context evidence, #1272 read-only classification and #1437 closeout rehearsal. Serialize shared controller/delivery edits. #1436 consumes binding, exact review and green CI, not an author's summary. #1437 observes the actual merge. #1438 runs only once its live prerequisites hold. #1433 and #1270 are reconciliation, not rebuilds. No general executor migration (#1421) or model research promotion (#1246) is required for the first proof. Reconcile #1354, #1372, #1552 before retrying their known failure modes.

### Authority and recovery

Conditional implementation approval for #1271 and #1272 does not enable separate write surfaces. Before drafting publication, require the fixed wip-at-creation authorization and tests; the operator readies and merges the design. For repair, start read-only; policy rule, registry, comment destinations/migration and compare-and-set push conditions must be resolved before writes. A lease must never allow a non-child update or recreate a deleted branch. No ordinary push fallback. Require durable intent, fresh binding and reconciliation for every effect. A moved head invalidates prior evidence. No automatic adoption of an unproven workflow output. Submission stays disabled without the separate operator trust, policy and activation steps of #1436. A tracking label grants nothing.

## Risks / Trade-offs

Issue updates can invalidate intake. Publish checkpoints outside protected action windows and recheck eligibility; do not silently reuse old input. Worktree drift can make tests pass on the wrong code; check absolute paths and commit identity. Hardening checks can reveal missing evidence; classify that as blocked, not a reason to fabricate it. A freshness interval and independent confirmation cannot be accelerated by changing the clock.

## Migration Plan

Additive planning and proof requirements only. Start with the first unblocked task. Roll out each production adapter separately behind its existing refusal. On regression, stop at the previous safe port, preserve ledger and external effect IDs, and reconcile before retry. Do not erase an intent or reopen a closed issue automatically.

## Open Questions

Operator-controlled publication, repair and merge permissions remain separate gates with the owners above. No unresolved choice blocks local validation, drafting state, read-only classification or offline crash tests.

## Security / trust implications

A queue entry, label or model response is not a credential or approval. Validate live origin, actor, repository binding, head and policy at each protected boundary. Redact output and retain trusted evidence separately. No policy files, secrets or permission changes belong in this planning delta.

## Routing / context / memory implications

Verdict alone admits routes; preserve free-first eligibility, spend bounds and independent review exclusions. Context receipts carry source provenance; advisory history cannot override current source, GitHub or policy. Record failed attempts rather than repeating a known preflight failure.

## ADR impact

This composes ADR-036 and ADR-052 including Amendment 1 without superseding either. Any new authority or change to the human approval boundary requires its own reviewed decision before activation.
