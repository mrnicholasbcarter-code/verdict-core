# Design: Failure-aware budget debits

## Context

`_dispatch` debits the stage budget durably before invoking the stage port. Route and configuration preflight failures never dispatch a model but still consumed budget and draft attempts.

## Goals / Non-Goals

Goals:
- Keep zero-spend accounting for failures proven to happen before model dispatch.
- Preserve crash-safe debit-before-dispatch for real model attempts.
- Keep `fold_budget` and `restore_budget` identical and ledger validation strict.

Non-goals:
- Changing the lifecycle transition table or routing logic.
- Refunding crash-interrupted attempts that never returned an outcome.

## Decisions

Keep debit-before-dispatch and represent refunds as a validated `debit_void` entry keyed by `dispatch_id` with a reason. `fold_budget` excludes voided debits from spent, remaining, node attempts, and unmatched debits while tracking per-budget ordinals monotonically. This preserving reservation ordering satisfies the existing verified-reservation contract (`test_live_factory_runs_only_after_verified_reservation`) better than preflight-before-debit.

### Security / trust implications

Voids require a known, previously unvoided debit and a non-empty reason; duplicate or unknown voids fail validation. Stage ports opt in with `StageResult.charge_budget=False`; default remains charged. Draft outcomes carry an explicit origin flag set when the failure is produced, so pre-model rollback is not inferred from a status name.

### Routing / context / memory implications

None. No model dispatch or routing behavior changes.

### Migration / rollback

Additive ledger kind; old ledgers fold unchanged. Reverting ignores no data but returns to charging pre-model failures.

### ADR impact

None.

## Risks / Trade-offs

A port could incorrectly mark a real model failure as `charge_budget=False`; pre-model classification therefore happens at failure origin via an explicit flag rather than a final-status allowlist. Crash between debit and void leaves the debit counted, preserving fail-closed budget safety.
