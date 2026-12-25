# Tasks — spec-draft scratch tempdir

## 1. Stage scratch worktrees outside the state home

- [x] 1.1 Add a regression assertion that the scratch worktree path is not relative to the passed Verdict home. Verify: `env -u VERDICT_HOME uv run --extra dev python -m pytest -q tests/test_spec_draft_paths.py::test_writes_fixed_table_in_detached_scratch_and_removes_it` (observed red before implementation, green after).
- [x] 1.2 Stage drafts under `Path(tempfile.gettempdir()) / "verdict-spec-drafts"` while preserving directory creation, unique suffix, and unconditional removal. Verify: focused spec-draft tests pass.
- [x] 1.3 Validate the change artifacts strictly and run ruff, mypy, and focused tests on the changed source and test.
