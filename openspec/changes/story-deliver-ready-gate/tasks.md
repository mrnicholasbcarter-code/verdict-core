# Tasks

## 1. DELIVER readiness

- [x] 1.1 Dispatch the DELIVER stage with `run_ready_gate=True` and accept a published result only when the ready gate passed.
- [x] 1.2 Reconcile persisted delivery readiness on resume without repeating the publish effect.
- [x] 1.3 Add stage tests for gate dispatch, fail-closed behavior, and ready-delivery reconciliation. Update READY and WAIT_CHECKS consumer fakes to represent successful ready-gate outcomes.
- [x] 1.4 Run focused lifecycle tests, static checks, lint gates, and `openspec validate story-deliver-ready-gate --strict`.
- [x] 1.5 Run `vgate` on the final clean commit.
