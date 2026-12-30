# Spec Delta

## ADDED Requirements

### Requirement: The guards judge one merge
The system SHALL refuse a merge unless the signed repository, pull request, run, revision, head and base match the evidence that every other guard used, the signed policy is the policy in force and the target branch is `main`.

#### Scenario: Evidence from two pull requests
- **WHEN** each guard passes on its own fields but the signature names another pull request
- **THEN** the merge is refused

### Requirement: Server-side enforcement is demonstrated
The system SHALL refuse a merge without recorded proof that the server blocks it when the base, label or switch changes before the merge commits.

#### Scenario: No recorded proof
- **WHEN** the proof is missing or not affirmative
- **THEN** the merge is refused

### Requirement: Only a successful required check is green
The system SHALL refuse a merge when any required check ended in a result other than success.

#### Scenario: Skipped check
- **WHEN** a required check on the exact head was skipped, neutral or cancelled
- **THEN** the merge is refused

### Requirement: The first delivery may qualify
The system SHALL NOT require earlier ready runs before a story qualifies for automatic merge.

#### Scenario: No earlier runs
- **WHEN** the first delivery has complete evidence for every guard and the switch is on
- **THEN** the guards allow it
