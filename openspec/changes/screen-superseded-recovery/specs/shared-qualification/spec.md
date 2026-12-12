# Spec Delta

## ADDED Requirements

### Requirement: A superseded screen probe still moves the recovery streak

When the identify screen's agentic probe finishes and the stored entry for the route is strictly newer than the probe's start, the screen SHALL report `skipped_newer_evidence`, SHALL leave the stored entry's proof and health fields unchanged, and SHALL apply the probe's recovery transition exactly as the prove-at-rest agentic phase applies an older result: a pass counts only when the probe started after the recorded failure time, and a counted failure starts or restarts recovery with a failure time that only moves forward. When the stored entry's time equals the probe's start and its state is negative, the screen SHALL write nothing. The superseded probe SHALL NOT be counted in cycle stats, the auth-failure buffer, pool half-open revocation or the dispatch observation.

#### Scenario: Superseded pass counts toward recovery

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer saved a newer non-failure entry for the route at 10:01 while the probe ran
- **WHEN** the probe passes
- **THEN** the screen reports `skipped_newer_evidence`
- **AND** the streak is 1 and the route is still recovering
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: A newer counted failure wins

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer recorded a counted agentic failure for the route at 10:01 while the probe ran
- **WHEN** the probe passes
- **THEN** the streak is 0 and the failure time is 10:01
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: Superseded failure restarts recovery

- **GIVEN** a screen probe that started at 10:00
- **AND** another writer saved a newer agentic pass for the route at 10:01 while the probe ran
- **WHEN** the probe records a counted failure
- **THEN** the route is recovering with a streak of 0, a failure time of 10:00 and the source `agentic_probe`
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: A tie with a negative entry writes nothing

- **GIVEN** a screen probe that started at 10:00
- **AND** another writer saved a negative entry for the route at exactly 10:00 while the probe ran
- **WHEN** the probe finishes
- **THEN** the screen reports `skipped_newer_evidence` and the stored entry is unchanged
