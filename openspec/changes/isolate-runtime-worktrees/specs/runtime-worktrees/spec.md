# Spec Delta: Runtime worktrees

## ADDED Requirements

### Requirement: Separate verification checkouts from state

State-backed runs SHALL keep verification worktrees outside protected state and preserve the durable run directory.

#### Scenario: Implementation and integration

- **WHEN** a state-backed run verifies a worker and integration
- **THEN** both checkouts are outside state and normal cleanup removes them

#### Scenario: Reopening a run

- **WHEN** a runtime reopens the same resolved run directory
- **THEN** it uses the same private worktree root and refuses a symlink redirect
