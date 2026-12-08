# Spec Delta

## ADDED Requirements

### Requirement: A recovering free route is not eligible until two consecutive passes

A FREE or UNKNOWN route under the agentic gate that is recovering SHALL NOT be qualified, even with a fresh pass. The gate SHALL return the reason `agentic_recovering`, before any fresh-failure check and before the discovery registry fallback. A route with no recorded failure SHALL still qualify on one fresh pass. Session evidence SHALL NOT bypass recovery.

#### Scenario: One pass after a failure is not enough

- **GIVEN** a FREE route whose last counted failure is followed by one passing tool test
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: Registry proof does not bypass recovery

- **GIVEN** a recovering FREE route with a fresh registry tool proof
- **WHEN** the gate evaluates it
- **THEN** the reason is `agentic_recovering`

#### Scenario: Never-failed route needs one pass

- **GIVEN** a FREE route with a fresh pass and no recorded failure
- **WHEN** the gate evaluates it
- **THEN** it qualifies

### Requirement: Eligibility output shows the recovery streak

`verdict eligibility --json` SHALL show, for a recovering route, the reason `agentic_recovering` and an `agentic_capability` object with `recovering` true, `pass_streak`, `passes_needed`, `failure_at` and `failure_source`. A route that is not recovering SHALL keep today's `agentic_capability` keys. Acceptance detail SHALL list the routes whose failure it recorded.

#### Scenario: Recovering route is visible

- **GIVEN** a recovering route with a streak of 1
- **WHEN** `verdict eligibility --json` runs
- **THEN** the route's reason is `agentic_recovering`
- **AND** `agentic_capability` shows `pass_streak` 1 and `passes_needed` 2
