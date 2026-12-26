# Tasks

## 1. Revision feedback

- [x] Retain sanitized failures in order within one attempt and fence them together without changing the retry ceilings.
- [x] Extend the cross-gate regression to check both findings, fence boundaries and the revision cap. Verify: `uv run python -m pytest -q tests/test_spec_draft_revision.py`.
