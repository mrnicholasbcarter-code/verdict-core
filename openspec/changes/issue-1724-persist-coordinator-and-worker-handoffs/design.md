## Context

The coordinator delegates work to workers and consolidates their results into a parent checkpoint. A process may stop between recording intent, performing an effect and recording its outcome. Session history cannot establish whether that effect occurred or whether the previous worker still has authority.

The durable handoff is the recovery boundary for the Verdict builds Verdict workflow. Its contents must be sufficient for a fresh session to understand the work and determine whether to proceed, reconcile, request review or stop.

## Goals / Non-Goals

Goals:

- Recover coordinator and worker progress without previous model-session history.
- Prevent assignment and dispatch against stale, incomplete, blocked or conflicting state.
- Prevent duplicate effects and reject mutations by superseded workers.
- Preserve independently reviewed results, proof references and blockers in the parent checkpoint.

Non-goals:

- Replace the general scheduler, introduce a new review policy or redesign unrelated workflows.
- Guarantee automatic recovery for external effects that cannot be identified or reconciled safely.
- Treat a model-generated summary as proof of execution or approval.

## Decisions

1. **Use durable, versioned records.** Store a coordinator checkpoint and worker handoffs keyed by stable parent and work identities. Each record has a schema version and monotonically increasing integer revision. Mutations compare the expected revision and increment it atomically on success. Reject unsupported schemas and conflicting writes without partially applying changes.

2. **Persist a self-contained execution context.** Record the objective, rationale, execution location, approved scope and its fingerprint, expected HEAD, execution instructions, completion criteria, dependency identities and required outcomes, evidence references, current phase, owner, ownership generation, operation identities, review state, blockers and next safe action. Include the parent identity and relevant checkpoint revision. Distinguish explicitly empty collections from missing required fields.

   Key each handoff by repository, story content digest, run ID and node ID. Include the issue, target SHA, owned paths, non-goals, prior evidence, decisions, changed paths, verification command and results, residual risks, next command and owner. Record the original limits, spent and remaining budgets, node attempts and deadline. Reconcile these with the existing story ledger before assignment and dispatch; a snapshot never grants new attempts. Store no secrets or private reasoning.

   Use the existing story lease and ledger fence to give one coordinator authority over acceptance, dependencies and integration across all nodes. Check the current fence at each commit or effect, not just at session start. A replaced coordinator cannot act even on a different child.

3. **Validate before assignment and dispatch.** Resolve the current HEAD, approved scope, required evidence, dependencies and ownership from authoritative sources. Every declared dependency must have a verified successful outcome for the required version and valid proof. Missing, unresolved, failed, superseded or unverifiable dependencies block both worker association and dispatch. Repeat validation at dispatch even when assignment succeeded. Bind authorization to the validated versions and reject changes before execution rather than relying on an earlier check.

4. **Acquire ownership atomically.** Use a non-negative integer ownership generation per work item, initially zero with no owner. Each successful acquisition, replacement or revocation increments the generation exactly once without reuse or wraparound. Commit the owner, generation, revision and applicable authorization state together using a serializable transaction or equivalent atomic conditional operation. Validate dependency and context versions within the same consistency boundary as assignment or dispatch authorization. Competing claims cannot both succeed. Generation exhaustion blocks acquisition.

5. **Fence every protected action.** Require the current work identity, owner identity, generation and expected revision for worker mutations and dispatch. Enforce the current generation at the actual effect boundary through a fencing-aware executor or an equivalent serialized authority. A prior authorization alone cannot permit a superseded worker to act. Refuse automatic execution when the effect boundary cannot enforce the required protection.

6. **Record intent before effects.** Allocate a stable operation identity for each logical action and persist its intent before execution. Preserve that identity across coordinator restarts, worker replacement and retries. Execute through an adapter that supports durable deduplication or authoritative reconciliation. Record the outcome and proof against the operation identity. An interrupted action with an unknown outcome remains blocked until reconciliation establishes completion or safe retry; never infer failure from a missing acknowledgment.

7. **Recover by reconciling state.** Load the latest compatible checkpoint and handoffs, validate required context, inspect outstanding operations and reconcile ownership before deriving the next safe action. Resume only validated work. Represent missing context, inconsistent records and ambiguous outcomes as explicit blockers with a recovery action. Persist the recovery decision conditionally so concurrent recovery attempts cannot authorize the same work twice.

8. **Bind independent review to the result.** Record the producer identity, result identity, execution context fingerprint, proof references, reviewer identity and verdict. Require a trusted reviewer distinct from the producer. Verify that the verdict covers the exact result and that the proof is available and applicable. Changed results or invalidated evidence require fresh review before completion.

   Persist each review ID with its reviewer, result digest, context fingerprint, evidence versions and verdict. Replaying the same submission returns the original record without another effect. Conflicting reuse or an unresolved rejection blocks completion. Commit verification only if the coordinator fence, review revision, result digest, context and evidence versions still match atomically. A later rejection invalidates verification and blocks integration until resolved.

9. **Update the parent idempotently.** Apply verified results and outstanding blockers using a stable child-result identity and a conditional parent revision update. Preserve unrelated concurrent changes and avoid duplicate proof entries. Persist the child completion and parent update atomically or use a durable pending-update record that recovery can replay idempotently. Never expose unreviewed work as verified completion.

## Risks / Trade-offs

- Strict validation may delay work when authoritative sources are unavailable. Explicit blockers are preferable to unsafe dispatch.
- Conditional writes and generation checks require contention handling. Reload and revalidate after conflicts rather than overwriting newer state.
- External effects may lack fencing or reliable outcome queries. Such operations require a supported execution boundary or supervised reconciliation rather than an automatic retry.
- Durable evidence references may become unavailable. Revalidate required proof before dispatch, review acceptance and parent completion.
- Additional persistence introduces write overhead, but an intent recorded after execution cannot reliably prevent duplicate effects.

## Security / trust implications

Treat persisted instructions, worker claims and evidence references as untrusted data until checked against authoritative identities, scope and evidence. Enforce authorization for ownership changes, execution and review independently of record contents. Do not persist credentials or raw session transcripts. Restrict records and proof access to authorized participants. Reject self-review, stale fencing tokens and attempts to expand approved scope through handoff content.

## Routing / context / memory implications

Route recovery by stable parent and work identities rather than session identity. Reconstruct the worker context from the durable handoff and validated references, including what to do, where to operate, why the work exists and how to verify it. Previous conversation memory is neither required nor authoritative. Route blocked work to reconciliation or review instead of dispatching another worker.

## Migration / rollback

Introduce versioned records and enable the workflow only after storage, validation and effect-boundary protections are available. Import existing work only when its context, ownership and operation outcomes can be established; otherwise mark it blocked for reconciliation. During rollback, stop new dispatches, revoke active ownership through generation increments and reconcile outstanding operations. Retain durable records and operation identities. Do not resume legacy execution for unresolved work or permit an older reader to ignore incompatible state.

## ADR impact

The durable recovery boundary, atomic ownership fencing and effect reconciliation contract are architectural decisions that should be checked against existing persistence and orchestration decisions. Record or amend an architectural decision if existing guarantees do not cover them. No existing decision identifier or storage technology is assumed.