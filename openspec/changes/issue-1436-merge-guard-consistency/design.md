## Context

`evaluate()` runs eight guards over one flat set of evidence. `ready_gate.py` calls it without a policy and records the refusal.

## Goals / Non-Goals

Goals: guards that match ADR-052 A1 and A5 as amended.

Non-goals: collecting evidence, submitting a merge, turning the switch on.

## Decisions

- **Known fields come from the guards.** Each guard's list of fields is a constant, and the accepted set is their union, so the two cannot drift apart.
- **Compare after the guards pass.** The signed repository, pull request, run, revision, head and base must equal the fields the other guards used. The signed policy must be the policy in force, and the target must be `main`.
- **Same-repository heads only.** The signed head repository must be the target repository, because Verdict delivers from its own branch.

- **Not covered yet.** The review, scope and isolation evidence names no pull request, and the signature does not cover the label event, the approved design or the risk tier (A1.1). Whatever collects the evidence must bind them before the switch may be used.

## Risks / Trade-offs

- A required check that GitHub reports as skipped blocks an automatic merge. The operator can still merge.

## Security / trust implications

Stricter in every case except the removed run count, which the operator approved in Amendment 2.

## Routing / context / memory implications

None.

## Migration / rollback

No stored state. Revert the pull request.

## ADR impact

Implements Amendment 2 and marks its follow-up as done. No decision changes.
