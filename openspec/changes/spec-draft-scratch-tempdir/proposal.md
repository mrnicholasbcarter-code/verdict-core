# Change: Stage spec-draft scratch worktrees outside the state home

## Why

`_stage_draft_in_scratch` currently creates its detached scratch worktree under `<home>/scratch`. The staged worktree and the files written into it must not live inside the per-repository Verdict state home. Staging under the system temporary directory keeps the state home free of worktrees while preserving unconditional cleanup.

## What Changes

- Resolve the scratch root with `tempfile.gettempdir()` under `verdict-spec-drafts` instead of `Path(home) / "scratch"`.
- Preserve the `mkdir`, unique worktree suffix, and always-remove `finally` behavior unchanged.
- Add a regression assertion that the staged worktree path is not relative to the passed home directory.

## Capabilities

### Modified Capabilities

- `story-spec-drafting`: detached scratch worktrees for staged draft bundles live outside the Verdict state home.

## Impact

- Affected code: `verdict/orchestration/spec_draft.py` and `tests/test_spec_draft_paths.py`.
- Affected behavior: draft materialization uses the system temporary directory and removes the worktree exactly as before.
- No budget, routing, publication, or approval behavior changes.

## Acceptance criteria

1. The scratch worktree path is not inside the passed Verdict home/state directory.
2. The worktree remains detached, uniquely named, and always removed after success or failure.
3. Strict OpenSpec validation and the focused spec-draft verification gates pass.

KNOWN:
- `_stage_draft_in_scratch` receives the Verdict home and uses it only to choose the scratch root.
- The function already has unconditional removal in a `finally` block.

INFERRED:
- Using the system temporary directory is sufficient because the worktree is transient and fully staged from the repository's base commit.

NOT AVAILABLE:
- No post-merge operator action is required; the behavior is covered by the focused tests.
