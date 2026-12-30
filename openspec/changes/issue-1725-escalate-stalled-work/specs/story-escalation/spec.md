# Spec Delta

## ADDED Requirements

### Requirement: Stalled story work moves only to a stronger route
After two rejected attempts, the system SHALL select a story node's next route only from qualified routes at a stronger measured tier, using the ordinary eligibility gate. The system SHALL stop the node when none qualifies.

#### Scenario: A stronger route qualifies
- **WHEN** a node's work was rejected twice on one tier and a stronger route qualifies
- **THEN** the node runs on the stronger route, and the change and its reason are recorded

#### Scenario: No stronger route qualifies
- **WHEN** only equally strong, weaker or pay-per-token top-tier routes remain
- **THEN** the node stops with `escalation_exhausted` and no other worker starts

#### Scenario: The strongest route fails
- **WHEN** work from a tier-0 route is rejected after escalation
- **THEN** the node stops

### Requirement: Escalation state survives a crash
The system SHALL save a node's failures, excluded routes, escalation level and attempt count with each attempt, and SHALL restore them before it assigns more work. Finished nodes SHALL NOT run again.

#### Scenario: The coordinator is killed after an escalation
- **WHEN** a new coordinator resumes the story and every earlier send has a recorded result
- **THEN** the node continues at the same level, excluded routes stay excluded and earlier findings reach the next worker

#### Scenario: The coordinator is killed after an escalated send
- **WHEN** the send to the stronger route has no recorded result
- **THEN** the node stops with `outcome_ambiguous` and no worker starts

#### Scenario: A replaced worker's route is offered as reviewer
- **WHEN** a story is reviewed after a restart
- **THEN** every route that worked on it in any earlier run is excluded from the review
