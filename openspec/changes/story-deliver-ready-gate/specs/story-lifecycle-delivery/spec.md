# Spec Delta

## ADDED Requirements

### Requirement: DELIVER reaches READY only after the delivery ready gate passes

The story lifecycle DELIVER stage SHALL invoke the existing delivery service with its ready gate enabled. It SHALL transition to `WAIT_CHECKS` only when delivery succeeds and the service reports the ready gate passed. A failed or unproven ready gate SHALL block DELIVER with its failure reason (or a fail-closed fallback reason); it SHALL NOT be treated as successful publication for lifecycle progression.

#### Scenario: Ready gate passes
- **WHEN** the delivery service publishes the story PR and its existing ready gate passes
- **THEN** DELIVER records the published PR as ready and proceeds to `WAIT_CHECKS`
- **AND** the delivery service writes its ready evidence through its existing gate path

#### Scenario: Ready gate fails
- **WHEN** delivery publishes a PR but the ready gate reports failure
- **THEN** DELIVER blocks with the ready-gate reason
- **AND** the lifecycle does not treat the PR as ready

#### Scenario: Resume after ready publication
- **WHEN** a prior DELIVER effect has an intent but no durable effect outcome, and the delivery record confirms the same story's PR is ready
- **THEN** DELIVER reconciles the existing delivery as ready without dispatching the publish effect again
