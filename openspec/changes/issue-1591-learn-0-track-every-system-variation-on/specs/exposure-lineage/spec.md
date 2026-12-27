# Spec Delta: Exposure Lineage

## ADDED Requirements

### Requirement: Exact attempt correlation
The system SHALL correlate exposure evidence only with existing terminal and checker_result attempt records sharing the same node and attempt identity within the owning run. It SHALL preserve the distinction between terminal evidence and checker verification.

#### Scenario: Complete attempt evidence
- **WHEN** an exposure, terminal record and checker_result record share a run, node and attempt identity
- **THEN** the records are correlatable to that exact attempt while retaining their separate evidence types

#### Scenario: Multiple attempts for one node
- **WHEN** a node has multiple attempts with different variations and outcomes
- **THEN** each exposure correlates only with terminal and checker_result records for its own attempt

#### Scenario: Identical attempt identifiers in different runs
- **WHEN** separate runs contain the same node and attempt identifiers
- **THEN** correlation does not associate evidence across runs

#### Scenario: Other event types share attempt identity
- **WHEN** unrelated event types carry the same node and attempt identifiers as an exposure
- **THEN** those events are not treated as terminal or checker_result outcome evidence

### Requirement: Preservation of incomplete evidence
The system SHALL preserve legacy rows, missing lineage, unmatched exposures and unmatched outcomes without inventing evidence or rewriting history. An exposure alone SHALL NOT establish provider receipt, execution, spend, success or checker verification.

#### Scenario: Exposure without a terminal record
- **WHEN** an exposure exists but no matching terminal evidence is available
- **THEN** the exposure remains unmatched and no terminal outcome, provider receipt or spend is inferred

#### Scenario: Terminal evidence without checker evidence
- **WHEN** an exposure has a matching terminal record but no matching checker_result record
- **THEN** terminal evidence remains available and checker verification remains absent

#### Scenario: Historical attempt without exposure
- **WHEN** an existing attempt row predates exposure recording or lacks exposure lineage
- **THEN** the row remains available without a fabricated exposure, variation identity or outcome

#### Scenario: Partially recorded attempt identity
- **WHEN** evidence lacks the identity required for an exact attempt match
- **THEN** the evidence remains unjoined rather than being matched by node alone or by a neighboring attempt

### Requirement: Node profile lineage
The system SHALL populate profile_digest on new attempt rows from the node profile identity when available. It SHALL preserve missing profile lineage when unavailable and SHALL NOT substitute variant_digest or rewrite historical rows.

#### Scenario: Known node profile identity
- **WHEN** a new attempt row is created for a node with an available profile identity
- **THEN** profile_digest is populated from that node profile identity using the established profile identity convention

#### Scenario: Missing node profile identity
- **WHEN** a new attempt row is created without an available node profile identity
- **THEN** profile lineage remains missing and is not inferred from variation, route or revision metadata

#### Scenario: Legacy profile lineage
- **WHEN** a historical row lacks profile_digest
- **THEN** reading or correlating that row does not modify it or invent a profile identity

### Requirement: Recording-only behavior
The system SHALL keep exposure recording and lineage observational with respect to selection, billing, retry policy, review, merge and the per-node outcome schema. It SHALL NOT introduce a comparison command or automatic policy changes in this slice.

#### Scenario: Successfully recorded attempt
- **WHEN** a permitted attempt has confirmed exposure persistence and proceeds through normal orchestration
- **THEN** existing orchestration decisions and per-node outcome semantics remain unchanged by the variation evidence

#### Scenario: Accumulated variation evidence
- **WHEN** multiple attempts have recorded different variations and verified outcomes
- **THEN** their evidence remains available for later analysis without automatically changing policy or exposing a new comparison command

### Requirement: Live evidence agreement
Before closeout, the implementation SHALL demonstrate agreement between durable exposure events and existing attempt ledger evidence from a real orchestrate run. The demonstration SHALL distinguish exact matches from legitimate missing or unmatched evidence.

#### Scenario: Real orchestration reconciliation
- **WHEN** exposure events and attempt ledger evidence from a real orchestrate run are reconciled
- **THEN** matching run, node and attempt identities agree across the evidence sources, available profile lineage is consistent, and unmatched evidence is accounted for without fabricated outcomes