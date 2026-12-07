# Spec Delta

## ADDED Requirements

### Requirement: An ordinary worker reroute may confirm only cap-deferred candidates

`verdict orchestrate` SHALL preserve its normal first-pass confirmation cap of eight. After a dispatched worker failure classified `REROUTE`, an ordinary replacement selection MAY use an extra confirmation batch only when the first pass selects no route, spends its positive confirmation cap, and identifies at least one route deferred solely for that cap. Continuation SHALL be opt-in with `--allow-reroute-confirmations`, default off. It SHALL NOT apply to initial dispatch, planner or reviewer selection, or escalation selection.

The selector SHALL consider only the exact deferred route IDs in their existing probe order and SHALL NOT rerun refresh or repeat a confirmation sent by the first pass or the extra batch. Before sending, it SHALL recheck all current admission, task, health, cost, provider, cooldown, load, and lease restrictions. The extra batch SHALL NOT probe metered or unknown-cost routes. The runtime SHALL permit worker dispatch only after current exact-route proof and the existing attempt permit and serve gates. Tool proof alone SHALL NOT suffice; admission SHALL only narrow.

#### Scenario: The first deferred route confirms after a serve denial

- **WHEN** an ordinary reroute follows `provider_unhealthy`, eight first-pass confirmation sends fail, a ninth candidate was deferred solely by the cap, and the extra batch is authorized
- **THEN** the selector confirms that ninth route once, selects it only on valid exact-route proof, and dispatches it only with the existing worker permit and serve checks

#### Scenario: A deferred route becomes ineligible

- **WHEN** a deferred route loses admission or authority, an applicable cooldown or lease takes effect, or newer negative evidence makes the route unavailable
- **THEN** the selector sends no additional confirmation to that route and does not dispatch it

#### Scenario: The extra pass is not authorized for this call

- **WHEN** the opt-in is absent, probing is disabled, the first pass selects a route, or the selector was invoked outside ordinary worker reroute
- **THEN** no extra confirmation is sent and the first-pass selection behavior is unchanged

### Requirement: The extra confirmation batch has one durable reservation per run

The controller SHALL durably reserve one additional batch per run before sending any extra confirmation. Competing nodes and controllers SHALL NOT obtain a second reservation. Cancellation, crash, supervisor restart, and manual `--resume` SHALL NOT refill a consumed reservation. A reservation that cannot be made durable or whose prior state cannot be validated SHALL NOT authorize any additional send.

The batch SHALL allow at most eight requests, one output token per request, 1 MiB cumulative response bytes, and 120 seconds or the remaining run deadline, whichever is shorter. The transport SHALL respect the remaining limits. No request may start after cancellation or authority expiry. The run SHALL record the reservation, send counts and stop reason in digest-bound events separate from worker dispatch attempts.

#### Scenario: A controller stops after reservation

- **WHEN** a controller reserves the batch and stops before or during the extra sends
- **THEN** any resumed controller observes a consumed reservation and sends no further confirmations under that batch

#### Scenario: The extra pass cannot keep probing

- **WHEN** the response-byte, request, or elapsed-time limit is reached, cancellation is observed, or probe authority expires
- **THEN** no further confirmation is sent and the run records which constraint stopped the batch

### Requirement: A confirmation cap is distinguishable from an empty worker pool

When a worker replacement cannot be selected and candidate routes remain unexamined solely because the confirmation cap was reached, the runtime SHALL fail closed with `probe_budget_exhausted` and record why it could not continue. It SHALL NOT report a genuinely empty pool or imply that unexamined routes are safe to dispatch. If the pool is genuinely exhausted, existing `pool_exhausted` behavior SHALL remain.

#### Scenario: The first pass hits the cap without extra authority

- **WHEN** a positive confirmation cap is spent and leaves an otherwise selectable route unconfirmed, with no extra batch authorized
- **THEN** the runtime blocks with `probe_budget_exhausted`, sends no extra confirmation, and makes no worker dispatch

#### Scenario: No candidates were deferred by a confirmation cap

- **WHEN** a worker pool is genuinely exhausted without cap-deferred candidates
- **THEN** the runtime blocks with `pool_exhausted` using the existing eligibility evidence

### Requirement: Default worker-attempt sizing uses the discovered inventory snapshot

`verdict orchestrate` SHALL derive the default `max_attempts_per_node` from the row count of the existing successful `fetch_inventory` result before filtering. Counts below 50 SHALL yield 4 attempts, counts from 50 through 499 SHALL yield 8, and counts of 500 or more SHALL yield 12. An explicit `--max-attempts-per-node` SHALL take precedence. Deriving the count SHALL NOT trigger a second fetch or change admission, proof, or extra confirmation authority.

#### Scenario: Scope narrows a large inventory to a small pool

- **WHEN** the existing inventory fetch returns 500 rows, scope leaves one route, and no attempt override is provided
- **THEN** the policy sets `max_attempts_per_node` to 12 while the selector evaluates only the scoped pool

#### Scenario: The operator chooses a lower ceiling

- **WHEN** the discovered inventory has at least 500 rows and `--max-attempts-per-node 2` is provided
- **THEN** the policy sets `max_attempts_per_node` to 2 and no probe budget changes
