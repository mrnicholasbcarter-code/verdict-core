# Zero-dispatch replan

## Context

[Approved design B](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1744#issuecomment-8127817338) addresses replacing an unsuitable plan once after a proven pre-worker block without deleting the old graph or starting a second run. #1745 fixed new planner inputs, but ordinary `clear-block` recovery reuses the existing graph.

## Goals / Non-Goals

Let an operator explicitly authorize a single pre-worker replacement under the existing run, binding, execution base, approval, controls, deadlines and cumulative spend. Preserve ordinary `clear-block` and graph reuse when `--replan` is absent. Do not add pilot edits, live replay, hand-authored DAGs, fresh stories, debt forgiveness, deadline extensions, approval bypasses or new merge authority.

## Decisions

Extend the existing fenced clearance (`clear_block(..., replan=True)` / `story clear-block --replan --reason`) and PLAN paths rather than changing state-machine authority. Require a nonblank reason, exclusive `StoryLease`, matching binding and affirmative terminal preflight-only evidence with a verified blocked receipt and pristine checkpoint before recording one bound `CLEAR_BLOCK` transition to `INTAKE`.

During PLAN, recheck pinned approval against the original execution base without redrafting or repinning, preserve the prior graph, blocked receipt, checkpoint reference and exact event prefix in `prior-plan/`, record a fenced `replan_started` marker before invoking the planner, stage a validated replacement with old and new digests, and publish `graph.json` and `plan_replaced` atomically. Recover only a matching durable result; never retry an uncertain planner invocation.

Bind the event boundary to the recorded `plan_replaced` and `plan_created` transitions via `current_generation(...)`. Project node receipt state and restore node checkpoints only from the current verified generation while keeping the full event stream digest-bound, retaining legacy receipt behavior without a replacement, restoring global state from the full verified ledger, and refusing ambiguous or corrupt generations.

## Risks / Trade-offs

A preflight failure row in a receipt can resemble a worker attempt, and a mutable archive marker alone cannot establish provenance. The implementation verifies positive preflight-only evidence, full ledger fencing, archived proof, event prefix bytes, planner suffix events and active graph digests on every read that relies on the replacement generation, failing closed on mismatch.

## Security / trust implications

No approval, lease, binding, budget, deadline or exclusive-writer gate is relaxed. Tampering with archived evidence, the prior event prefix, planner suffix, replacement link, transitions, identity or execution base blocks execution, checkpoint restoration and verified completion.

## Routing / context / memory implications

The planner uses the verified design and normal PLAN debit with existing routing rules. Prior node failures and exclusions do not leak into new or reused node IDs; global controls, supervisor restarts, deadlines, counters and spent budgets carry forward.

## Migration / rollback

No migration is required for legacy runs; receipts without a replacement omit `plan_replacement_digest` and retain existing verification behavior. Rolling back prevents new `--replan` clearances and replacement recovery while leaving existing run artifacts intact.

## ADR impact

No new authority or architectural boundary is introduced. Existing story lifecycle transitions, approval verification, fencing and receipt verification rules remain in force.
