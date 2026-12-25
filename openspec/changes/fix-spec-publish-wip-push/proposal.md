# Proposal: scope WIP lint mode to design-draft pushes

## Why

The spec-draft publisher invokes the repository pre-push hook, but the design-draft push currently inherits neither the WIP lint-gate mode nor a sufficiently long push timeout. The push should run the WIP-aware gate without changing the environment or timeout of validation and other commands.

## What Changes

- Run only the design-draft `git push` with `VGATE_LINT_WIP=1` and a 900-second timeout.
- Keep normal publish commands and OpenSpec validation on their existing runner and timeout.
- Preserve create-only push behavior and the no-runtime-label invariant.
- Add a post-merge live verification task for a real design-draft push.

## Capabilities

### New Capabilities

- None. This is a narrow repository tooling and publication change; no specification capability is added.

### Modified Capabilities

- None. Existing spec-draft behavior is preserved except for the scoped push environment and timeout.

## Impact

- `verdict/orchestration/spec_draft.py` — inject the dedicated runner into the design-draft publisher.
- `verdict/orchestration/spec_publish.py` — define the WIP-aware runner and route only the push through it.
- `tests/test_spec_draft_publish_push.py` — verify runner configuration and scoping.
- `openspec/changes/fix-spec-publish-wip-push/` — record verification and follow-up.

## Evidence boundary

KNOWN: `deliver_publish.push_branch` accepts a separate runner for only the actual `git push` command.
KNOWN: the ordinary spec-draft runner is shared with other publication commands and should remain unchanged.
INFERRED: a 900-second timeout is sufficient for the WIP pre-push gate in this workflow.
NOT AVAILABLE: live validation on an installed merged main; captured in the post-merge task.

## Acceptance criteria

- Regression tests prove that only the push subprocess receives `VGATE_LINT_WIP=1` and the 900-second timeout.
- Existing spec-draft/spec-publish tests, ruff, strict mypy, and WIP lint gates pass.
- A draft PR is opened with the `wip` label applied by the operator, not runtime code.
