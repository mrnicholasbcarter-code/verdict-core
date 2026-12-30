# Spec Delta: context providers

## ADDED Requirements

### Requirement: Verdict SHALL retrieve context through the providers stack

The providers package SHALL expose docs, ADR, Hindsight, code intelligence and
research providers. Each provider SHALL return cited hits tagged with
`source_sha`, or a named omission.

#### Scenario: Local providers return tagged hits

- **GIVEN** a repository with docs, an ADR and an owned Python symbol
- **WHEN** `collect_provider_units` runs
- **THEN** the compiled units include docs, ADR and code hits
- **AND** every hit carries the observed `source_sha`

### Requirement: Live Hindsight SHALL redact before egress and fail open

Hindsight SHALL support local, GCP and Cloudflare backends. The query SHALL be
redacted before the HTTP body is sent. A timeout or transport error SHALL
produce a named omission and SHALL NOT raise to the worker.

#### Scenario: Secret query is redacted

- **GIVEN** a Hindsight query containing a credential-shaped assignment
- **WHEN** the provider sends the recall request
- **THEN** the egress body does not contain the raw secret

#### Scenario: Timeout fails open

- **GIVEN** a Hindsight transport that times out
- **WHEN** `retrieve` is called
- **THEN** the outcome is `hindsight:timeout`
- **AND** no exception reaches the caller

### Requirement: Disclosure SHALL stay inside the worker token budget

Provider hits SHALL be disclosed at L0, then upgraded to L1 and L2 only while
the remaining token budget allows.

#### Scenario: Tight budget keeps L0

- **GIVEN** two hits whose L2 bodies exceed the budget
- **WHEN** `disclose_hits` runs with a tight budget
- **THEN** at least one hit remains at L0
- **AND** every disclosed body is tagged with `source_sha`

### Requirement: ResearchBasis SHALL compile and record node packs

`ResearchBasis.node_pack()` SHALL compile provider units for a node.
`ResearchBasis.record_context_consumption()` SHALL append a `context_consumed`
receipt bound to the pack digest.

#### Scenario: Node pack consumption is recorded

- **GIVEN** a compiled node pack
- **WHEN** consumption is recorded for the worker role
- **THEN** the ledger contains `context_consumed` with that pack digest
