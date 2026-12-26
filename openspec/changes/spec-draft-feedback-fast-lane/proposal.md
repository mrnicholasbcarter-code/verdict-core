# Spec-draft revision feedback is cumulative (#1723)

## Why

The spec-draft revision loop resets each retry to the initial prompt plus only the latest gate failure. By the third prompt, the drafting model no longer sees the first failure and can regress while addressing the second.

## What Changes

- Keep each retry's gate failure in the prompt for every later retry, in order, fenced as untrusted feedback.
- Keep the existing maximum of two revisions (three draft prompts total), call ceiling, and wall-clock ceiling unchanged.
- Add focused regression assertions that the third prompt contains both prior failures and that the revision cap remains three prompts.

## Capabilities

### Modified Capabilities

- `story-spec-drafting`: revision prompts retain earlier gate feedback without increasing the existing retry cap.

## Impact

`verdict/orchestration/spec_draft.py` and `tests/test_spec_draft_revision.py`. No external calls or schema changes.

KNOWN: A synthetic two-failure attempt lost the first finding on the third prompt.

INFERRED: Retaining both may reduce regressions between revisions.

NOT AVAILABLE: Evidence that feedback loss alone caused the #1690 rejection.

## Acceptance Criteria

- The third prompt in the cross-gate revision test contains both the first and second failures.
- The loop still makes at most three draft prompts with the default two-revision cap.
- Existing budget ceilings and gate order are unchanged.
