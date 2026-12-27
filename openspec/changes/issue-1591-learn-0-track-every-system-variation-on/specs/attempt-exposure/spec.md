# Spec Delta: Attempt Exposure

## ADDED Requirements

### Requirement: Permitted dispatch boundary
The orchestrator SHALL durably record exactly one exposure per run, node and attempt after successful local input, dispatch-origin and permit checks, immediately before the worker call. A failed or denied check SHALL prevent both exposure recording and worker invocation.

#### Scenario: Permitted worker attempt
- **WHEN** all required checks succeed and the effective worker-call configuration is ready
- **THEN** the orchestrator confirms one durable exposure for the attempt immediately before invoking the worker

#### Scenario: Denied dispatch
- **WHEN** dispatch-origin or permit checks reject a request
- **THEN** the orchestrator records no exposure and does not invoke the worker

#### Scenario: Invalid local input
- **WHEN** local input validation fails, including rejection of prohibited input
- **THEN** the orchestrator stops without recording exposure or invoking the worker and does not represent the rejection as unknown metadata

### Requirement: Durable and unambiguous persistence
The orchestrator SHALL require confirmed durable persistence before sending and SHALL stop before sending on a failed, interrupted or indeterminate append. It SHALL prevent duplicate exposure commits for the same attempt and SHALL NOT blindly repeat an uncertain append.

#### Scenario: Definite append failure
- **WHEN** the exposure append returns a definite failure
- **THEN** the worker is not invoked and the failed append does not authorize dispatch

#### Scenario: Indeterminate append result
- **WHEN** the persistence operation cannot establish whether exposure was committed
- **THEN** dispatch stops without a worker call or a blind second append

#### Scenario: Interrupted after commit
- **WHEN** execution is interrupted after durable exposure commit but before the worker call
- **THEN** the committed exposure is retained without asserting that dispatch occurred or creating a duplicate exposure during recovery

#### Scenario: Concurrent attempt re-entry
- **WHEN** multiple dispatch paths contend for the same run, node and attempt identity
- **THEN** at most one exposure is committed and an existing exposure does not authorize a duplicate worker invocation

### Requirement: Effective variation snapshot
The exposure SHALL contain a variant_set representing the actual route, capability tier, policy, context strategy, byte budget, declared prompt identity, repository gates, verification command identity and executor/tool identities selected for the attempt. Genuinely unavailable metadata on an otherwise valid permitted attempt SHALL be represented by `unknown`.

#### Scenario: Effective settings differ from proposed settings
- **WHEN** the permitted dispatch uses settings different from the initial selection
- **THEN** variant_set describes the effective settings prepared for the worker call

#### Scenario: Optional identity unavailable
- **WHEN** an otherwise valid permitted dispatch lacks an available declared prompt identity
- **THEN** the corresponding identity is recorded as `unknown` without extracting content from the prompt

#### Scenario: Retry uses another route
- **WHEN** a permitted retry has a new attempt identity and a different effective route
- **THEN** the retry receives its own exposure containing the new route while the earlier exposure remains unchanged

### Requirement: Privacy-safe exposure
The exposure SHALL contain only allowlisted privacy-safe identifiers, digests and required configuration values, never prompts, code, file contents, credentials or gate output. If safe exposure construction fails, the orchestrator SHALL stop before persistence and dispatch rather than treating a validation failure as unavailable metadata.

#### Scenario: Sensitive source material is present in valid dispatch context
- **WHEN** a permitted dispatch uses prompts, repository contents, credentials or gate output as part of its normal operation
- **THEN** none of that material appears in the serialized exposure and only approved identities or digests represent the associated variation

#### Scenario: Unsafe exposure construction
- **WHEN** the exposure builder cannot produce a valid privacy-safe record
- **THEN** the orchestrator does not append the unsafe record or invoke the worker

### Requirement: Deterministic variant digest
The system SHALL compute variant_digest as `sha256:` followed by the lowercase SHA-256 hexadecimal digest of variant_set encoded as UTF-8 compact JSON with recursively sorted object keys and unescaped Unicode. The digest SHALL reflect effective variation changes independently of attempt identity and outcome metadata.

#### Scenario: Equivalent variation serialization
- **WHEN** equivalent variant_set objects contain nested objects, Unicode identifiers and different object-key insertion orders
- **THEN** they produce the same canonical bytes and variant_digest

#### Scenario: Changed policy
- **WHEN** two attempts differ in their effective policy identity
- **THEN** their variant_set values and variant_digest values distinguish the policy change

#### Scenario: Rerouted worker attempt
- **WHEN** two attempts differ in their effective route identity
- **THEN** their variant_set values and variant_digest values distinguish the rerouting

#### Scenario: Unchanged variation on retry
- **WHEN** a retry changes only attempt identity while all variant_set values remain identical
- **THEN** the retry has a separate exposure with the same variant_digest

### Requirement: Independent revision and experiment provenance
The exposure SHALL record the running Verdict revision separately from work_base, using `unknown` independently for each absent revision. Experiment and arm SHALL remain null.

#### Scenario: Different runtime and dispatch revisions
- **WHEN** the running Verdict revision differs from the dispatch base
- **THEN** the exposure preserves both distinct revision values and records null experiment and arm

#### Scenario: Missing runtime revision
- **WHEN** the dispatch base is known but the running Verdict revision is absent
- **THEN** work_base retains the dispatch base and the running Verdict revision is `unknown`

#### Scenario: Missing dispatch base
- **WHEN** the running Verdict revision is known but the dispatch base is absent
- **THEN** the running Verdict revision retains its value and work_base is `unknown`