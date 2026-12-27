# Spec Delta: Durable Work Handoffs

## ADDED Requirements

### Requirement: Durable execution context
The system SHALL persist versioned coordinator checkpoints and worker handoffs containing stable parent and work identities, objective, rationale, execution location, instructions, completion criteria, approved scope, expected HEAD, dependencies and required outcomes, evidence references, ownership, operations, review state, blockers and next safe action. The system SHALL distinguish explicitly empty collections from missing required context.

#### Scenario: Fresh worker reconstructs its work
- **WHEN** a replacement worker starts without access to previous model sessions
- **THEN** it can determine what to do, where to operate, why the work exists, how to verify it and the next safe action from durable records and validated references.

#### Scenario: Required context is unavailable
- **WHEN** a required field is missing or the record schema is unsupported
- **THEN** the system blocks assignment and dispatch and records the reason for recovery.

### Requirement: Conditional durable updates
The system SHALL maintain monotonically increasing integer record revisions and atomically compare and increment the expected revision on successful mutation. A failed conditional update SHALL leave the record unchanged.

#### Scenario: Concurrent checkpoint updates
- **WHEN** two updates target the same checkpoint revision
- **THEN** at most one succeeds and the other must reload and revalidate before applying changes.

### Requirement: Execution context validation
The system SHALL verify authoritative HEAD, approved scope, required evidence and ownership before associating work with a worker and again before authorizing dispatch. Authorization SHALL be bound to the validated versions so a change before execution prevents use of stale authorization.

#### Scenario: Stale HEAD
- **WHEN** the current HEAD differs from the handoff's expected HEAD
- **THEN** the system rejects assignment or dispatch and records the mismatch.

#### Scenario: Changed scope
- **WHEN** the approved scope no longer matches the persisted scope fingerprint
- **THEN** the system rejects assignment or dispatch until the context is revalidated.

#### Scenario: Missing evidence
- **WHEN** required evidence is missing, inaccessible or invalid
- **THEN** the system rejects assignment or dispatch and identifies the evidence blocker.

#### Scenario: Context changes after authorization
- **WHEN** an authoritative context version changes after dispatch authorization but before execution
- **THEN** the system prevents execution under the stale authorization and requires revalidation.

### Requirement: Resolved dependencies before assignment and dispatch
The system SHALL require every declared dependency to have a verified successful outcome for its required version with valid supporting proof before worker association and again before dispatch authorization. Dependency validation SHALL be atomically bound to the assignment or authorization decision using authoritative versions or equivalent consistency guarantees.

#### Scenario: Dependency is not resolved
- **WHEN** a dependency is missing, pending, failed, superseded or unverifiable
- **THEN** the system neither associates the work with a worker nor authorizes dispatch and records the dependency blocker.

#### Scenario: Dependency changes after assignment
- **WHEN** a previously verified dependency is invalidated or superseded after worker association
- **THEN** the system rejects dispatch until the required dependency outcome and proof are verified again.

#### Scenario: Dependency changes during authorization
- **WHEN** a dependency version changes between validation and the attempted authorization commit
- **THEN** the stale authorization cannot commit and the system revalidates against current dependency state.

#### Scenario: All dependencies are satisfied
- **WHEN** every declared dependency has a verified successful outcome for the required version or the dependency collection is explicitly empty
- **THEN** the dependency check permits further assignment or dispatch checks.

### Requirement: Atomic exclusive ownership
The system SHALL maintain one current owner and a non-negative integer ownership generation per work item, initially unowned at generation zero. Each successful acquisition, replacement or revocation SHALL atomically update ownership, authorization state and record revision while incrementing the generation exactly once without reuse or wraparound.

#### Scenario: Concurrent ownership claims
- **WHEN** two workers attempt to acquire the same unowned work item against the same revision and generation
- **THEN** at most one claim succeeds and the other receives an ownership conflict without altering the committed state.

#### Scenario: Conflicting ownership
- **WHEN** a worker requests assignment or dispatch for work owned by another worker without an authorized replacement
- **THEN** the system rejects the request without changing the current owner or generation.

#### Scenario: Replacement invalidates prior authorization
- **WHEN** an authorized replacement commits
- **THEN** the new owner and incremented generation become effective together and all authorization tied to the previous generation becomes invalid.

#### Scenario: Generation cannot advance safely
- **WHEN** incrementing the ownership generation would cause overflow or reuse
- **THEN** the system blocks the ownership transition without issuing a new authorization.

### Requirement: Fenced worker execution
The system SHALL validate the work identity, current owner, ownership generation and applicable revision for protected worker mutations and dispatch. The actual effect boundary SHALL enforce current ownership fencing or refuse automatic execution.

#### Scenario: Superseded worker attempts an effect
- **WHEN** a replaced worker presents a previously valid dispatch authorization after ownership has changed
- **THEN** the execution boundary rejects the effect and the worker cannot mutate the current handoff.

#### Scenario: Execution boundary cannot enforce fencing
- **WHEN** an effect adapter cannot enforce current ownership or provide an equivalent serialized execution guarantee
- **THEN** the system blocks automatic execution and records the required intervention.

### Requirement: Durable operation identity and reconciliation
The system SHALL persist a stable logical operation identity and intent before performing an effect and preserve that identity across retries, restarts and worker replacement. The system SHALL use durable deduplication or authoritative reconciliation to prevent duplicate effects and SHALL block retries when the outcome cannot be established safely.

#### Scenario: Coordinator stops before execution
- **WHEN** the coordinator terminates after intent persistence and authoritative reconciliation establishes that the effect has not occurred and is safe to retry
- **THEN** recovery may execute the original operation identity once under valid ownership and dispatch authorization.

#### Scenario: Coordinator stops after an effect
- **WHEN** an effect occurs but the coordinator terminates before recording its acknowledgment
- **THEN** recovery reconciles the original operation identity and records the outcome without repeating the effect.

#### Scenario: Outcome is ambiguous
- **WHEN** the system cannot determine whether an interrupted operation produced an effect and cannot safely deduplicate it
- **THEN** it records an explicit reconciliation blocker and does not retry the operation automatically.

### Requirement: Deterministic restart recovery
The system SHALL reconstruct the next safe action from compatible durable records, current authoritative context, ownership and reconciled operation outcomes without requiring previous session history. Concurrent recovery attempts SHALL use conditional updates to prevent duplicate authorization.

#### Scenario: Coordinator termination and worker replacement
- **WHEN** the coordinator is killed and a fresh session replaces the previous worker
- **THEN** the fresh session identifies the next safe action, preserves completed effects and proceeds only after validating ownership, dependencies and execution context.

#### Scenario: Concurrent recovery attempts
- **WHEN** multiple fresh sessions attempt to resume the same interrupted action
- **THEN** at most one recovery decision authorizes execution and no duplicate logical effect occurs.

#### Scenario: Inconsistent recovery records
- **WHEN** the checkpoint and handoff cannot be reconciled with authoritative operation state
- **THEN** recovery identifies the inconsistency and records a blocked next action rather than dispatching work.

### Requirement: Independent result verification
The system SHALL require an authorized reviewer distinct from the result producer to approve the exact result and associated execution context before verified completion. The system SHALL validate the review verdict and supporting proof references and invalidate approval when the reviewed result or required evidence changes.

#### Scenario: Producer attempts self-review
- **WHEN** the reviewer identity matches the result producer
- **THEN** the system rejects the review as independent approval and keeps the result unverified.

#### Scenario: Reviewed result changes
- **WHEN** the submitted result differs from the reviewed result or its required proof is no longer valid
- **THEN** the system prevents verified completion until the current result and evidence receive valid independent review.

#### Scenario: Independent review succeeds
- **WHEN** an authorized independent reviewer approves the exact result and its supporting proof is verified
- **THEN** the system records the result identity, reviewer identity, verdict, context and proof references as verified.

### Requirement: Idempotent parent checkpoint reconciliation
The system SHALL propagate independently verified results, proof references and outstanding blockers to the parent checkpoint using stable child-result identities and conditional updates. The system SHALL recover interrupted updates without duplicating entries, losing unrelated changes or representing unreviewed work as verified.

#### Scenario: Verified result reaches the parent
- **WHEN** a child result has valid independent approval and supporting evidence
- **THEN** the parent checkpoint records the verified result and proof references while retaining outstanding blockers.

#### Scenario: Review rejects the result
- **WHEN** independent review rejects a result or identifies unresolved blockers
- **THEN** the parent checkpoint exposes the blockers without marking the child as verified complete.

#### Scenario: Parent update is interrupted
- **WHEN** a restart occurs after result verification but before parent reconciliation is acknowledged
- **THEN** recovery completes or confirms the parent update exactly once for that child-result identity and preserves unrelated concurrent checkpoint changes.