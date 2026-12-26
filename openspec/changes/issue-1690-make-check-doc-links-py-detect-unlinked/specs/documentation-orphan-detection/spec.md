# Spec Delta: Documentation Orphan Detection

## ADDED Requirements

### Requirement: Active documentation inventory
The checker SHALL consider tracked Markdown and MDX documents as orphan candidates unless excluded by the applicable eligibility policy. The policy SHALL exclude declared roots, generated documentation, and ADR, proof, archive, and specification history.

#### Scenario: Active document without inbound links
- **WHEN** an eligible tracked Markdown document has no valid inbound link from another document
- **THEN** the checker reports it as orphaned.

#### Scenario: Eligible MDX document
- **WHEN** an eligible tracked MDX document has no qualifying inbound link
- **THEN** the checker reports it as orphaned.

#### Scenario: Exempt documentation
- **WHEN** documents classified as declared roots, generated documentation, or ADR, proof, archive, or specification history have no inbound links
- **THEN** none of those documents is reported as orphaned.

#### Scenario: Undeclared entry document
- **WHEN** a document resembles an entry point but is not exempt under the applicable policy and has no qualifying inbound link
- **THEN** the checker reports it as orphaned.

### Requirement: Qualifying inbound links
The checker SHALL count only valid local Markdown links supplied by a different tracked document, using normalized source and destination identities and existing local target and anchor validation. Documents exempt from orphan reporting SHALL remain eligible link sources.

#### Scenario: Repeated self-links
- **WHEN** a document contains one or many links to itself and no qualifying link from another document
- **THEN** the document remains orphaned.

#### Scenario: Self-heading links
- **WHEN** a document links to its own headings through fragments or equivalent normalized document references and has no qualifying external inbound edge
- **THEN** the document remains orphaned.

#### Scenario: Valid cross-document link
- **WHEN** another tracked document links to an eligible document through a valid relative or repository-root-relative reference
- **THEN** the destination is not orphaned.

#### Scenario: Valid heading link from another document
- **WHEN** another document links to an existing heading in the destination document
- **THEN** the destination is not orphaned.

#### Scenario: Invalid heading link
- **WHEN** the only reference from another document targets a nonexistent heading
- **THEN** the destination remains orphaned and the invalid reference remains subject to broken-link validation.

#### Scenario: Link inside a fenced example
- **WHEN** the only apparent inbound reference occurs inside a fenced example ignored by the existing checker
- **THEN** the destination remains orphaned.

#### Scenario: Exempt source document
- **WHEN** a declared root or another exempt tracked document supplies a valid link to an active document
- **THEN** the active destination is not orphaned.

### Requirement: Backward-compatible reporting
The checker SHALL provide explicit orphan reporting without changing ordinary broken-link validation, default tracked document discovery, explicit input selection, or prefix exclusions. Successful report-only execution SHALL list orphans deterministically without treating inherited or unclassified orphan findings as regression failures.

#### Scenario: Ordinary clean link check
- **WHEN** the existing checker runs without orphan reporting and all checked links are valid
- **THEN** it exits zero even if active documents are orphaned.

#### Scenario: Ordinary broken-link check
- **WHEN** ordinary validation encounters a broken local link
- **THEN** it reports the source document, line, and target and exits one.

#### Scenario: Existing input selection
- **WHEN** ordinary validation receives explicit inputs or prefix exclusions
- **THEN** it retains the existing selection semantics.

#### Scenario: Orphan inventory
- **WHEN** report-only scanning completes successfully with multiple orphaned documents
- **THEN** it lists those documents in stable identity order without failing solely because orphan findings exist.