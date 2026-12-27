# Tasks

## 1. Durable handoff model

- [ ] 1.1 Identify the authoritative checkpoint, execution context, dependency, ownership, evidence and review sources for the workflow.
- [ ] 1.2 Define versioned coordinator and worker records with complete recovery context, stable identities, revisions and explicit blockers.
- [ ] 1.3 Implement durable conditional writes and compatible record loading with fail-closed handling for incomplete or unsupported records.
- [ ] 1.4 Test record round trips, revision conflicts, missing fields and unsupported versions using a fresh session without conversation history.

- [ ] 1.5 Test the repository/story-digest/run/node key, complete worker context, missing fields, stale budgets, expiry and absence of secrets or private reasoning after restart.

## 2. Assignment and dispatch protection

- [ ] 2.1 Implement authoritative HEAD, approved scope, evidence and dependency validation before worker association and again before dispatch authorization.
- [ ] 2.2 Implement atomic ownership acquisition, replacement and revocation with non-reusable integer generations and conditional revision updates.
- [ ] 2.3 Bind assignment and dispatch authorization to validated context and dependency versions within an atomic consistency boundary.
- [ ] 2.4 Enforce current ownership and generation at worker mutation and effect execution boundaries.
- [ ] 2.5 Test stale HEAD, changed scope, missing evidence and missing, unresolved, failed, superseded or unverifiable dependencies at both assignment and dispatch.
- [ ] 2.6 Test concurrent claims, replacement races, generation exhaustion and stale-worker attempts to mutate state or perform effects.

- [ ] 2.7 Test that a new coordinator fences its predecessor across different children for acceptance, dependency decisions and integration.

## 3. Restart recovery and effect safety

- [ ] 3.1 Persist logical operation identities and execution intents before effects and record outcomes with proof references.
- [ ] 3.2 Implement deduplication and authoritative outcome reconciliation while blocking automatic retries for ambiguous effects.
- [ ] 3.3 Implement fresh-session recovery that reconstructs the next safe action from durable state and reconciles outstanding ownership and operations.
- [ ] 3.4 Test coordinator termination and worker replacement before execution, after an effect but before acknowledgment, and after outcome persistence; verify one logical effect per operation.
- [ ] 3.5 Test concurrent recovery and unavailable reconciliation sources; verify unresolved work remains blocked without duplicate dispatch.

## 4. Independent review and parent reconciliation

- [ ] 4.1 Bind independent reviewer identity and verdict to the exact result, execution context and evidence.
- [ ] 4.2 Implement conditional, idempotent parent checkpoint updates carrying verified proof references and outstanding blockers.
- [ ] 4.3 Implement recovery of interrupted parent updates without losing concurrent changes or duplicating proof entries.
- [ ] 4.4 Test self-review rejection, changed results, invalid evidence, rejected reviews and successful independent approval.
- [ ] 4.5 Test interruption and replay of parent updates; verify completed work has valid review proof and unresolved blockers remain visible.

- [ ] 4.6 Test stable review IDs, lost acknowledgments, conflicting verdicts, and changed result, context or evidence between validation and conditional completion.

## 5. Rollout and operational verification

- [ ] 5.1 Document supported execution boundaries, blocked-work reconciliation, migration safeguards and rollback procedures.
- [ ] 5.2 Run an end-to-end restart exercise and verify recovery, dispatch rejection, independent review and parent checkpoint evidence against the acceptance criteria.
- [ ] (post-merge) 5.3 Verify rollout with a controlled coordinator restart and worker replacement; confirm the recovered next action, operation count, proof references and blockers in the live workflow.