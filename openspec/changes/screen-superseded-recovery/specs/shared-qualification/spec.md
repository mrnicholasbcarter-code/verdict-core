# Spec Delta

## ADDED Requirements

### Requirement: A superseded screen probe still moves the recovery streak

The screen SHALL check for supersession only for a completed, trusted agentic result eligible for recording. Incomplete probes, cached or wrong-model turns and rate limits SHALL retain their existing outcomes and SHALL NOT advance recovery.

When the stored entry for the route is strictly newer than such a probe's start, the screen SHALL report `skipped_newer_evidence`, SHALL leave the stored entry's proof and health fields unchanged, and SHALL apply only the recovery transition used by the prove-at-rest agentic phase for an older result. A pass counts while recovering only if the probe started strictly after the recorded failure time. The second qualifying pass clears recovery. A counted failure starts or restarts recovery with a failure time that only moves forward.

For a recordable result tied with a negative entry at the probe's start, the screen SHALL report `skipped_newer_evidence` and SHALL write nothing. The superseded probe SHALL NOT be counted in cycle stats, the auth-failure buffer, pool half-open revocation or the dispatch observation.

#### Scenario: An untrusted turn is not a superseded pass

- **GIVEN** another writer saved a newer entry for a recovering route during a screen probe
- **WHEN** the conversation finishes with a cached or wrong-model turn
- **THEN** the screen reports the untrusted outcome rather than `skipped_newer_evidence`
- **AND** the stored entry, including its recovery fields, is unchanged

#### Scenario: Superseded pass counts toward recovery

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer saved a newer non-failure entry at 10:01 with recovery still active and the streak at 0
- **WHEN** the trusted probe passes and reaches the record callback
- **THEN** the screen reports `skipped_newer_evidence`
- **AND** the streak is 1 and the route is still recovering
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: A superseded second pass completes recovery

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer saved a qualifying agentic pass at 10:01, leaving the route recovering with a streak of 1
- **WHEN** the trusted screen probe passes and reaches the record callback
- **THEN** the screen reports `skipped_newer_evidence`
- **AND** recovery is cleared, the streak is 0 and the failure time and source are cleared
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: A newer counted failure wins

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer recorded a counted agentic failure for the route at 10:01 while the probe ran
- **WHEN** the probe passes
- **THEN** the streak is 0 and the failure time is 10:01
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: Superseded failure restarts recovery

- **GIVEN** a route recovering from a failure at 09:00
- **AND** a screen probe that started at 10:00
- **AND** another writer saved a newer agentic pass for the route at 10:01 while the probe ran
- **WHEN** the probe records a counted failure
- **THEN** the route is recovering with a streak of 0, a failure time of 10:00 and the source `agentic_probe`
- **AND** the stored entry's proof and health fields equal the newer write

#### Scenario: A tie with a negative entry writes nothing

- **GIVEN** a screen probe that started at 10:00
- **AND** another writer saved a negative entry for the route at exactly 10:00 while the probe ran
- **WHEN** the trusted probe reaches the record callback with a recordable result
- **THEN** the screen reports `skipped_newer_evidence` and the stored entry is unchanged
