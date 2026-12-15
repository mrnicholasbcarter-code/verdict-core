# Spec Delta

## ADDED Requirements

### Requirement: Attempt timeouts cool the route for one run only
The system SHALL cool a route for the current run when an attempt on it is classified
`timeout`, for the failure's cooldown duration (120 seconds when the worker supplies no retry
hint). The system SHALL NOT write that failure to the shared health cache or to the selector
state file.

#### Scenario: Timeout seen by another run
- **WHEN** an attempt on a route is classified `timeout` in one run
- **THEN** a second run sharing the same health cache and selector state file does not treat
  the route as cooling because of it

#### Scenario: Timeout seen by the same run
- **WHEN** an attempt on a route is classified `timeout`
- **THEN** the same run neither selects nor launches that route until the cooldown expires

### Requirement: Other failure categories keep their current scope
The system SHALL keep recording every failure category other than `timeout` as it does
today.

#### Scenario: Provider rate limit
- **WHEN** a provider reports a rate limit for a route
- **THEN** every run on the machine sees the route as cooling until it expires

#### Scenario: Route-scope failure other than timeout
- **WHEN** an attempt on a route is classified `empty_output`
- **THEN** the failure is recorded in the shared health cache as before

### Requirement: Concurrent health cache writers lose no entries
The system SHALL keep every entry when several processes record results in the shared health
cache at the same time.

#### Scenario: Two writer processes
- **WHEN** two processes each record a result for a different route at the same time
- **THEN** both results are present afterwards
