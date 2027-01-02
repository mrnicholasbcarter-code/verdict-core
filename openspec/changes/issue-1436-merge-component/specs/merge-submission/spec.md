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
- **WHEN** another pull request's submitted attempt has not been confirmed merged into `main` by GitHub for its claimed repository, pull request and head, with the landed commit in the history of `main`
- **THEN** no merge is sent until GitHub confirms it or the operator resolves it

#### Scenario: Merge observed
- **WHEN** a merged pull request is observed
- **THEN** it counts as sent by Verdict only with the switch on and a successful claim for that repository, pull request and head

#### Scenario: Switch turned off after the result is checked
- **WHEN** the merge is observed with the switch on and the switch is then turned off
- **THEN** the record keeps the merge as sent by Verdict

#### Scenario: Merge queue enabled or unknown
- **WHEN** the base requires a merge queue or its queue status cannot be established
- **THEN** no merge is sent

### Requirement: The command is pinned and uses only the merge identity
The system SHALL send `gh pr merge <n> --squash --match-head-commit <sha>` for the bound repository, with no bypass or auto-merge flag, using only the token stored for the merge identity.

#### Scenario: No separate identity
- **WHEN** the merge identity directory is missing, shared with the controller, inside a registered worktree, its `hosts.yml` is a link, or it holds no token at submission
- **THEN** nothing is sent
