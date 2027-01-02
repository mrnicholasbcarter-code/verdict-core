## Context

Builds on the worker handoffs of #1724, which already keep finished nodes and refuse a result whose evidence changed.

## Goals / Non-Goals

Goals: move only upwards, stop clearly, forget nothing in a crash.

Non-goals: new tiers, new capacity classes, a different threshold, stopping `verdict orchestrate` early.

## Decisions

- **Stop instead of going back.** `RuntimePolicy.escalation_fallback` is false for stories. With an escalation level set, selection uses only routes at that level or stronger. A short cooldown is still waited for, as before. If nothing qualifies, the node stops with `escalation_exhausted`.
- **The strongest tier is the end.** When rejected work came from a tier-0 route, the node stops. Another tier-0 route is not stronger.
- **Stronger means stronger than anything rejected.** The level follows the strongest rejected work, so a later rejection on a weaker route does not lower it.
- **One spend limit on the top tier.** No escalation selects a pay-per-token or unknown-capacity tier-0 route, whichever tier the rejected work ran on. Before, only a move from tier 1 was limited. This and the rule above also apply to `verdict orchestrate`, and only narrow what it may select.
- **A provider failure is not lack of progress.** Rate limits and timeouts change the route but do not raise the level. Once the level is raised, it never drops.
- **Save progress with the attempt.** The handoff entry written before each send, and after each failure once its exclusions are decided, holds the same fields as a checkpoint. After a crash the newer of the two is restored. Only the latest copy is kept in the record.
- **Saved state is not policy.** A resume restores the level but takes the top-tier capacity limit from the current policy.
- **A stop for good is saved with the release.** The handoff record notes a non-retryable failure in the same write that frees the node, and holds until a later `clear_block`. An older Verdict refuses such a record. Clearing is story-wide, so a resume reports every stopped node first.
- **Never repeat an unconfirmed send.** A worker that was sent work before the crash and has no result still blocks the node, as #1724 requires. Restoring progress does not change that.
- **Remember who worked.** #1724 already keeps every earlier route out of the review, whichever run it worked in.
- **Findings stay.** A rejected review already stays in force until an operator clears it. A rejected attempt's finding stays in the record and reaches the next worker, cut to 600 characters.

## Risks / Trade-offs

- A story with few measured routes stops sooner and needs the operator. That is preferred to spending the remaining attempts on equally weak routes.

## Security / trust implications

Findings pass through the secret filter. A finding is shown to the next worker as earlier output and grants nothing.

## Routing / context / memory implications

Selection still uses the ordinary eligibility gate, so capacity, tool proof, health and spend rules apply to every escalation. No memory change.

## Migration / rollback

No migration. Attempts saved before this change have no progress, so such a story resumes from its last checkpoint alone, as it did before. Saved progress that cannot be read blocks the story with `incomplete_record`. An older Verdict ignores the saved progress, but refuses with `incomplete_record` a record of a node stopped for good (`terminal`), so after a rollback that story fails closed until it runs on the newer Verdict again.

## ADR impact

No ADR change.
