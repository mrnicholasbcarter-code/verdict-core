# Spec Delta

## ADDED Requirements

### Requirement: Acceptance detail reports recorded failures and what acceptance and the prober each show

The acceptance detail SHALL list the routes whose failure it recorded as `agentic_failure_recorded`, SHALL name a record error as `agentic_failure_recorded_error`, and SHALL report `recording_suppressed` when the mass-failure guard trips. It SHALL report `caught_by_acceptance`: the listed routes in the run's sample that acceptance failed while their probe proof was still qualified and not recovering at sampling time. It SHALL report `held_by_acceptance`: the routes out of the listing only because of an acceptance-recorded failure, which are routes with the reason `agentic_recovering`, source `acceptance_independent_check` and a probe pass newer than the failure. Precision SHALL stay computed on the listing as sampled, before any recovery write. A trend of `caught_by_acceptance` and `held_by_acceptance` SHALL be kept next to the existing acceptance trend.

#### Scenario: Acceptance detail lists what it recorded

- **GIVEN** an acceptance run that recorded a failure for one route
- **WHEN** its detail is read
- **THEN** `agentic_failure_recorded` lists that route

#### Scenario: caught_by_acceptance counts a miss inside the sample

- **GIVEN** a listed route whose probe proof is qualified and not recovering, that acceptance fails on a model reply
- **WHEN** the run reports
- **THEN** `caught_by_acceptance` counts it
- **AND** the route counts as a failure in that run's precision

#### Scenario: held_by_acceptance counts routes held only by acceptance

- **GIVEN** a route recovering with source `acceptance_independent_check` and a probe pass newer than the failure
- **WHEN** the run reports
- **THEN** `held_by_acceptance` counts it
- **AND** a route recovering from a probe failure is not counted
