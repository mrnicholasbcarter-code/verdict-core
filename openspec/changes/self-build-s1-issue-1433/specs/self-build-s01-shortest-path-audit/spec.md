# Spec Delta: Self-build S01 shortest-path audit

## Purpose

Define what reviewers need to evaluate the #1433 preparation package without changing runtime behavior or duplicating lifecycle authority.

## ADDED Requirements

### Requirement: Distinguish production wiring from proposed behavior

The audit SHALL pin the source revision and map intake, session, memory, DAG, supervision, context, delivery, review, GitHub observation and closeout to callers, tests, gaps and owners. It SHALL distinguish inspections, prior results, installed evidence and proposed contracts and preserve existing interfaces.

#### Scenario: A component exists without end-to-end proof
- **WHEN** a reviewer follows the resolver or ready-gate references
- **THEN** the package identifies what calls the component and which binding or live acceptance evidence is still missing
- **AND** neither a design merge nor a passing isolated test is counted as production acceptance

### Requirement: Make research and reuse decisions auditable

The package SHALL identify the ten issue-named leads, source and test mechanisms, revision, license and reuse or deferral decision, marking unresolved identities or missing evidence explicitly. It SHALL report actual discovery tools, substitutions and remaining gaps separately from the target provider contract.

#### Scenario: A research lead is ambiguous
- **WHEN** a candidate's identity, test or license cannot be verified
- **THEN** the audit records the uncertainty and prevents the candidate from becoming an assumed dependency

#### Scenario: A provider is installed but not evidenced
- **WHEN** a tool has no scoped invocation and result record
- **THEN** the package leaves that tool check outstanding and describes how freshness, provenance, budgets, invalidation and downstream consumption will be verified

### Requirement: Explain the critical path without creating a second controller

The audit SHALL reference the existing lifecycle owner and map guarded transitions, recovery, threats and approval boundaries to the responsible slices. It SHALL identify a conditional real-story candidate, admission blockers and three worked examples, separating hypothetical outcomes from observed results.

#### Scenario: Review of the shortest viable route
- **WHEN** the reviewer inspects the normal, interrupted and changed-head examples
- **THEN** each example identifies the evidence for advancing or stopping, including how duplicates and stale authority are rejected
- **AND** the dependency map separates shipped prerequisites, unverified design approvals, independent work and later installed-main checks

### Requirement: Separate preparation review from authorization

The handoff SHALL enumerate issue acceptance checks, validation evidence, unresolved checks, independent review and operator decisions. It SHALL preserve the current ADR-052 authority boundary and assign live acceptance to downstream owners.

#### Scenario: Local validation succeeds before approval
- **WHEN** strict validation and document checks pass but independent review or operator approval is missing
- **THEN** the handoff leaves the relevant gates open and grants no dispatch, merge, closure or archive authority
