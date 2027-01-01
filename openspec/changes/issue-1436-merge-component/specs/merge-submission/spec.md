# Spec Delta

## ADDED Requirements

### Requirement: The operator's switch comes first
The system SHALL offer a pull request for merge only when the policy in the repository's state directory outside the checkout turns the switch on, and with it off SHALL read nothing else and send nothing.

#### Scenario: No policy
- **WHEN** the policy is missing, unreadable or does not say `true`
- **THEN** the story waits for the merge as before

### Requirement: Every guard passes, before and after the claim
The system SHALL send a merge only when every guard passes on evidence read before claiming the pull request and again after it, with the head, base and grant unchanged.

#### Scenario: Head or base moves after the claim
- **WHEN** the second read shows another head or base
- **THEN** nothing is sent and the grant stays consumed

#### Scenario: Missing evidence
- **WHEN** a guard has no trusted source for a field
- **THEN** it refuses and names the field

### Requirement: A pull request is submitted at most once
The system SHALL take one exclusive claim per pull request, record the submission before sending it, and SHALL NOT send again after a claim.

#### Scenario: Reply lost
- **WHEN** the command ends without a readable result
- **THEN** no second command is sent and the result is read from GitHub

#### Scenario: Earlier attempt unresolved
- **WHEN** another pull request's attempt failed or has no known result
- **THEN** no merge is sent until the operator resolves it

### Requirement: The command is pinned and uses only the merge identity
The system SHALL send `gh pr merge <n> --squash --match-head-commit <sha>` for the bound repository, with no bypass or auto-merge flag, using only the token stored for the merge identity.

#### Scenario: No separate identity
- **WHEN** the merge identity directory is missing, shared with the controller, inside the checkout or holds no token
- **THEN** nothing is sent
