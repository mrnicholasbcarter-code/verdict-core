# Spec Delta

## ADDED Requirements

### Requirement: The funnel SHALL count FREE only from fact-based capacity evidence

`verdict discovery funnel` SHALL count a route under `free_by_fact` and
`free_by_rule` only when its capacity evidence is a fact-based FREE reason. A
stored `free_suffix` reason, which is a name rule the classifier no longer
writes, SHALL NOT make a route FREE. Where the identify report gives no class
for such a route, the funnel SHALL treat it as unclassified in the tool_ok
stage and SHALL NOT supply FREE for it.

#### Scenario: Stored free_suffix evidence with no class from the identify report

- **GIVEN** a health-cache entry whose `capacity_evidence` is `free_suffix`
- **AND** the identify report has no capacity class for that route
- **THEN** the route is not counted in `free_by_fact`
- **AND** `free_by_rule` has no `free_suffix` key

#### Scenario: Fact-based evidence on the same route still counts

- **GIVEN** a health-cache entry whose `capacity_evidence` is `plan_free`
- **AND** the identify report has no capacity class for that route
- **THEN** the route is counted in `free_by_fact` under `plan_free`

#### Scenario: A recovering route with stored free_suffix evidence is unclassified

- **GIVEN** a recovering health-cache entry whose `capacity_evidence` is `free_suffix`
- **AND** the identify report has no capacity class for that route
- **THEN** the tool_ok stage counts it as `recovery_unclassified` and does not hold it as FREE
