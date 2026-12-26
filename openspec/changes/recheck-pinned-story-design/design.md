# Design: Recheck a pinned story

## Context

A pinned execution base is durable evidence that planning was reached, not current approval. Recovery must not recreate an existing design.

## Goals / Non-Goals

Recover the original story without rewriting history. Do not change the draft collision check, operator identity checks or plan generator.

## Decisions

1. Route a pinned story from SPECIFY to WAIT_APPROVAL before any draft dispatch. The installed approval port must still verify the operator merge. A missing response keeps the story waiting.
2. Use the recorded execution base at PLAN. The existing late first-pin refusal remains intact. PLAN and EXECUTE still recheck the design.

### Security / trust implications

Neither a local directory nor the base grants approval. Intake verification remains mandatory.

### Routing / context / memory implications

No extra draft is sent. Existing stage limits and deadlines remain in force.

### Migration / rollback

No migration. Revert the dispatch change to restore the prior blocking behavior.

### ADR impact

ADR-052 operator approval and merge requirements are unchanged.

## Risks / Trade-offs

A revoked or unverifiable approval can keep a story waiting. That is safer than redrafting or assuming authorization.
