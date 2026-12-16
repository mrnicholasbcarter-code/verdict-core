# Spec Delta

## Purpose
Decide which attempt failures become route health evidence that every run on the machine
reads, which stay inside the run that saw them, and when a route whose attempt hit its own
deadline is tried again, so one slow attempt neither cools a route for other runs nor ends a
story that has no other route.

## ADDED Requirements

### Requirement: An attempt that hits its own deadline cools the route for one run only
An attempt-ceiling timeout is an attempt that a worker, planner or reviewer ended because its
own deadline passed, as the executor reports it. The system SHALL cool the route for the
current run after an attempt-ceiling timeout. The cooldown SHALL end at the failure time plus
the failure's cooldown duration (120 seconds when the failure carries no retry hint) and SHALL
be held in memory only. The system SHALL NOT write that failure to the shared health cache or
to the selector state file, and SHALL report the cooldown's cause as an attempt timeout.

#### Scenario: Attempt-ceiling timeout seen by another run
- **WHEN** an attempt on a route hits its own deadline in one run
- **THEN** a second run sharing the same health cache and selector state file does not treat
  the route as cooling because of it

#### Scenario: Attempt-ceiling timeout seen by the same run
- **WHEN** an attempt on a route hits its own deadline
- **THEN** the same run neither selects the route nor passes it at the pre-dispatch recheck
  until the cooldown ends
- **AND** the reason it reports names an attempt timeout, not a serve denial

#### Scenario: Planner or reviewer attempt hits its deadline
- **WHEN** a planner or reviewer attempt on a route hits its own deadline
- **THEN** nothing is written to the shared health cache or the selector state file

### Requirement: A route that hit the attempt ceiling is tried again only when no other route is eligible
After an attempt of a work node on a route is an attempt-ceiling timeout, the system SHALL
send that node's next attempt to another eligible route. When no other route is eligible, the
system SHALL send the next attempt to that route once, after its run cooldown ends, and SHALL
record an event that names the route and says it was repeated because it was the only
eligible route. The system SHALL wait for that cooldown even when the node already waited for
another cooldown, and SHALL fail the node closed instead when the cooldown left is longer than
the run's cooldown wait limit (120 seconds by default). The repeated attempt SHALL count
against the node's attempt limit, and every other eligibility check SHALL still apply to it.

#### Scenario: Another route is eligible
- **WHEN** a node's attempt on route A hits its own deadline and route B is eligible
- **THEN** the node's next attempt runs on route B

#### Scenario: Only the route that hit the ceiling is eligible
- **WHEN** a node's attempt on route A hits its own deadline and no other route is eligible
- **THEN** the node's next attempt runs on route A after A's run cooldown ends
- **AND** the run records an event naming route A as repeated because it was the only
  eligible route

#### Scenario: The node already waited once
- **WHEN** a node waited for a short cooldown earlier, then its attempt on route A hits its
  own deadline and no other route is eligible
- **THEN** the node still waits for A's run cooldown and runs on route A

#### Scenario: The cooldown is longer than the wait limit
- **WHEN** route A's run cooldown left is longer than the run's cooldown wait limit and no
  other route is eligible
- **THEN** the node fails closed

#### Scenario: The repeat hits the ceiling too
- **WHEN** the repeated attempt on route A also hits its own deadline and no other route is
  eligible
- **THEN** the node is not sent to route A again and fails closed

### Requirement: Other failures keep their current scope
The system SHALL keep recording every failure that is not an attempt-ceiling timeout as it
does today, including a failure classified `timeout` only because its error text mentions a
timeout.

#### Scenario: Provider error text mentions a timeout
- **WHEN** an attempt on a route fails with a provider error such as "connect timed out" and
  no status, before the attempt's own deadline
- **THEN** the failure is recorded in the shared health cache as before
- **AND** a node whose only eligible route this was is not sent to it again

#### Scenario: An ACP agent does not answer setup
- **WHEN** an ACP agent does not answer `initialize`, `session/new` or a config request
  within the setup timeout
- **THEN** the failure is a timeout that is not the attempt ceiling, recorded in the shared
  health cache as before
- **AND** a node whose only eligible route this was is not sent to it again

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
