# Spec Delta: Story lifecycle

## ADDED Requirements

### Requirement: Explicit clearance may authorize one pre-worker replan

`verdict story clear-block N --replan --reason REASON` SHALL require a nonblank reason, a BLOCKED story from EXECUTE, the exclusive current lease, and verified pre-dispatch-only history. Clearance SHALL record an authorization bound to the exact run, intake decision, execution base, approved design and prior graph and evidence digests. It SHALL use the existing BLOCKED to INTAKE transition and start no planner or worker. Without the flag, normal clearance and graph reuse SHALL remain unchanged.

All prior execution attempts SHALL have affirmative terminal pre-worker evidence, including a verified blocked receipt, consistent ledger, graph, event history and pristine worker checkpoint. Absence of dispatch events or a zero counter alone is insufficient. Any dispatch, worker artifact, meaningful node state, outstanding intent, unmatched execution debit, live writer, completion, publication, stale identity, expired deadline, insufficient budget, missing or ambiguous proof SHALL prevent authorization.

#### Scenario: A preflight failure produced a receipt entry
- **WHEN** eligibility failed before dispatch, the exact receipt and event chain verify, all worker checkpoints are pristine and no worker effect occurred
- **THEN** a preflight failure row alone does not prevent explicit clearance and all prior stage spend remains charged

#### Scenario: Conflicting or stale requests
- **WHEN** two writers request clearance or the recorded decision, graph, evidence or approval changes
- **THEN** at most one matching clearance is recorded and no stale authorization permits planning

#### Scenario: A worker may have started
- **WHEN** a dispatch, worker artifact, conflicting outcome or incomplete history makes non-dispatch uncertain
- **THEN** replanning is refused without clearing the block or resetting state

### Requirement: A replacement plan preserves verifiable history under the original run

Normal pinned approval SHALL be rechecked before replacement, without redrafting or repinning. The planner SHALL use the verified design and normal PLAN debit. The controller SHALL preserve the old graph, blocked receipt, checkpoint reference and exact event prefix as independently verifiable evidence. A fenced, durable link SHALL bind the prior and replacement graph digests, run identity and event boundary. An interrupted publication SHALL adopt only a verified matching result and SHALL NOT repeat an uncertain planner invocation.

Only node state and node receipt projections from the current plan generation SHALL apply to new work. The entire event history SHALL remain digest-bound. No replacement may reset global spend, attempts, exclusions, controls, supervisor state, deadlines or limits, create a second run, bypass approval or change normal resume behavior outside this explicit path.

#### Scenario: The replacement changes or reuses node identifiers
- **WHEN** the new graph has different node IDs or reuses a former name for different work
- **THEN** old node failures and checkpoint keys cannot affect the new work, the old receipt still verifies and the next resume restores current state normally

#### Scenario: Publication is interrupted
- **WHEN** the process stops after the fenced invocation marker or during publication
- **THEN** recovery uses a matching durable result at most once or blocks without another planner call

#### Scenario: Historical evidence was altered
- **WHEN** the archived proof, original event prefix or generation link no longer verifies
- **THEN** the replacement cannot authorize execution or a verified completion
