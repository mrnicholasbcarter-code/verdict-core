# Spec Delta

## ADDED Requirements

### Requirement: Read-only workers stay inside the output directory
The system SHALL refuse a scout, researcher or reviewer write whose resolved
path is outside that worker's output directory.

#### Scenario: Parent-segment or symlink escape
- **WHEN** the candidate path uses `..` or a symlink that resolves outside the output directory
- **THEN** the write is refused

### Requirement: GitHub mutation is refused for non-delivery roles
The system SHALL refuse a GitHub or git mutation command from a scout, researcher,
reviewer or builder, and SHALL strip GitHub mutation tokens from those workers.

#### Scenario: Merge or push from a reviewer
- **WHEN** a reviewer command would merge, label, close or push
- **THEN** the command is refused
