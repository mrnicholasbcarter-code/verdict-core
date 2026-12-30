# Spec Delta

## ADDED Requirements

### Requirement: Files written for read-only roles stay inside the output directory
The system SHALL refuse to write a reviewer or research file whose resolved path is
outside that role's output directory. A node's research pack is advisory, so it is skipped
instead of failing the run. Any other context artifact refuses.

#### Scenario: Parent-segment or symlink escape
- **WHEN** the candidate path uses `..` or a symlink that resolves outside the output directory
- **THEN** nothing is written there

### Requirement: Workers start without the operator's GitHub login
The system SHALL start OpenCode, ACP, Prime and reviewer processes without GitHub token
variables, the operator's `gh` login, git credential helpers or the SSH agent.

#### Scenario: A worker asks for a login
- **WHEN** a worker process runs `gh auth token`, or git asks its credential helpers or askpass program for github.com
- **THEN** neither returns the operator's credentials

#### Scenario: A goal mentions GitHub
- **WHEN** a run's goal starts with a GitHub URL
- **THEN** the review runs normally
