# Spec Delta

## ADDED Requirements

### Requirement: Bounded repair of a rejected integration

With review repair enabled, the story lifecycle SHALL repair a rejected integration only after
a complete independent FAIL whose blocking findings are recorded and inside the approved
scope, and SHALL charge each attempt to the shared `repair_attempts` allowance before any
worker starts.

#### Scenario: A repaired result passes a fresh review

- **WHEN** the review fails, a fixer changes the rejected commit and verification passes
- **THEN** a model family that wrote and fixed nothing reviews the new commit
- **AND** only its PASS lets the story continue to verification

#### Scenario: The rejection cannot be trusted

- **WHEN** the review is ERROR, lost findings, or names a file outside the approved scope
- **THEN** the story blocks and no fixer is dispatched

#### Scenario: The allowance is used up

- **WHEN** a review fails and no repair attempt is left
- **THEN** the story blocks with `repair_exhausted` and its receipts are kept

#### Scenario: A restart during an attempt

- **WHEN** the process stops after an attempt is charged
- **THEN** the attempt stays charged and at most one new fixer starts under a new lease fence

#### Scenario: Repair is off

- **WHEN** review repair is not enabled
- **THEN** a failed review blocks the story as before and no new ledger entry is written
