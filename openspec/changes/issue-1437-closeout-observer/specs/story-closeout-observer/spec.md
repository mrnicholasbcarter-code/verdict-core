# Spec Delta

# Story closeout observer

## Purpose

Allow lifecycle stories to reach DONE only when accepted DoD evidence in clean installed main passes the existing non-draft checker, without mutating the closeout cycle ledger.

## ADDED Requirements

### Requirement: CLOSEOUT verifies the declaration and installed identity

The production CLOSEOUT stage MUST match the delivered PR to a closeout declaration and establish installed-main identity before observing evidence. An identity refusal MUST leave the lifecycle in CLOSEOUT and MUST prevent the evidence checker from spawning.

#### Scenario: Installed-main identity is refused

- **WHEN** installed main is dirty, outside the acceptance unit's configured root, or otherwise refused
- **THEN** the stage remains in CLOSEOUT and does not spawn `check_dod`

### Requirement: CLOSEOUT validates accepted evidence

The production stage MUST check `docs/proof/dod/<story>.json` using the existing non-draft `check_dod` process boundary. It MUST emit `CLOSEOUT_PASSED` evidence only when the checker exits zero without spawn failure.

#### Scenario: Accepted evidence reaches DONE

- **WHEN** a declaration matches the delivered PR, identity is established, and non-draft `check_dod` exits zero for accepted evidence
- **THEN** the stage emits `status=passed`, an existing absolute evidence path, and `dod_check=true`, allowing the existing machine guard to transition to DONE

#### Scenario: Missing, draft, or invalid evidence is rejected

- **WHEN** evidence is absent, draft or invalid evidence fails non-draft `check_dod`, or the checker cannot complete successfully
- **THEN** the stage remains in CLOSEOUT and does not emit `CLOSEOUT_PASSED`

### Requirement: CLOSEOUT observation does not mutate cycle state

The production observer MUST NOT run a closeout cycle or write to its ledger. The injected closeout-reader seam and existing needs-person blocking behavior MUST remain compatible.

#### Scenario: Observation does not mutate closeout state

- **WHEN** the production observer inspects a matching declaration and evidence
- **THEN** it does not run a closeout cycle or alter any closeout ledger file
