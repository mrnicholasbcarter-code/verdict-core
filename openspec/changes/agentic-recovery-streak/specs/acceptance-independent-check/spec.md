# Spec Delta

## ADDED Requirements

### Requirement: Acceptance detail reports recorded failures and what acceptance and the prober each show

The acceptance detail SHALL list the routes whose failure it recorded as `agentic_failure_recorded`, SHALL name a record error as `agentic_failure_recorded_error`, and SHALL report `recording_suppressed: "gateway_suspect"` when the mass-failure guard trips. It SHALL report `caught_by_acceptance`: the listed routes in the run's sample that acceptance failed while their probe proof was still qualified and not recovering at sampling time. It SHALL report `held_by_acceptance`, computed from the health cache: the recovering FREE and UNKNOWN routes whose `agentic_failure_source` is `acceptance_independent_check` and that have no later probe failure. Because the latest failure's source wins, a route with a later probe failure carries the source `agentic_probe` and is not counted. Precision SHALL stay computed on the listing as sampled, before any recovery write. A trend of `caught_by_acceptance` and `held_by_acceptance` SHALL be kept next to the existing acceptance trend.

#### Scenario: Acceptance detail lists what it recorded

- **GIVEN** an acceptance run that recorded a failure for one route
- **WHEN** its detail is read
- **THEN** `agentic_failure_recorded` equals that route list

#### Scenario: Mass failure is reported as suppressed

- **GIVEN** a run that measured 8 sampled listed routes and 3 of them fail every attempt, one on a model reply and two with a 502
- **WHEN** its detail is read
- **THEN** `recording_suppressed` is `"gateway_suspect"`
- **AND** `agentic_failure_recorded` is empty

#### Scenario: Cache error is named in the detail

- **GIVEN** a failing listed route and a cache that raises on save
- **WHEN** its detail is read
- **THEN** `agentic_failure_recorded_error` names the error type

#### Scenario: caught_by_acceptance counts a miss inside the sample

- **GIVEN** a listed route whose probe proof is qualified and not recovering, that acceptance fails on a model reply
- **WHEN** the run reports
- **THEN** `caught_by_acceptance` counts it
- **AND** the route counts as a failure in that run's precision

#### Scenario: held_by_acceptance counts routes held only by acceptance

- **GIVEN** a FREE route recovering with source `acceptance_independent_check`
- **WHEN** the run reports
- **THEN** `held_by_acceptance` counts it

#### Scenario: A later probe failure takes the route out of held_by_acceptance

- **GIVEN** a FREE route recovering with source `acceptance_independent_check`
- **AND** a later probe failure that sets the source to `agentic_probe`
- **WHEN** the run reports
- **THEN** `held_by_acceptance` does not count it

#### Scenario: A SUBSCRIPTION route is not counted as held

- **GIVEN** a SUBSCRIPTION route whose entry holds a recovery flag with source `acceptance_independent_check`
- **WHEN** the run reports
- **THEN** `held_by_acceptance` does not count it
