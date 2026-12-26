# Design: Post-merge task placement

## Context

The draft gate checks for a marker, the task gate checks its position, and approval reads numbered tasks.

## Goals / Non-Goals

Agree on new task syntax without changing historical numbered task identities. Do not alter CI or prior approvals.

## Decisions

Require `- [ ] (post-merge) 4.6 Verify rollout` ordering for new live tasks. Recognize the prefix before a number during approval while retaining the legacy reader behavior for number-first lines.

### Security / trust implications

A post-merge check stays an independent task. Marker position does not prove completion or authorize execution.

### Routing / context / memory implications

Only draft instructions and task feedback change. No routing or budget change.

### Migration / rollback

No storage migration. Reverting would reintroduce missed tasks; recheck fingerprints before any rollback.

### ADR impact

ADR-052 operator merge and review requirements remain in force.

## Risks / Trade-offs

Previously generated noncanonical tasks remain readable. New malformed drafts consume the existing bounded revision allowance.
