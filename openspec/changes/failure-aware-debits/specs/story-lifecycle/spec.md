# Spec Delta: Story lifecycle

## ADDED Requirements

### Requirement: Pre-model failures do not consume stage budget

A stage attempt that fails before any model dispatch (missing dependencies, route preflight, or planner-band unavailability) SHALL append a typed `debit_void` referencing its `dispatch_id` and SHALL consume zero stage budget. Whether a failure was pre-model SHALL be determined where the failure originates (for example an explicit outcome flag), not from the final status name, because the same statuses can also arise after model work. A genuine model attempt SHALL remain debited before dispatch, and `restore_budget` SHALL recompute the same remaining, spent, and unmatched state as `fold_budget`.

#### Scenario: Route unavailable spends zero budget

- **WHEN** a stage port returns a pre-dispatch failure with `charge_budget=False`
- **THEN** the ledger contains a `debit_void` for the dispatch and `spent` for that stage is 0

#### Scenario: Real model failure spends one unit

- **WHEN** a stage port dispatches a model and returns a failure without `charge_budget=False`
- **THEN** `spent` for that stage is 1 and no `debit_void` is appended

#### Scenario: Draft route preflight does not consume draft attempts

- **WHEN** spec drafting fails in route preflight before a model call
- **THEN** the reserved draft attempt is rolled back and a later real attempt still reserves attempt 1

#### Scenario: Post-model failure with preflight-looking status remains charged

- **WHEN** a model attempt has started and a later gate fails with the same status a pre-model preflight can return
- **THEN** `spent` for that stage is 1, no `debit_void` is appended, and the draft attempt is not rolled back

#### Scenario: Pre-model reviewer or base-ref failure spends zero budget

- **WHEN** missing independent reviewer or unavailable base ref is detected before any model work
- **THEN** the ledger contains a `debit_void` for the dispatch, the draft attempt is rolled back, and `spent` for that stage is 0

#### Scenario: Pre-model plan, execute, or boundary failure spends zero budget

- **WHEN** plan or execute port preflight fails (missing key, intake, run directory, or gateway discovery) or the specify boundary rejects intake or size
- **THEN** the port returns `charge_budget=False`, the ledger contains a `debit_void`, and `spent` for that stage is 0
