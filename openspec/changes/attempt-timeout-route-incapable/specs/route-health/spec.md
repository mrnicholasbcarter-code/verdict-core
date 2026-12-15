# Spec Delta

## Purpose
Decide which attempt failures become route health evidence that every run on the machine
reads, which stay inside the run that saw them, and when a timed-out route is tried again,
so one slow attempt neither cools a route for other runs nor ends a story that has no other
route.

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

### Requirement: A timed-out route is tried again only when no other route is eligible
After an attempt of a work node on a route is classified `timeout`, the system SHALL send that
node's next attempt to another eligible route. When no other route is eligible, the system
SHALL send the next attempt to the timed-out route once, after its run cooldown ends, and SHALL
record an event that names the route and says it was repeated because it was the only
eligible route. The repeated attempt SHALL count against the node's attempt limit, and every
other eligibility check SHALL still apply to it.

#### Scenario: Another route is eligible
- **WHEN** a node's attempt on route A is classified `timeout` and route B is eligible
- **THEN** the node's next attempt runs on route B

#### Scenario: Only the timed-out route is eligible
- **WHEN** a node's attempt on route A is classified `timeout` and no other route is eligible
- **THEN** the node's next attempt runs on route A after A's run cooldown ends
- **AND** the run records an event naming route A as repeated because it was the only
  eligible route

#### Scenario: The repeat times out too
- **WHEN** the repeated attempt on route A is also classified `timeout` and no other route is
  eligible
- **THEN** the node is not sent to route A again and fails closed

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
