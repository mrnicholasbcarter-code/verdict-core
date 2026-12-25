# Tasks — failure-aware budget debits

## 1. Preserve budget for pre-model failures

- [x] 1.1 Add failing tests that route/pre-dispatch failures spend 0, genuine model failures spend 1, and restore_budget agrees. Verify: `env -u VERDICT_HOME uv run --extra dev python -m pytest -q tests/test_story_lifecycle_budget_integration.py tests/test_spec_draft_orchestration.py`.
- [x] 1.2 Implement validated `debit_void`, monotonic ordinals, `StageResult.charge_budget`, and pre-model draft-attempt rollback. Verify: targeted tests green.
- [x] 1.3 Run ruff check and format check on touched files.
