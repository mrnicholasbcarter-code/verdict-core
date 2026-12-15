# Spec Delta

## Purpose
Decide which attempt failures become route health evidence that every run on the machine
reads, and which stay inside the run that saw them, so one slow attempt does not cool a
route for other runs.

## ADDED Requirements

### Requirement: Attempt timeouts cool the route for one run only
The system SHALL cool a route for the current run when a worker, planner or reviewer attempt
on it is classified `timeout`. The cooldown SHALL end at the failure time plus the failure's
cooldown duration (120 seconds when the failure carries no retry hint) and SHALL be held in
memory only. The system SHALL NOT write that failure to the shared health cache or to the
selector state file.

#### Scenario: Timeout seen by another run
- **WHEN** an attempt on a route is classified `timeout` in one run
- **THEN** a second run sharing the same health cache and selector state file does not treat
  the route as cooling because of it

#### Scenario: Timeout seen by the same run
- **WHEN** an attempt on a route is classified `timeout`
- **THEN** the same run neither selects the route nor passes it at the pre-dispatch recheck
  until the cooldown ends

#### Scenario: Planner or reviewer timeout
- **WHEN** a planner or reviewer attempt on a route is classified `timeout`
- **THEN** nothing is written to the shared health cache or the selector state file

### Requirement: Other failure categories keep their current scope
The system SHALL keep recording every failure whose classifier category is not `timeout` as
it does today.

#### Scenario: Provider rate limit
- **WHEN** a provider reports a rate limit for a route
- **THEN** every run on the machine sees the route as cooling until it expires

#### Scenario: Stalled attempt
- **WHEN** an attempt on a route is classified `stalled`
- **THEN** the failure is recorded in the shared health cache as before

### Requirement: Concurrent health cache writers lose no entries
The system SHALL keep every entry when several processes record results in the shared health
cache at the same time.

#### Scenario: Two writer processes
- **WHEN** two processes each record a result for a different route at the same time
- **THEN** both results are present afterwards
