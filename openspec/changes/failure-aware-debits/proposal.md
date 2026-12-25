# Change: Failure-aware budget debits

## Why

Pre-model stage failures (missing dependencies, route preflight, planner band unavailable) were charged against durable stage budgets, so a configuration or routing failure exhausted a story's attempts without ever dispatching a model. Genuine model failures must remain debited for crash safety.

## What Changes

- Add a validated `debit_void` ledger entry keyed by `dispatch_id` with a reason; `fold_budget` excludes voided debits from spent, remaining, attempts and unmatched accounting while keeping ordinals monotonic.
- `StageResult.charge_budget=False` marks a pre-dispatch failure; the controller appends `debit_void` before recording the outcome.
- Spec-draft pre-model outcomes do not consume one of the three draft attempts, and the specify port sets `charge_budget=False` for them.

## Capabilities

### Modified Capabilities

- `story-lifecycle`: pre-model failures do not consume stage or draft-attempt budget; real model failures still debit before dispatch.

## Acceptance criteria

1. A route/pre-dispatch failure leaves `spent` at 0 and `remaining` unchanged, and `restore_budget` agrees.
2. A genuine model failure consumes exactly one budget unit.
3. Draft route failures do not consume draft attempts; valid model attempts still reserve before live dispatch.
