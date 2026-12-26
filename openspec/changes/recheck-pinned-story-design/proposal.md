# Recheck the merged design on execution recovery (#1736)

## Why

KNOWN: After an execution block, clear-block returns to intake. Drafting again collides with the approved change on main. Re-pinning the execution base after execution also fails.

## What Changes

Use an existing execution base to return to the normal live approval check without a second draft. Keep the original base on reentry.

## Capabilities

### Modified Capabilities

- `story-lifecycle`: recover stories that already reached planning.

## Acceptance criteria

An execution block followed by recovery must not dispatch a draft or pin a new revision. Missing fresh approval must still prevent planning.

## Impact

Controller dispatch only. No new authority, ledger format, budget ceiling or model policy.
