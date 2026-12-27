## Why

Permitted orchestration attempts can use different routes, policies, context strategies and execution settings. Existing outcome evidence cannot reliably establish which variation was about to be dispatched for a particular attempt. Recording that exposure alongside existing attempt evidence enables later analysis without changing orchestration decisions.

Risk tier: medium

## What Changes

- Record one durable, privacy-safe exposure per permitted node and attempt immediately before the worker call.
- Stop dispatch when exposure persistence fails or its result is indeterminate. Do not blindly repeat an append.
- Capture the effective dispatch variation and its deterministic digest, keeping the running Verdict revision distinct from the dispatch base.
- Correlate exposure evidence with existing terminal and checker_result attempt records without manufacturing outcomes or rewriting historical evidence.
- Populate profile_digest from node profile identity on new attempt rows.
- Validate the recording boundary, privacy guarantees and lineage with focused tests and a real orchestration run.
- Defer comparison commands and automatic policy changes.

## Capabilities

### New Capabilities

- `attempt-exposure`: Durable pre-dispatch evidence of the effective variation for each permitted worker attempt.
- `exposure-lineage`: Correlation of exposure evidence with existing attempt outcomes and checker evidence while preserving incomplete and historical records.

## Impact

KNOWN: The orchestration dispatch boundary, durable run evidence and attempt ledger are affected. Exposure is evidence of dispatch intent, not provider receipt, spend or success. Selection, billing, retry policy, review, merge and the per-node outcome schema remain unchanged.

INFERRED: Recording introduces a synchronous persistence dependency immediately before worker invocation. Evidence readers must tolerate optional lineage and unmatched records.

NOT AVAILABLE: The existing persistence primitives, their durability guarantees, the precise discovery mechanisms for runtime identities and measured dispatch overhead require implementation-time verification.

## Acceptance Criteria

- One durable exposure per node and attempt after local input, dispatch-origin and permit checks immediately before the worker call. None for denied requests. On failed or indeterminate append stop before sending; do not blindly append again.
- Use actual route, capability tier, policy, context strategy and byte budget, declared prompt identity, repository gates and verification command identity, executor/tool identity. Use privacy-safe identifiers or digests only, unknown if unavailable. Never store prompts, code, file contents, credentials or gate output in exposure.
- Compute variant_digest as sha256: plus the SHA-256 hex digest of variant_set encoded in UTF-8 compact JSON with sorted keys and unescaped Unicode. Changed policy or rerouted attempts must be distinguishable. Record the running Verdict revision separately from work_base (dispatch base); use unknown if absent. Experiment and arm stay null.
- Join by node and attempt to existing terminal and checker_result attempt records only. Preserve legacy rows, missing lineage and unmatched exposures without inventing outcomes. Populate profile_digest from node profile identity on new attempt rows.
- Exercise denial, uncertain and interrupted writes, retries, rerouting, missing results, legacy records, variant digest stability and privacy in focused tests. Demonstrate event-to-ledger agreement on a real orchestrate run before closeout. No comparison command or automatic policy changes in this slice.