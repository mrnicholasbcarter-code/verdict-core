## Context

The approved recording and lineage slice of design 634f3a4e separates three facts: the variation prepared for dispatch, the terminal evidence for an attempt and the result recorded by a checker. These facts can exist independently. A process can stop after committing exposure evidence but before calling a worker, and historical attempts can lack exposure evidence entirely.

The recording boundary must therefore capture effective dispatch settings without treating an exposure as proof of execution. It must also distinguish unavailable metadata from rejected input: an absent optional identity can be represented by `unknown`, whereas a failed validation or authorization check prevents recording and dispatch altogether.

## Goals / Non-Goals

### Goals

- Establish one durable exposure for each permitted worker attempt that proceeds to invocation.
- Capture effective variation identities consistently across retries and route changes.
- Provide deterministic variant fingerprints and preserve independent revision identities.
- Make existing terminal and checker evidence correlatable without losing incomplete histories.
- Demonstrate the recording and lineage behavior through automated tests and live evidence.

### Non-Goals

- Introduce comparison or experiment-management commands.
- Select better variants, allocate experiment arms or automatically change policies.
- Alter routing decisions, billing, retry policy, review, merge or the per-node outcome schema.
- Infer provider receipt, spend, execution or success from exposure alone.
- Backfill historical exposure or outcome records.

## Decisions

1. **Place recording at the final permitted dispatch boundary.** Complete local input validation, dispatch-origin checks and permit checks before creating durable exposure evidence. Resolve the actual worker-call configuration before recording. A failed or denied check stops the request without exposure or worker invocation. This includes invalid or prohibited input; rejection is not missing metadata.

2. **Use the existing attempt identity.** Identify exposure by node and attempt within the owning run. Use the same identifiers as terminal and checker_result attempt evidence. A genuine retry has its own attempt identity. Re-entry with the same identity must not create another exposure or authorize another send merely because an exposure exists.

3. **Require confirmed durability before invoking the worker.** Use the existing durable evidence mechanism where it can enforce uniqueness and return a confirmed persistence result. If necessary, extend its append coordination to make the uniqueness check and commit safe against concurrent writers. A failed, interrupted or indeterminate append stops dispatch. Do not automatically append again after uncertainty. A previously committed exposure remains evidence of intent only; recovery must not infer that a send occurred or is safe to repeat.

4. **Build an allowlisted variation snapshot.** Construct `variant_set` from the effective route, capability tier, policy identity, context strategy, byte budget, declared prompt identity, repository gate identities, verification command identity and executor/tool identities. Use stable privacy-safe identifiers or digests for identities and the effective numeric byte budget when known. Represent genuinely unavailable metadata on a valid, permitted attempt with `unknown`. Never use `unknown` to bypass validation, authorization or privacy enforcement. If the exposure cannot be constructed safely, stop before append and invocation.

5. **Fingerprint the variation deterministically.** Encode `variant_set` as compact JSON with recursively sorted object keys, unescaped Unicode and UTF-8 encoding. Prefix the lowercase SHA-256 hexadecimal digest of those bytes with `sha256:`. Preserve meaningful collection order and normalize unordered identity collections consistently. Exclude run and attempt identifiers, timing, outcomes and revision metadata from the variation fingerprint. Refresh the snapshot for each attempt so effective route and policy changes are distinguishable.

6. **Keep provenance separate from variation.** Record the running Verdict revision independently of `work_base`, which identifies the dispatch base. Resolve each from its own source and use `unknown` independently if absent. Record experiment and arm as null. Do not infer either revision from the other or derive experimental assignment from variation identities.

7. **Keep exposure and outcomes independent.** Correlate exposure only to existing terminal and checker_result attempt evidence by exact node and attempt identity within the same run. Preserve unmatched exposures, unmatched outcomes, missing lineage and legacy rows. Never synthesize terminal or checker records from exposure or use another attempt as a fallback match. Keep checker evidence distinguishable from terminal evidence.

8. **Populate profile lineage at attempt-row creation.** Obtain `profile_digest` for new attempt rows from the node's profile identity using the existing identity convention. Do not substitute the variation fingerprint, route or dispatch base. Preserve missing lineage when no profile identity is available and leave historical rows unchanged.

9. **Verify both isolated behavior and live agreement.** Use controlled persistence failures, dispatch spies and deterministic fixtures to prove ordering, uniqueness, canonicalization, privacy and correlation behavior. Before closeout, reconcile durable exposure events with the existing attempt ledger from a real orchestrate run and document any legitimate unmatched evidence.

## Risks / Trade-offs

- A synchronous durable append adds latency and can stop an otherwise permitted dispatch. This is intentional because sending after uncertain persistence would violate the recording boundary.
- An interruption after commit can leave an unmatched exposure. Preserving it is more accurate than claiming that the worker received a request or manufacturing a failure result.
- An append implementation without coordinated uniqueness could produce duplicate evidence under concurrent re-entry. Verify its guarantees and add coordination before enabling the boundary.
- Inconsistent identity normalization could split equivalent variations or hide meaningful changes. Pin canonicalization with representative golden fixtures, including Unicode and nested objects.
- Sparse historical metadata limits later comparisons. Preserve uncertainty rather than imputing identity or outcome values.

## Security / trust implications

Treat dispatch inputs and metadata as untrusted until existing checks succeed. The exposure serializer accepts only approved identity fields and bounded configuration values. It must not serialize raw request objects, prompts, source code, file contents, credentials, command text or gate output. Use declared safe identities or established privacy-safe digests; do not hash arbitrary sensitive payloads as a substitute for an approved identity. Reject unsafe exposure construction rather than relabeling invalid input as unavailable. Verify the serialized event and relevant failure diagnostics with sensitive sentinel values.

## Routing / context / memory implications

Recording observes the final effective route and context configuration without participating in selection. Capture strategy identity and effective byte budget, not context contents or memory payloads. Rebuild the snapshot on each permitted attempt so reroutes and policy changes are visible. Do not feed exposure history into routing, context assembly, memory selection or retry decisions.

## Migration / rollback

Introduce additive exposure evidence and optional attempt lineage without rewriting legacy rows or changing per-node outcomes. Verify that readers tolerate both historical records and new exposure events before enabling recording. Roll back the recording and correlation changes together if necessary, retaining committed evidence and ensuring compatible readers continue to tolerate it. Do not replay uncertain dispatches, backfill invented lineage or silently bypass a failed append while the recording contract is enabled.

## ADR impact

This change implements the recording and lineage scope approved in design 634f3a4e. It does not establish an experiment framework, comparison interface or automated learning policy. Document the durability boundary, the distinction between exposure and execution, and the privacy-safe identity contract alongside the existing decision. Revisit the decision if the available persistence mechanism cannot enforce the required uniqueness and durability guarantees.