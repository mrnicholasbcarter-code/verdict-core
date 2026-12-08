# Spec Delta

## ADDED Requirements

### Requirement: Identify screen re-tests a recovering route

`screen_models` SHALL treat a FREE route that is recovering, through the capacity helper, as a candidate: it SHALL NOT skip the route as `skipped_fresh` or as an alias of a handled route, and a sibling's proof SHALL NOT count for it. It SHALL read the route's own entry inside the per-route decision. All other limits SHALL still apply, including negative state, provider backoff, stopped providers, cooldowns, route, provider and pool caps, the shared lease, consent, the no-tools skip and the capacity filter. No new probe kind or consent SHALL be added. The screen report SHALL count recovering routes it did not reach as `recovering_not_reached`. UNKNOWN routes stay outside the screen's capacity filter, so a recovering UNKNOWN route is not re-screened.

#### Scenario: Recovering route with a fresh pass is probed

- **GIVEN** a recovering route with a streak of 1 and a fresh agentic pass
- **WHEN** `screen_models` runs
- **THEN** the route is probed and not `skipped_fresh`

#### Scenario: Sibling pass does not skip a recovering route

- **GIVEN** a recovering route whose alias has a fresh qualified proof
- **WHEN** `screen_models` runs
- **THEN** the recovering route is probed

#### Scenario: Recovering SUBSCRIPTION route is not re-screened

- **GIVEN** a SUBSCRIPTION route with the recovery flag stored and a fresh pass
- **WHEN** `screen_models` runs
- **THEN** the route is `skipped_fresh` and spends no quota

#### Scenario: Recovering route in negative state is still skipped

- **GIVEN** a recovering route in negative health state
- **WHEN** `screen_models` runs
- **THEN** the route is `skipped_negative`

#### Scenario: Recovering route on a stopped provider is counted

- **GIVEN** a recovering route on a provider the screen stopped on a rate limit
- **WHEN** `screen_models` finishes
- **THEN** the route is not probed
- **AND** `recovering_not_reached` includes it

#### Scenario: Recovering route without tools is still skipped

- **GIVEN** a recovering route whose catalog row does not declare tools
- **WHEN** `screen_models` runs
- **THEN** the route is `skipped_no_tools`

#### Scenario: Two screen runs end recovery

- **GIVEN** a recovering route with a streak of 0
- **WHEN** two screen runs each probe it and it passes both times
- **THEN** the route is no longer recovering
