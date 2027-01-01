# Spec Delta: Planner signal hints

## ADDED Requirements

### Requirement: Advisory hint rendering
The system SHALL render the existing decomposability and ambiguity values into one fixed advisory planner hint when the mode is ADVISORY and both values are usable. The hint SHALL state that the goal, planner rules and validator take precedence.

#### Scenario: Both signals are usable
- **WHEN** ADVISORY mode supplies finite, non-boolean numeric values for both contract-defined signals
- **THEN** the planner prompt contains one hint with both values formatted to three significant digits

#### Scenario: Planning prompt is rebuilt
- **WHEN** an existing planner repair round rebuilds the base prompt
- **THEN** it reuses the same hint text without changing the repair-round limit

### Requirement: Safe omission
The system SHALL omit the entire hint when it is inactive, incomplete, invalid or larger than 512 UTF-8 bytes. Omission SHALL preserve the exact no-hint planner prompt and SHALL NOT block planning.

#### Scenario: Shadow or unknown mode
- **WHEN** the mode is SHADOW or is not recognised as ADVISORY
- **THEN** the planner prompt is byte-identical to the no-hint prompt

#### Scenario: Signal is unusable
- **WHEN** either value is missing, boolean, non-numeric or non-finite
- **THEN** no partial hint is added and planning continues with the no-hint prompt

#### Scenario: Hint exceeds its limit
- **WHEN** the rendered hint exceeds 512 UTF-8 bytes
- **THEN** the whole hint is omitted rather than truncated

### Requirement: Zero additional calls
The system SHALL build hints only from the decision-signal result already obtained for the run. Hint rendering SHALL NOT initiate a model, gateway or network call.

#### Scenario: Hinted planning call count
- **WHEN** hinted and unhinted planning are tested with the same planner responses
- **THEN** the number of calls to each signal and planner transport is equal

#### Scenario: Existing result is absent
- **WHEN** no decision-signal result is available at prompt assembly
- **THEN** the hint is omitted and no signal request is made

### Requirement: Advisory and data boundaries
The system SHALL limit variable hint content to the two validated numeric values. Hints SHALL NOT change route candidates, plan validation, review gates or persisted event schemas.

#### Scenario: Provider returns additional text
- **WHEN** a signal response includes prose or other data beyond the two values
- **THEN** none of that additional data appears in the hint

#### Scenario: Hint is active
- **WHEN** planning runs with a hint
- **THEN** candidate membership and order, validation rules, review gates and event shapes match unhinted behaviour

### Requirement: Baseline acceptance
The change SHALL be accepted only when its first-attempt node pass rate is strictly above the recorded M0 baseline under the same metric method. The sample SHALL contain at least as many eligible nodes as M0 and SHALL follow a start rule fixed before results are read.

#### Scenario: Comparable sample exceeds M0
- **WHEN** the predeclared sample is complete and its first-attempt node pass rate is strictly above M0
- **THEN** the baseline criterion passes with the sample, method and exclusions reported

#### Scenario: Baseline or evidence is unavailable
- **WHEN** the M0 record is missing, the methods are not comparable or the sample is incomplete
- **THEN** acceptance remains unproven and the story stays open

#### Scenario: Completed sample does not exceed M0
- **WHEN** the completed sample's rate is equal to or below M0
- **THEN** acceptance fails and the rollback path is followed
