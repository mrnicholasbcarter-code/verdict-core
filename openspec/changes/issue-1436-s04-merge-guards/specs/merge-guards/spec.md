# Spec Delta

## ADDED Requirements

### Requirement: Automatic merge stays disabled
The system SHALL NOT submit a merge. The enable switch SHALL default to off and the
production submitter SHALL refuse.

#### Scenario: All evidence valid, switch off
- **WHEN** every guard passes and the switch is off
- **THEN** `evaluate()` returns a refusal and no merge command runs

### Requirement: Unknown evidence is a refusal
The system SHALL treat unknown, unreadable or ambiguous evidence as not met.

#### Scenario: Unreadable field
- **WHEN** any evidence field cannot be read
- **THEN** the guard for that field refuses

### Requirement: Operator opt-in is verified against a pinned trust anchor
The system SHALL validate each opt-in signature against the account ID and key pinned
outside the checkout, and against the complete binding.

#### Scenario: Replayed or unproven opt-in
- **WHEN** a confirmation is replayed, or the label comes from a shared login without proof
- **THEN** the guard refuses

#### Scenario: Anchor changed
- **WHEN** the anchor is missing, revoked, changed, or the policy file is tampered
- **THEN** every outstanding authorization is refused

### Requirement: Merge reads the trusted run binding
The system SHALL read the run binding from the trusted ledger and SHALL NOT keep its own.

#### Scenario: Ledger unavailable or incomplete
- **WHEN** the ledger is unavailable or the event history has a gap
- **THEN** automatic merge is refused

#### Scenario: PR replaced at identical SHAs
- **WHEN** the build PR is replaced or the run is rebound at the same SHAs
- **THEN** the old signature is refused

### Requirement: Checks are green on the exact head against the exact base
The system SHALL match all effective required checks, from branch protection and rulesets,
against the exact checked head, and SHALL require the reviewed base to equal the tip of `main`.

#### Scenario: Head or base moved
- **WHEN** the head changes, or the base advances, rewinds or is retargeted
- **THEN** the guard refuses and prior evidence is not reused

#### Scenario: Wrong or missing check
- **WHEN** a required check is missing, ruleset-only and unread, or from the wrong source
- **THEN** the guard refuses

### Requirement: Review is independent and complete
The system SHALL require a review by a different model family that covers the full diff
and impact for the exact revision.

#### Scenario: Reviewer not independent
- **WHEN** authorship is unknown or the reviewer shares a family with any author
- **THEN** the guard refuses

### Requirement: Only eligible standalone low-risk stories qualify
The system SHALL refuse stories above low risk, stories with unrelated edits, and stories
whose train membership is unknown or shared.

#### Scenario: Second ready story
- **WHEN** a second reviewed story is ready before the merge
- **THEN** the guard refuses and offers no manual standalone fallback

### Requirement: At most one submission
The system SHALL allow at most one merge submission per run and SHALL reconcile after an
interruption without resubmitting.

#### Scenario: Two controllers race
- **WHEN** two controllers claim the proof grant, or the server reply is lost
- **THEN** at most one submission occurs and restart reconciles

### Requirement: Merge runs outside the candidate's control
The system SHALL keep merge separate from the delivery client, resolve the repository
through the shared origin resolver, and deny candidate code any merge identity.

#### Scenario: Origin mismatch
- **WHEN** the origin cannot be resolved or does not match the bound repository
- **THEN** merge stays off for that run
