# Tasks — research-basis re-entry

## 1. Idempotent reuse

- [x] 1.1 Add a regression test proving a recorded basis is returned unchanged after a transition to SPECIFY, without appending another entry. Verify: `env -u VERDICT_HOME uv run --extra dev python -m pytest -q tests/test_story_lifecycle_research.py` (observed red before implementation, green after).
- [x] 1.2 Move existing-basis reuse ahead of the late-capture guard and retain the first-time late-capture rejection. Verify: focused research tests pass; `pin_execution_base` is unchanged.
- [x] 1.3 Validate the change artifacts and run repository lint/type/doc-link gates on the changed source and test.

## 2. Post-install verification

- [ ] (post-merge) 2.1 After install, reproduce the story-1234 demo's cleared re-entry with an existing research basis and a SPECIFY transition; verify re-entry reuses the recorded revision and appends nothing. Record the raw command/output before closing this WIP change. Verify: installed-main evidence is attached to the PR.
