# Spec Delta: Story spec drafting
## ADDED Requirements

### Requirement: Preserve feedback during a drafting attempt

Each revision prompt SHALL retain the original prompt and all sanitized gate failures from the current attempt, in order, inside one collision-checked untrusted-data fence around the failures. The loop SHALL NOT carry findings across attempts or increase its two-revision, call or wall limits.

#### Scenario: Two distinct failures precede the final draft

- **WHEN** the original draft fails the shape gate and its revision fails validation
- **THEN** the last revision receives both findings in order inside one fence and a further failure stops the attempt without publication
