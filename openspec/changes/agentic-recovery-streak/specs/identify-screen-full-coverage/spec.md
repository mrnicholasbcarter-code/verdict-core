# Spec Delta

## ADDED Requirements

### Requirement: Identify screen re-tests a recovering route

`screen_models` SHALL treat a route that is recovering as a candidate: it SHALL NOT skip the route as `skipped_fresh` or as an alias of a handled route, and a sibling's proof SHALL NOT count for it. All other limits SHALL still apply, including negative state, provider backoff, stopped providers, cooldowns, route, provider and pool caps, the shared lease, consent, and the no-tools skip. No new probe kind or consent SHALL be added.

#### Scenario: Recovering route with a fresh pass is probed

- **GIVEN** a recovering route with a streak of 1 and a fresh agentic pass
- **WHEN** `screen_models` runs
- **THEN** the route is probed and not `skipped_fresh`

#### Scenario: Sibling pass does not skip a recovering route

- **GIVEN** a recovering route whose alias has a fresh qualified proof
- **WHEN** `screen_models` runs
- **THEN** the recovering route is probed

#### Scenario: Recovering route in negative state is still skipped

- **GIVEN** a recovering route in negative health state
- **WHEN** `screen_models` runs
- **THEN** the route is `skipped_negative`
