# Spec Delta

## ADDED Requirements

### Requirement: The guards judge one merge
The system SHALL refuse a merge unless the signed repository, pull request, run, revision, head and base match the repository, pull request, run, revision, head and base under evaluation, the head branch is a Verdict delivery branch, the signed policy is the policy in force and the target branch is `main`.

#### Scenario: Evidence from two pull requests
- **WHEN** each guard passes on its own fields but the signature names another pull request
- **THEN** the merge is refused

### Requirement: Unknown independence is not independence
The system SHALL refuse a merge when any author, reviewer, runtime or worker identity, any author family or the reviewer family is missing or unknown, when two of them that must differ are the same name in another spelling, and when a shared login cannot be ruled out without operator proof.

#### Scenario: Unknown author family
- **WHEN** one author's model family could not be determined
- **THEN** the merge is refused

#### Scenario: Reviewer is the author under another spelling
- **WHEN** the reviewer and an author differ only in case or surrounding spaces
- **THEN** the merge is refused

#### Scenario: Unrecognised family or malformed identity
- **WHEN** a family is not one of the canonical model families, or an identity is not a well-formed login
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
