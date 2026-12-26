# Spec Delta: Story spec drafting

## ADDED Requirements

### Requirement: Canonical post-merge task placement

New designs SHALL place `(post-merge)` immediately after the open checkbox, before the task number. Approval SHALL recognize this and the prior numbered form as independently numbered tasks while preserving existing number-first fingerprints.

#### Scenario: Mixed marker positions

- **WHEN** a new draft includes a valid post-merge task and another with the marker after its number
- **THEN** shape validation rejects the draft before publication

#### Scenario: Adjacent approval tasks

- **WHEN** a numbered post-merge task follows an ordinary numbered task
- **THEN** both have separate fingerprints, unchanged by ticking or adding evidence but sensitive to substantive changes
