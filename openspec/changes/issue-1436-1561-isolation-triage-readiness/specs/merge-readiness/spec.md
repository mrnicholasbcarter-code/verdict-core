# Spec Delta

## ADDED Requirements

### Requirement: Merge readiness is exact-head and never merges
The system SHALL treat a pull request as merge-ready only when the live head,
evidenced head, review and every check share one 40-hex SHA, the review passed
and every check is green. The check SHALL NOT submit a merge.

#### Scenario: Head moved or review stale
- **WHEN** the head, a check SHA or the review SHA differs, or a critical field is missing
- **THEN** readiness is refused
