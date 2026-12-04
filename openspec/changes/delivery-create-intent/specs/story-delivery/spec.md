# Spec Delta: Story delivery

## ADDED Requirements

### Requirement: At most one create attempt per delivery run

Before invoking GitHub to create a pull request, delivery SHALL persist an exclusive creation intent in its run directory. Once intent exists, delivery SHALL NOT automatically issue another create for that run, including after a crash or ambiguous remote response.

#### Scenario: GitHub creates the PR but the client times out
- **WHEN** create has an ambiguous result and a subsequent invocation finds no matching PR
- **THEN** the outcome is `creation_unconfirmed` and exactly one create was issued across both invocations

#### Scenario: Linked draft becomes visible
- **WHEN** exactly one open draft on the expected branches matches the intended integration commit and carries the original intent marker
- **THEN** delivery recovers that PR without issuing a new create

#### Scenario: Failure before intent
- **WHEN** delivery stops before reserving creation intent
- **THEN** a later invocation may retry the normal publication path
