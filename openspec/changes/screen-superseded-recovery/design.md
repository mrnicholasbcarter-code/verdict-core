# Design: a superseded screen probe keeps its recovery transition

## Context

`verdict/prove_at_rest.py` `Prober.screen_route()` takes `observed = self.clock()` at the start of the probe, runs a three-turn agentic conversation, then records under the cache lock in a `merge_and_save` callback. The callback treats the result as superseded when the on-disk entry has `checked_at > observed`, or `checked_at == observed` with a negative state, and returns without writing.

`Prober.run_agentic_probes()` (the prove-at-rest agentic phase) records through `_record_agentic()`, which calls `HealthCache.record(route, result, observed_at, recovery_only_when_older=True)`. For a result older than the stored `checked_at`, `record()` keeps the stored entry whole and replaces only `agentic_recovering`, `agentic_pass_streak`, `agentic_failure_at` and `agentic_failure_source` with the output of `_recovery_after_probe()`.

## Goals / Non-Goals

Goals:

- The identify screen counts toward recovery in the same cases the prove-at-rest agentic phase does, as `agentic-recovery-streak` requires.
- A newer entry written during the probe keeps its proof and health fields.

Non-goals:

- No change to the two-pass rule, the ignore list, the capacity scope or proof ordering.
- No change to the prove-at-rest path, including its half-open revocation on an older failure.
- No fix for the exact-tie case (D4).

## Decisions

### D1. Reuse the existing recovery-only write

Keep the existing checks in order. Incomplete conversations and untrusted turns return before the record callback. A rate limit follows the existing cooldown path inside the callback before the supersession check. None of these results contributes a recovery pass.

For a recordable result with `previous.checked_at > observed`, call `cache.record(route_id, result, observed, recovery_only_when_older=True)`. This is the existing write the prove-at-rest path uses; no new cache method or parser. The screen still reports `skipped_newer_evidence`. Use the recovery state under the lock, not a snapshot from the start of the probe: a qualifying pass raises a zero streak to one or clears recovery if the other writer already recorded the first pass. The newer entry's proof and health fields stay exactly as the other writer left them.

### D2. One scorer for both paths

Move the scoring half of `_record_agentic()` (pass check, identity echo check, category, model-scoped failure, the `ProbeResult`) into a pure helper `_agentic_result()`. `_record_agentic()` calls it with no behaviour change, and the superseded branch calls it too, so both paths judge a pass, an identity mismatch and a failure scope the same way. An unechoed or mismatched model is still `model_mismatch`, which is on the ignore list and does not move recovery.

### D3. Failures count too

`agentic-recovery-streak` says every agentic-probe failure counts and the failure time is the probe start. `_recovery_after_probe()` already applies both passes and failures, and the prove-at-rest path already applies a superseded failure. The screen does the same. Effect: if the newer entry was an agentic pass that had already raised the streak, the older failure resets the streak to 0 with the failure time at the older probe's start. Out-of-order arrival errs closed: it can delay a route, never list one.

Alternative: apply passes only. Rejected: it needs new code that diverges from the prove-at-rest path and from the approved requirement that every agentic-probe failure counts.

### D4. Ties write nothing

With `checked_at == observed` and a negative state, `record(..., recovery_only_when_older=True)` would not take its recovery-only branch (it needs a strictly newer stored time) and would overwrite the entry. The screen keeps writing nothing in that case. A pass in that exact tie is dropped, as today. This is a known, narrow gap: the tie needs a newer write with the probe's exact start time.

### D5. No other side effects

The superseded branch adds nothing to `CycleStats`, never enters the auth-failure buffer, does not call `_revoke_half_open_for_pool` and does not record a dispatch observation. The probe's result is not recorded; only its recovery effect is. The prove-at-rest path does revoke half-open on an older pool-cooling failure; the screen keeps its current behaviour.

Alternative (issue option 2): route the superseded branch through `_record_agentic()`. Rejected: it brings stats, pool revocation and, on a tie, a full overwrite.

## Risks / Trade-offs

- D3 can reset a streak that a newer pass had raised (errs closed).
- D4 drops a pass in an exact tie (unchanged from today).
- Rare live: the overlap needs another writer (acceptance, the prover, liveness) to save the same route during the probe, so the live check replays the scenario on a copy of the state.

## Security / trust implications

The change can only move the four recovery fields, through the existing write the prove-at-rest path uses. It writes no proof, adds no probe, credential, consent or network call, and keeps the identity echo check: a reply from another model is `model_mismatch`, which never moves recovery. A cached or other-model turn still returns before any write.

## Routing / context / memory implications

Selection stays in `EligibilityLadder` and reads `qualified` as today. A route may leave recovery one screen interval sooner in the rare overlap case, and may enter it after a superseded failure. There is no change to context packing, memory or reviewer routing.

## Migration / rollback

No data migration. The health-cache schema is unchanged. Rollback is reverting the commit: the screen then drops superseded results again, and any streak already moved stays as written, which the existing rules already allow.

## ADR impact

Applies [ADR-014](../../../docs/adr/ADR-014-tool-and-structured-output-qualification.md) (tool qualification needs a verified effect) and [ADR-012](../../../docs/adr/ADR-012-consented-budgeted-probes.md) (no new probe). No new ADR is required.

## Approval

Pending. Slow lane: the operator approves this design before the build (PR #1519) merges.

## Verification

Tests in `tests/test_identify_screen.py` drive `identify.screen_models()` with a mid-probe writer. Check both the first and second qualifying pass, a newer counted failure, a superseded counted failure and the early exits for untrusted turns and rate limits. Compare the entire stored entry on a negative tie: the existing newer-negative test writes one second after the probe start and does not cover equality.
