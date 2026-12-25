# Spec Delta: Story lifecycle research basis

## ADDED Requirements

### Requirement: Research basis capture is idempotent and stage-bounded

The lifecycle SHALL capture the repository's current HEAD as a `research_basis` only when no research basis is already recorded and no transition to `SPECIFY` has occurred. If a basis is already recorded, `ResearchBasis.record()` SHALL return its original `base_revision` without reading the repository or appending another ledger entry, even when the ledger contains a later transition to `SPECIFY`. If no basis is recorded and a transition to `SPECIFY` exists, it SHALL raise `research_basis_too_late` and SHALL NOT append an entry.

#### Scenario: Re-entry reuses a recorded basis after SPECIFY
- **WHEN** the ledger contains a recorded research basis followed by a transition to SPECIFY
- **THEN** recording the basis returns the original revision and leaves the ledger unchanged

#### Scenario: First-time capture after SPECIFY is refused
- **WHEN** the ledger contains a transition to SPECIFY and no research basis
- **THEN** recording the basis raises `research_basis_too_late` and adds no research-basis entry
