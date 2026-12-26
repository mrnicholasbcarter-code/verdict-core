# Spec Delta: Pinned story recovery

## ADDED Requirements

### Requirement: Recheck previously planned stories

A story with an execution base SHALL return through live design verification after block clearance without dispatching a new draft or pinning a different base.

#### Scenario: Approval unavailable

- **WHEN** a previously planned story returns to specification and live approval cannot be verified
- **THEN** it waits for approval without spending a draft attempt

#### Scenario: Approval confirmed

- **WHEN** live approval is confirmed again after an execution block
- **THEN** planning uses the original execution base and the normal plan validation path
