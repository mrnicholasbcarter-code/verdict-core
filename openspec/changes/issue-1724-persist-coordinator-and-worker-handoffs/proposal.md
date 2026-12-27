## Why

Coordinator and worker restarts can interrupt work after an action has been dispatched but before its outcome has been recorded. A replacement session needs durable, trustworthy context to determine what to do next without relying on a previous model session or repeating an effect.

Risk tier: medium

## What Changes

- Persist versioned coordinator checkpoints and worker handoffs containing the objective, rationale, execution context, scope, dependencies, ownership, evidence and next safe action.
- Validate current HEAD, scope, evidence, dependency resolution and exclusive ownership before associating work with a worker or authorizing dispatch.
- Fence superseded workers and reconcile interrupted actions using durable operation identities before retrying.
- Require independent review of results and propagate verified proof references and blockers to the parent checkpoint.

## Capabilities

### New Capabilities

- `durable-work-handoffs`: Persist and recover coordinator and worker state, enforce safe dispatch and reconcile independently reviewed results with the parent checkpoint.

## Impact

KNOWN: The affected workflow is Verdict building Verdict. Coordinator recovery, worker replacement, dispatch validation and parent checkpoint updates are in scope.

INFERRED: The implementation needs durable storage with atomic conditional updates, authoritative execution-context checks and an effect reconciliation mechanism. Existing orchestration and review interfaces may require integration changes.

NOT AVAILABLE: The current persistence implementation, transaction boundaries, supported effect adapters, review identity mechanism and deployment topology are not specified in the story.

## Acceptance Criteria

- [ ] Kill the coordinator and replace a worker; a fresh session reconstructs the next safe action without duplicate effects.
- [ ] Reject stale HEAD, changed scope, missing evidence and conflicting ownership before dispatch.
- [ ] Verify independently reviewed results and update the parent checkpoint with proof links and blockers.