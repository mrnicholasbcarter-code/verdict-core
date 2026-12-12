# Spec Delta

## ADDED Requirements

### Requirement: A recovering free route is not eligible until two consecutive passes

A FREE or UNKNOWN route under the agentic gate that is recovering SHALL NOT be qualified, even with a fresh pass. The gate SHALL return the reason `agentic_recovering`, before any fresh-failure check and before the discovery registry fallback. A route with no recorded failure SHALL still qualify on one fresh pass. Session evidence SHALL NOT bypass recovery. The reason is returned once the liveness stage passes; a route in liveness backoff keeps its liveness reason.

#### Scenario: One pass after a failure is not enough

- **GIVEN** a FREE route whose last counted failure is followed by one passing agentic probe
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: UNKNOWN route in recovery

- **GIVEN** an UNKNOWN route that is recovering
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: Registry proof does not bypass recovery

- **GIVEN** a recovering FREE route with a fresh registry tool proof
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: Fresh session pass does not lift recovery at the gate

- **GIVEN** a recovering FREE route with a fresh session pass
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: Never-failed route needs one pass

- **GIVEN** a FREE route with a fresh pass and no recorded failure
- **WHEN** the gate evaluates it
- **THEN** it qualifies

#### Scenario: A route in liveness backoff keeps its liveness reason

- **GIVEN** a recovering FREE route whose liveness stage fails
- **WHEN** the gate evaluates it
- **THEN** the reason is the liveness reason, not `agentic_recovering`

### Requirement: Eligibility output shows the recovery streak

`verdict eligibility --json` SHALL show, for a recovering FREE or UNKNOWN route, the reason `agentic_recovering` and an `agentic_capability` object with `recovering` true, `pass_streak`, `passes_needed`, `failure_at` and `failure_source`. A route that is not recovering SHALL keep today's `agentic_capability` keys.

#### Scenario: Recovering route is visible

- **GIVEN** a recovering FREE route with a streak of 1
- **WHEN** `verdict eligibility --json` runs
- **THEN** `agentic_capability.recovering` is true with `pass_streak` 1 and `passes_needed` 2

#### Scenario: Non-recovering route keeps today's keys

- **GIVEN** a route that is not recovering
- **WHEN** `agentic_capability()` is evaluated
- **THEN** its keys are exactly the keys it had before this change

### Requirement: Recovery acts only on FREE and UNKNOWN routes

`agentic_capability()` SHALL take the route's capacity class. One helper, `agentic_recovery_applies`, SHALL decide whether recovery acts on a route: it is true only when the entry is recovering and the route's capacity class is FREE or UNKNOWN. Recovery SHALL change `qualified`, the screen, the eligibility output and every reader only through that helper. For a SUBSCRIPTION or METERED route, `agentic_capability()` SHALL return the same `qualified` and the same keys as before this change, with no `recovering` key. The gate, the screen, the verified-model list, the identify pools, the passive report, the discovery funnel, the prove-at-rest stats and warm pool, and the harness compat view SHALL all use it. A SUBSCRIPTION or METERED route SHALL never be re-screened, shown as recovering or refused, and SHALL spend no quota, because of recovery. The stored flag MAY exist on its entry.

#### Scenario: SUBSCRIPTION route with a stored flag is unaffected

- **GIVEN** a SUBSCRIPTION route whose entry has the recovery flag set and a fresh pass
- **WHEN** the gate, the screen, the verified-model list and the other readers evaluate it
- **THEN** none shows it as recovering or refuses it
- **AND** `agentic_capability()` returns `qualified` true with no `recovering` key
- **AND** the screen skips it as `skipped_fresh` as it would without the flag

#### Scenario: METERED route with a stored flag is unaffected

- **GIVEN** a METERED route whose entry has the recovery flag set
- **WHEN** the gate and the readers evaluate it
- **THEN** its result is the result it had before this change
- **AND** `agentic_capability()` has no `recovering` key

### Requirement: Readers show a recovering route as not proven

Every reader of agentic proof SHALL show a recovering FREE or UNKNOWN route as not proven and not eligible, with the reason `agentic_recovering`, through the helper above. The readers are the discovery funnel, the verified-model list, the identify pools, the prove-at-rest stats and warm pool, and the harness compat view.

#### Scenario: Funnel names the recovering reason

- **GIVEN** a recovering route in the discovery funnel
- **WHEN** the funnel reports its drop reason
- **THEN** the reason is `agentic_recovering`

#### Scenario: Verified-model list excludes a recovering route

- **GIVEN** a recovering route with a fresh pass
- **WHEN** the verified-model list is built
- **THEN** the route is not listed as proven

#### Scenario: Warm pool and stats do not count a recovering route

- **GIVEN** a recovering route with a fresh pass
- **WHEN** the prove-at-rest stats and warm pool are built
- **THEN** the route is not counted as proven
