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

## Impact

- Affected code: `verdict/story_lifecycle/budget.py`, `verdict/story_lifecycle/controller.py`, `verdict/orchestration/spec_draft.py`.
- Affected tests: `tests/test_story_lifecycle_budget_integration.py`, `tests/test_spec_draft_orchestration.py`.
- Ledger gains a typed `debit_void` entry; existing `debit` entries and ordinal validation remain monotonic.
- Transition table, wire formats, and routing are unchanged.

KNOWN:
- `_dispatch` debited before calling every stage port and never reversed pre-model failures.
- `_reserve_draft_attempt` consumed one of three draft attempts before `_run_gates`.

INFERRED:
- A pre-model outcome is identified by `_DraftStatus` membership or explicit `charge_budget=False`; a real model failure stays debited before dispatch for crash safety.

NOT AVAILABLE:
- No post-merge operator action is required; the ledger and draft state changes are covered by focused tests.
