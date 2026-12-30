# Design — global pack and per-node slicing

## Context

`hydrate_with_research_pack` builds or reuses a per-node `ResearchPack`. PK1 adds
a run-scoped pack stored at `run_dir/context_artifacts/global-pack.json`.

## Goals / Non-Goals

**Goals:** one cited pack per run; deterministic slicing; staleness; withdrawal;
miss attribution; ContextPlan budget.

**Non-Goals:** raising the fixed 4096 cap; adopting RS1 research as the pack
source; a live same-budget bench (fixture control only in this change).

## Decisions

1. Build the pack from today's retrieval until RS1 shows a lift.
2. Scope match uses owned files, required context, symbols, ADR ids and decision ids.
3. Shared core is never dropped by scope mismatch.
4. Stale file sources are re-read; unreadable sources are dropped.
5. Withdrawal is recorded on the pack and omitted from later slices.
6. Miss attribution runs after a failed verification and is projected from `pack_miss` events.

## Security / trust implications

Pack content is quoted evidence, never route authority. Secrets are redacted
before an item is stored. A tampered pack digest fails closed.

## Routing / context / memory implications

No admission or ranking change. ContextPlan still bounds the slice. No memory writes.

## Migration / rollback

Revert the branch. Delete `context_artifacts/global-pack.json` from a run dir.
Legacy receipts without `pack_miss` events keep their field set.

## ADR impact

No new ADR. ADR-036 receipts gain optional miss counts. ADR-0001 invariants hold.

## Risks / Trade-offs

Retrieval for every node at first hydrate costs more once, then slices are cheap.
A dirty or non-git worktree falls back to the existing per-node pack path.
