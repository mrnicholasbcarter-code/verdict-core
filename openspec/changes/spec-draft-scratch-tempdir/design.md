# Design: Scratch worktree outside the state home

## Context

`_stage_draft_in_scratch` materializes a draft bundle in a detached Git worktree, runs the gate callback, and always removes the worktree. Its scratch root is currently derived from the supplied Verdict home, placing transient Git worktrees inside the per-repository state directory.

## Goals / Non-Goals

Goals:
- Stage scratch worktrees outside the passed Verdict home.
- Keep the scratch directory creation, unique suffix, and unconditional removal semantics unchanged.
- Prove the location with a focused regression test.

Non-goals:
- Changing draft budget, routing, validation, publication, or approval behavior.
- Changing worktree cleanup semantics.

## Decisions

Resolve the scratch root with `Path(tempfile.gettempdir()) / "verdict-spec-drafts"` and keep the existing `mkdir`, unique suffix, and `finally` cleanup code unchanged. The `home` parameter remains part of the staging API because callers already pass it and wider signature changes are unnecessary.

### Security / trust implications

The scratch worktree is still created from the resolved base commit and removed after use. Moving it out of the state home avoids mixing transient worktrees with persistent Verdict state.

### Routing / context / memory implications

None. No model, routing, or memory behavior changes.

### Migration / rollback

No migration is needed. Reverting restores the previous `<home>/scratch` location without changing stored state.

### ADR impact

None. This is a localized path correction preserving existing worktree lifecycle semantics.

## Risks / Trade-offs

Temporary-directory cleanup is still the responsibility of the existing `finally` block; the change does not alter that behavior. Any stale worktree from an external process kill remains subject to the same cleanup characteristics as before.
