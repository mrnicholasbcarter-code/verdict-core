# Spec Delta: OpenSpec delta heading gate

## ADDED Requirements

### Requirement: Malformed ADDED requirement headings fail the gate
The repository OpenSpec gate SHALL fail when an ADDED section in a touched change contains a requirement heading that does not have the form `### Requirement: <name>` with a non-empty name. It SHALL evaluate each heading independently of valid sibling requirements.

#### Scenario: Operation prefix in the heading
- **WHEN** a touched change has the heading `### MODIFIED Requirement: example` under `## ADDED Requirements`
- **THEN** the gate exits with a failure status

#### Scenario: Malformed heading beside a valid requirement
- **WHEN** an ADDED section contains one valid requirement with a scenario and one malformed requirement heading
- **THEN** the gate fails and reports the malformed heading

#### Scenario: Corrected heading
- **WHEN** the malformed heading is changed to `### Requirement: example` and the requirement is otherwise valid
- **THEN** the heading check reports no failure for it

#### Scenario: Other malformed forms
- **WHEN** a requirement heading in an ADDED section has the wrong level, wrong letter case, no colon, no space after the hashes, or an empty name
- **THEN** the gate fails and reports that heading

### Requirement: Heading failures are actionable
The gate SHALL report every malformed heading it finds with the spec file, line number, offending heading and expected form.

#### Scenario: Several malformed headings
- **WHEN** the delta specs of a touched change contain more than one malformed ADDED requirement heading
- **THEN** the output identifies each one by file and line, and shows the expected form `### Requirement: <name>`

#### Scenario: Unreadable delta spec
- **WHEN** the gate cannot read or decode a delta spec in a touched change
- **THEN** the gate fails and names the file instead of skipping it

### Requirement: Heading detection respects document structure
The heading check SHALL inspect only ADDED sections and SHALL ignore fenced code blocks and valid scenario headings.

#### Scenario: Fenced example
- **WHEN** a malformed requirement heading appears only inside a fenced code block
- **THEN** the heading check does not report it

#### Scenario: Scenario title mentions a requirement
- **WHEN** an ADDED requirement contains the heading `#### Scenario: Requirement is missing`
- **THEN** the heading check does not report it

#### Scenario: Heading outside the ADDED section
- **WHEN** a requirement heading appears after the next level-two heading that ends the ADDED section
- **THEN** the ADDED heading check does not evaluate it

### Requirement: Existing OpenSpec checks remain in force
The heading check SHALL supplement the strict external CLI check and the vendored validator check. A pass from one check SHALL NOT hide a failure from another.

#### Scenario: Vendored validator fails with valid headings
- **WHEN** all ADDED headings are well formed but the vendored validator rejects a touched change
- **THEN** the repository gate still fails and reports the vendored validator result

#### Scenario: Strict CLI validation remains separate
- **WHEN** CI validates a pull request
- **THEN** the strict external CLI check and the repository gate both run as separate checks
