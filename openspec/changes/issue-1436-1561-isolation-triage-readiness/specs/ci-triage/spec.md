# Spec Delta

## ADDED Requirements

### Requirement: Red CI is classed as infra, flake, code or stop
The system SHALL classify failing jobs on one head. Infra conclusions and known
flakes rerun. Attributable lint, type or test failures are code. Missing fields stop.

#### Scenario: Timeout versus touched lint
- **WHEN** a job timed out
- **THEN** the category is infra
- **WHEN** lint fails in a touched file
- **THEN** the category is code
