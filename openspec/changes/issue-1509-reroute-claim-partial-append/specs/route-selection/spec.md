# Spec Delta

## ADDED Requirements

### Requirement: Reroute reservation state is validated from complete events

While holding the exclusive claim for the extra worker-reroute confirmation batch, the controller SHALL validate every complete event in the run's log with the existing complete-event reader, without a second parser. It SHALL ignore only an unterminated final line during that read. A concurrent append that finishes before the reservation is written SHALL NOT by itself make the reservation unavailable. An earlier complete batch event SHALL prevent a second reservation.

Before authorizing any send, the controller SHALL require a successful durable append through the run's shared writer and re-read the same log under the claim. The only `reroute_confirmations` controller event SHALL be a new, complete `RESERVED` after the previously validated prefix, matching this node, counts and limits. A corrupt complete line on either read, a failed append or re-read, or missing, mismatched or duplicate evidence SHALL yield `reservation_unavailable`, release only the claimant's own claim and authorize no send.

All threads appending to the run log SHALL share one writable `EventLog` instance. Only contention for the exclusive claim or a prior recorded batch SHALL yield `reservation_spent`. A read-only log SHALL reject `emit` without changing the log or its sequence counter.

#### Scenario: An audit or verification error resembles contention

- **GIVEN** this attempt acquired the exclusive claim and found no prior batch
- **WHEN** the audit append or the post-append read raises `FileExistsError`
- **THEN** the result is `reservation_unavailable`, only this attempt's claim is released and nothing is sent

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

#### Scenario: The sink returns without persisting the reservation

- **GIVEN** the run log has no prior batch, with or without an abandoned final fragment
- **WHEN** the sink reports success but leaves the run log unchanged
- **THEN** the result is `reservation_unavailable`, the claimant releases its claim and nothing is sent

#### Scenario: The appended evidence does not identify exactly this batch

- **WHEN** the append records the wrong node, state, counts or limits, or records the reservation twice
- **THEN** the result is `reservation_unavailable`, the claimant releases its claim and nothing is sent

#### Scenario: An unrelated append follows the reservation

- **GIVEN** the shared writer durably recorded exactly one matching reservation
- **WHEN** another thread appends an unrelated event or starts an unfinished line before the re-read
- **THEN** the complete reservation still authorizes the batch

#### Scenario: A complete reservation is visible but fsync failed

- **WHEN** the shared writer flushes the complete reservation line and fsync fails
- **THEN** the batch SHALL return `reservation_unavailable`, release its claim and send nothing
- **AND** the writer SHALL refuse all further live appends without reusing the sequence until normal recovery
- **AND** a complete reservation retained on recovery SHALL prevent another batch

#### Scenario: An ordinary append cannot hide a failed write

- **GIVEN** an abandoned fragment consisting of whitespace without a newline
- **WHEN** an unrelated event is emitted between the first complete-event read and the reservation append
- **THEN** both appends SHALL refuse the unterminated boundary under the shared writer lock, leaving bytes and sequence unchanged
- **AND** the batch releases its own claim, reports `reservation_unavailable` and sends nothing

#### Scenario: A line that will never finish

- **WHEN** an unterminated fragment, even whitespace alone, remains when the shared writer holds the append lock
- **THEN** the writer SHALL refuse the reservation append without changing the log, the claim is released, the result is `reservation_unavailable` and nothing is sent
