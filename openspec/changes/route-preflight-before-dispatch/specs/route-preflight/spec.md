# Spec Delta

## ADDED Requirements

### Requirement: Worker routes are qualified before an attempt is charged
The runtime SHALL qualify the selected route with a bounded, no-write probe of the effective executor's response contract before it charges a worker attempt, creates a worktree or issues a dispatch permit.

#### Scenario: The route answers under the contract
- **WHEN** the probe returns a valid response for the exact route, model and contract
- **THEN** the runtime records a passing `preflight` event with the contract digest and expiry, and dispatches the worker

#### Scenario: The route does not honour the contract
- **WHEN** the probe times out, fails, lacks the required tool call or file result, or reports another route or model
- **THEN** the runtime records a refused `preflight` event, excludes the route and selects another without charging an attempt

#### Scenario: The route is rate limited
- **WHEN** the probe is refused with a rate limit
- **THEN** the node stops as BLOCKED without probing further routes

#### Scenario: The machine is not set up
- **WHEN** the probe cannot be signed, serve does not answer, or serve refuses the assignment
- **THEN** the node stops as BLOCKED with a `harness_configuration` failure and no route is excluded

#### Scenario: The executor sends through serve
- **WHEN** an OpenCode or ACP route is probed
- **THEN** the probe carries a signed assignment for exactly that route

#### Scenario: The executor is not on the bound gateway
- **WHEN** a run is bound to a gateway and the executor's address differs or is unknown
- **THEN** the node stops as BLOCKED with `dispatch_denied` and neither a probe nor a credential is sent

### Requirement: Qualification is bound and expires
A qualification SHALL apply only to the contract digest and route it was issued for, only until its expiry, and only to the executor instance that was probed.

#### Scenario: Proof expired while waiting for a slot
- **WHEN** a node obtains a worker slot after its qualification expired, or with under a minute of it left
- **THEN** the same route is qualified again before anything is dispatched, and it is not excluded for having waited

#### Scenario: The gateway sheds the probe
- **WHEN** the gateway answers that it is busy, before any provider saw the probe
- **THEN** the same route is probed again after a short wait, within the node's attempt bound

#### Scenario: The node that owns a shared probe is cancelled
- **WHEN** other nodes wait on that probe
- **THEN** one of them probes again, and the route is not refused because of the cancellation

#### Scenario: No fresh proof at the send boundary
- **WHEN** a worker send has no matching, unexpired qualification
- **THEN** the send is refused and no second probe is made

### Requirement: A refusal before dispatch does not consume story budget
The story lifecycle SHALL void the EXECUTE charge when a run ended on preflight refusals with no worker attempt.

#### Scenario: Every route is refused
- **WHEN** no worker attempt was made because all routes for a node of any kind failed preflight
- **THEN** the story is BLOCKED and its EXECUTE debit is voided

#### Scenario: Another node's worker ran
- **WHEN** a node of any kind was dispatched before the refusals
- **THEN** the EXECUTE debit stands
