# Tasks

## 1. Dispatch boundary and durability

- [x] 1.1 Trace local validation, dispatch-origin checks, permit checks, effective configuration resolution and worker invocation; identify the final recording boundary and shared attempt identity.
- [x] 1.2 Verify the existing evidence mechanism's durability, append-result semantics and concurrent uniqueness guarantees with focused tests.
- [x] 1.3 Implement one coordinated durable exposure append per run, node and attempt immediately before worker invocation, after all required checks succeed.
- [x] 1.4 Stop before sending on failed, interrupted or indeterminate persistence and prevent blind re-append or duplicate dispatch on same-attempt re-entry.
- [x] 1.5 Test call ordering, denied requests, invalid input, concurrent re-entry, definite failure, uncertain commit and interruption before and after commit using controlled persistence and worker spies.

## 2. Variation identity and privacy

- [x] 2.1 Build the allowlisted variant_set from effective dispatch settings, including the route, capability tier, policy, context strategy, byte budget, declared prompt identity, repository gates, verification command identity and executor/tool identities.
- [x] 2.2 Distinguish unavailable metadata on valid attempts from rejected input and unsafe exposure construction; implement the appropriate unknown or stop behavior.
- [x] 2.3 Implement canonical compact UTF-8 JSON serialization with sorted keys and unescaped Unicode and compute the prefixed SHA-256 variant_digest.
- [x] 2.4 Record the running Verdict revision and work_base independently, with unknown for absent values and null experiment and arm fields.
- [x] 2.5 Test golden digest fixtures, nested key ordering, Unicode, retries, changed policies, rerouting and independent revision availability.
- [x] 2.6 Verify privacy using sensitive sentinel values and inspect serialized exposure and failure diagnostics for prohibited content.

## 3. Attempt lineage and compatibility

- [x] 3.1 Correlate exposures with existing terminal and checker_result evidence by exact node and attempt identity within the owning run.
- [x] 3.2 Populate profile_digest on new attempt rows from node profile identity without inventing missing identities or modifying legacy rows.
- [x] 3.3 Preserve unmatched exposures, missing results and incomplete lineage without synthesizing outcome records or changing the per-node outcome schema.
- [x] 3.4 Test mixed historical and new evidence, cross-run isolation, retries, missing checker results, unmatched exposures and profile lineage.
- [x] 3.5 Verify that selection, billing, retry policy, review and merge behavior remain unchanged for successful recording.

## 4. Rollout and closeout

- [x] 4.1 Run the focused automated suite and verify that the evidence readers remain compatible with legacy records and the additive exposure event.
- [x] 4.2 Document the exposure semantics, persistence failure behavior, identity contract and rollback procedure without introducing comparison or policy automation.
- [ ] (post-merge) 4.3 Verify rollout on a real orchestrate run and reconcile exposure events against terminal and checker_result attempt ledger evidence by node and attempt.
- [ ] (post-merge) 4.4 Record privacy-safe proof of event-to-ledger agreement, investigate discrepancies and account for legitimate unmatched evidence before closeout.