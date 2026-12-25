# Closeout stage observes accepted DoD evidence

## Why

Issue #1437 found that production lifecycle closeout could never reach DONE: the adapter returned closeout-cycle states, but the machine guard only accepts a `passed` result carrying existing evidence and `dod_check=true`. The production adapter also ran mutable cycle work without taking the closeout ledger lock.

## What Changes

Replace only the production observer branch with declaration-to-PR matching, installed-main identity verification, accepted evidence existence checking, and the existing non-draft `check_dod` spawn. Missing, refused, or invalid evidence remains in CLOSEOUT. Preserve the injected reader seam, preconditions, and machine transition contract. Do not run a closeout cycle or write the closeout ledger.

## Capabilities

### New Capabilities

- `story-closeout-observer`: production CLOSEOUT can emit verified accepted evidence to the existing DONE transition without mutating closeout-cycle state.

### Modified Capabilities

- None; machine transitions and accepted DoD schema remain unchanged.

## Impact

Only `verdict/story_lifecycle/closeout_stage.py`, a focused lifecycle test file, and this OpenSpec change are in scope. The post-merge live evidence process still needs operator confirmation and evidence merge; timer and GitHub automation remain outside this slice.

## Evidence Boundary

- KNOWN: current production adapter never emitted the machine's required `passed` + evidence path + `dod_check=true` combination; the stage called mutable `run_story` without a closeout ledger lock.
- INFERRED: a read-only checker observation is safe alongside a separately invoked closeout cycle because the accepted evidence checker itself is read-only.
- NOT AVAILABLE: live installed-main DoD evidence for #1437; it depends on post-merge operator confirmation and evidence merge.

## Acceptance criteria

- A matching declaration and clean installed identity plus exit-0 non-draft checker result emits `CLOSEOUT_PASSED` evidence accepted by the unchanged machine guard.
- Missing evidence, identity refusal, nonzero result, or spawn failure cannot emit `CLOSEOUT_PASSED`.
- The production path does not call `cycle.run_story` or mutate a closeout ledger.
- Focused tests, lifecycle consumers, lint gates, strict typing, and this change's strict OpenSpec validation pass.
