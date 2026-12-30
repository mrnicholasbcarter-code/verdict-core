# Spec Delta

## ADDED Requirements

### Requirement: Provider failures while drafting use their own counters
The system SHALL bind each new story with 5 infrastructure failures and 3 malformed replies. When a SPECIFY attempt fails only because of such failures, the system SHALL return its design attempt and charge the matching counter in one ledger entry, then try again while the counter lasts.

#### Scenario: Rate limit or timeout
- **WHEN** a drafting call fails with HTTP 429 or times out, and no real defect was found in that attempt
- **THEN** the infrastructure counter is charged, the design attempt is returned and the story stays in SPECIFY

#### Scenario: Truncated or malformed reply
- **WHEN** the attempt ends on a truncated reply or one that is not valid JSON
- **THEN** the malformed counter is charged instead

#### Scenario: Valid negative review
- **WHEN** a reviewer returns a valid verdict with findings
- **THEN** the design attempt stays charged and the story is blocked

#### Scenario: Denied or unknown failure
- **WHEN** a call fails with HTTP 401, 402 or 403, or with a failure that has no known class
- **THEN** the design attempt stays charged and nothing is retried

### Requirement: Recovery is bounded and survives a crash
The system SHALL stop the story when a counter is used up, and SHALL NOT refund one dispatch twice. Draft calls, drafting time and the story deadline SHALL still count for returned attempts.

#### Scenario: Crash before the charge is moved
- **WHEN** the process dies after the failure and before the ledger entry
- **THEN** the original design attempt stays charged

#### Scenario: Crash after the last charge is moved
- **WHEN** the process dies after a counter was used up and before the story was blocked
- **THEN** the next run blocks the story without another model call

#### Scenario: Story bound before this change
- **WHEN** a story without these counters meets a provider failure
- **THEN** it keeps the original debit and blocks
