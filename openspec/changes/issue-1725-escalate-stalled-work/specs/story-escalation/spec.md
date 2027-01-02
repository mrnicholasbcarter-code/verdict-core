# Spec Delta

## ADDED Requirements

### Requirement: Stalled story work moves only to a stronger route
After two rejected attempts, the system SHALL select a story node's next route only from qualified routes at a measured tier stronger than every tier whose work was rejected, using the ordinary eligibility gate. The system SHALL stop the node when none qualifies. No escalation SHALL select a pay-per-token or unknown-capacity tier-0 route.

#### Scenario: A stronger route qualifies
- **WHEN** a node's work was rejected twice on one tier and a stronger route qualifies
- **THEN** the node runs on the stronger route, and the change and its reason are recorded

#### Scenario: No stronger route qualifies
- **WHEN** only equally strong, weaker or pay-per-token top-tier routes remain
- **THEN** the node stops with `escalation_exhausted` and no other worker starts

#### Scenario: A weaker route is rejected after a stronger one
- **WHEN** work from a route is rejected, and the next rejected work comes from a weaker route
- **THEN** the next route is stronger than the stronger of the two

#### Scenario: The strongest route fails
- **WHEN** work from a tier-0 route is rejected after escalation
- **THEN** the node stops

### Requirement: Escalation state survives a crash
The system SHALL save a node's failures, excluded routes, escalation level and attempt count with each attempt, including what a failure excluded, and SHALL restore them before it assigns more work. Finished nodes SHALL NOT run again.

#### Scenario: The coordinator is killed after an escalation
- **WHEN** a new coordinator resumes the story and every earlier send has a recorded result
- **THEN** the node continues at the same level, excluded routes stay excluded and earlier findings reach the next worker

#### Scenario: The coordinator is killed between a failure and the next send
- **WHEN** a route failed and the coordinator is killed before it sends work to another
- **THEN** the new coordinator does not send to the failed route again

#### Scenario: The coordinator is killed after an escalated send
- **WHEN** the send to the stronger route has no recorded result
- **THEN** the node stops with `outcome_ambiguous` and no worker starts

#### Scenario: Saved state predates or differs from the capacity policy
- **WHEN** a resumed node has a saved level with no capacity limit, or with another one
- **THEN** the current policy's top-tier capacity limit applies

#### Scenario: The coordinator is killed while a node is stopping for good
- **WHEN** a failure that cannot be retried is saved and the coordinator is killed before the node is marked blocked
- **THEN** the new coordinator blocks the story without sending work, until an operator clears the block

#### Scenario: Several nodes stopped for good
- **WHEN** more than one node has a failure that cannot be retried
- **THEN** the story's blockers name every one of them, and one `clear_block` releases them all

#### Scenario: A replaced worker's route is offered as reviewer
- **WHEN** a story is reviewed after a restart
- **THEN** every route that worked on it in any earlier run is excluded from the review
