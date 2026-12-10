# Spec Delta

## MODIFIED Requirements

### Requirement: Acceptance queues rescreen hints for failing listed routes

After the hourly tool check, `eligibility_check` SHALL call
`HealthCache.request_rescreen` with the route IDs of listed routes whose final
tool-check outcome (after the BOD-345 retry) was `"fail"`. The hint is a scheduling hint. It SHALL NOT write a proof record or make a capability decision. Separately, acceptance SHALL record an agentic failure for the route when `shared-qualification` allows it, which changes only the route's recovery state. It SHALL record nothing for a cache hit, an HTTP 400, 404 or 422, a 5xx or a connection error, and nothing when the run's mass-failure guard trips; the hint is still queued in each of those cases. An account-level outcome is not a `"fail"`, so it queues no hint and records nothing. A cache error during hint queuing or failure recording SHALL NOT fail the acceptance run.

#### Scenario: All-fail listed routes produce a rescreen hint

- **GIVEN** a listed route whose first and second tool-check attempts both return `"fail"`
- **WHEN** `eligibility_check` completes
- **THEN** `HealthCache.rescreen_requests()` contains that route ID
- **AND** the route's `agentic_ok` and `agentic_checked_at` are unchanged
- **AND** the route's recovery state is set with source `acceptance_independent_check` when every failing attempt was a model-behaviour failure and the guard did not trip
- **AND** the route has no recovery state when a failing attempt was a cache hit, a 404 or a gateway error, or when the guard tripped

#### Scenario: Partial failure does not produce a rescreen hint

- **GIVEN** a listed route whose first attempt returns `"fail"` and second attempt returns `"pass"`
- **WHEN** `eligibility_check` completes
- **THEN** `HealthCache.rescreen_requests()` does NOT contain that route ID
