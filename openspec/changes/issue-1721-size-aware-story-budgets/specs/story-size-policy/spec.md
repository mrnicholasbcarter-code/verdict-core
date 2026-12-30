# Spec Delta

## ADDED Requirements

### Requirement: A new story's limits come from its verified size
The system SHALL bind a new story with draft revisions and execution attempts of 3 and 8 for `size:XS`, 5 and 15 for `size:S`, 8 and 25 for `size:M`, 12 and 40 for `size:L`, and 5 and 25 when unlabelled. It SHALL also bind 10 design attempts, 24 draft calls, 2 hours of drafting and a 48-hour deadline. The repair limit SHALL stay at 2.

#### Scenario: Labelled story
- **WHEN** a story whose verified labels include `size:L` is bound
- **THEN** its ledger records 12 revisions and 40 execution attempts

#### Scenario: Size that cannot be used
- **WHEN** the labels include `size:XL`, more than one size, or an unknown size
- **THEN** the story is refused with `needs_splitting` or `ambiguous_size`, and no ledger, binding or run is created

### Requirement: Limits are fixed at binding
The system SHALL read a bound story's limits only from its ledger. New defaults, changed labels and caller overrides SHALL NOT change them.

#### Scenario: Story bound before this change
- **WHEN** an earlier story resumes
- **THEN** its ledger prefix, ceilings, deadline and draft limits are unchanged

### Requirement: Draft calls and time are bounded for the whole story
The system SHALL save each draft call before sending it, and SHALL count calls and drafting time across all attempts of a story. Exhaustion SHALL stop drafting without a model call.

#### Scenario: Attempt returned without charge
- **WHEN** an attempt that made calls is not charged
- **THEN** its calls and time still count

#### Scenario: Crash during a draft call
- **WHEN** the process dies after a call was saved
- **THEN** the next attempt counts that call and the longest time it could have taken
