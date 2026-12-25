# Spec Delta: Story spec drafting

## ADDED Requirements

### Requirement: Scratch draft worktrees live outside the Verdict state home

`_stage_draft_in_scratch` SHALL materialize its detached scratch worktree under the system temporary directory (`<tempdir>/verdict-spec-drafts`) rather than under the supplied Verdict home. The staged worktree path SHALL NOT be inside the state home, SHALL use a unique suffix, and SHALL always be removed when the check returns or raises.

#### Scenario: Scratch worktree is staged outside the state home

- **WHEN** `_stage_draft_in_scratch` stages a draft for a repository with a supplied Verdict home
- **THEN** the detached worktree path is not relative to that home directory and is removed after the check completes
