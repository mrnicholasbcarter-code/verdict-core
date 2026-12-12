# Spec Delta

## ADDED Requirements

### Requirement: Reroute reservation state is validated from complete events

When the controller validates prior reservation state for the extra worker-reroute confirmation batch, it SHALL validate every complete event in the run's event log and SHALL ignore only a last line that another writer of the same run has not yet finished. An unfinished line SHALL NOT make the reservation unavailable. A complete event that cannot be parsed SHALL make prior state unvalidatable, so the reservation SHALL authorize no send. After recording the reservation, the controller SHALL re-validate the log and SHALL authorize no send if that fails, so an unfinished line that no writer will complete cannot authorize a send. Validation SHALL use the existing complete-event reader and SHALL NOT add a second event-log parser.

#### Scenario: Another thread is appending when the batch reserves

- **WHEN** a batch reserves while another thread of the same run has written only part of an event line, and no complete event records an earlier batch
- **THEN** the batch obtains the reservation, and the log shows that thread's event and then the reservation event, each complete

#### Scenario: Concurrent reservations during an append

- **WHEN** several batches of one run reserve at the same time while another thread's append is unfinished
- **THEN** exactly one batch obtains the reservation, the others end with `reservation_spent`, and the log records one reservation event

#### Scenario: A recorded reservation behind an unfinished line

- **WHEN** the run's log already records a reservation as a complete event and its last line is still being written
- **THEN** a new batch ends with `reservation_spent` and sends nothing

#### Scenario: A corrupt complete event

- **WHEN** a complete event line before the last newline cannot be parsed, with or without an unfinished line after it
- **THEN** the reservation is unavailable, the claim is released, the log is unchanged and nothing is sent

#### Scenario: A line that will never finish

- **WHEN** the last line is a fragment left by a failed write and no writer will finish it
- **THEN** the reservation is unavailable, the claim is released and nothing is sent
