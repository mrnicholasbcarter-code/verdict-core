# Spec Delta: Documentation Orphan Regression

## ADDED Requirements

### Requirement: Pull request comparison baseline
The comparison SHALL use the merge base of the actual pull request head and target branch revisions as its baseline and the actual pull request head as its candidate revision. CI SHALL obtain sufficient history to resolve both revisions and their common ancestor.

#### Scenario: Diverged target branch
- **WHEN** the target branch has advanced since the pull request branch diverged
- **THEN** the checker compares the pull request head with their merge base rather than the current target tip.

#### Scenario: Synthetic merge checkout
- **WHEN** CI initially checks out a synthetic merge revision
- **THEN** comparison still uses the actual pull request head and its merge base with the target branch.

### Requirement: Revision-specific eligibility
The checker SHALL apply the same classification algorithm to both complete revision snapshots while resolving root declarations, generated documentation rules, and ADR, proof, archive, and specification history classifications from each revision's own tracked policy data and metadata. Revisions predating the policy declaration mechanism SHALL use documented built-in compatibility rules established from the pre-change repository conventions; present but invalid policy data SHALL cause an execution error.

#### Scenario: Different declarations across revisions
- **WHEN** a root declaration exists in the baseline but is removed at the head
- **THEN** the document is exempt in the baseline and evaluated for active eligibility at the head.

#### Scenario: Newly exempt document
- **WHEN** an active baseline orphan becomes generated documentation or otherwise exempt under the head revision's policy
- **THEN** it is absent from the head orphan findings.

#### Scenario: History classification changes
- **WHEN** a document previously classified as ADR, proof, archive, or specification history becomes active under the head revision's policy and lacks a qualifying inbound link
- **THEN** it is reported as newly orphaned.

#### Scenario: Baseline predates declaration mechanism
- **WHEN** the baseline predates policy declarations and the head introduces declarations equivalent to the documented compatibility rules
- **THEN** unchanged documents receive equivalent eligibility classifications without artificial regressions.

#### Scenario: Malformed policy declaration
- **WHEN** either snapshot contains malformed or unsupported policy data or unreadable required classification metadata
- **THEN** comparison reports an execution error and does not substitute compatibility rules or a clean result.

### Requirement: Orphan set comparison
The checker SHALL classify normalized document identities in the head orphan set but not the baseline orphan set as newly orphaned and identities in both sets as existing orphans. It SHALL report these categories separately in deterministic order.

#### Scenario: Pre-existing orphan
- **WHEN** the same active document is orphaned in both revisions
- **THEN** it is reported as an existing orphan and does not fail the orphan finding gate.

#### Scenario: Newly added unlinked document
- **WHEN** the head introduces an active document without a qualifying inbound link
- **THEN** it is reported as newly orphaned and fails the orphan finding gate.

#### Scenario: Last inbound link removed
- **WHEN** an active document loses its last qualifying inbound link between the baseline and head
- **THEN** it is reported as newly orphaned and fails the orphan finding gate.

#### Scenario: Existing orphan receives a link
- **WHEN** a baseline orphan gains a valid inbound link from another document at the head
- **THEN** it is absent from both head orphan categories.

#### Scenario: Document removed
- **WHEN** a baseline orphan is deleted before the head revision
- **THEN** it is absent from the head orphan findings.

#### Scenario: Orphan renamed
- **WHEN** an orphaned document is renamed to a new normalized identity and remains unlinked at the head
- **THEN** its new identity is classified as newly orphaned.

### Requirement: Comparison execution integrity
The checker SHALL require complete successful scans of both snapshots and SHALL distinguish execution errors from orphan regressions using explicit diagnostics and a distinct nonzero status. It SHALL NOT interpret missing, failed, or partial scans as empty orphan sets.

#### Scenario: Missing merge base
- **WHEN** the required revisions or their merge base cannot be resolved
- **THEN** comparison fails with an execution error rather than reporting a clean comparison.

#### Scenario: Failed snapshot scan
- **WHEN** either revision cannot be read or completely scanned
- **THEN** comparison fails with an execution error identifying the affected revision.

#### Scenario: Partial comparison requested
- **WHEN** input selection would omit part of a required tracked document inventory
- **THEN** comparison rejects the incomplete selection with an execution error.

### Requirement: Independent CI enforcement
After successful execution, the orphan comparison SHALL exit zero when there are no newly orphaned active documents and exit one when any exist. CI SHALL preserve independent repository-wide broken-link validation and its existing failure behavior.

#### Scenario: Existing orphan debt only
- **WHEN** comparison succeeds with only existing orphans and ordinary link validation passes
- **THEN** both checks pass.

#### Scenario: Independent broken-link failure
- **WHEN** comparison succeeds without new orphans but ordinary validation finds a broken link
- **THEN** the orphan comparison passes and ordinary broken-link validation fails independently.

#### Scenario: Both finding types present
- **WHEN** the head contains newly orphaned active documents and broken links
- **THEN** both checks report their respective findings and fail independently.

#### Scenario: Comparison execution failure
- **WHEN** orphan comparison cannot complete but ordinary link validation passes
- **THEN** CI fails because comparison execution failed, without classifying the error as an orphan regression.