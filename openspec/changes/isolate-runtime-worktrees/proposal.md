# Isolate runtime verification checkouts (#1738)

## Why

KNOWN: A worker under the real Verdict state directory cannot run this repository's pytest suite. The home guard correctly rejects that location before collection.

## What Changes

Use a private, stable worktree directory outside state for state-backed runs. Keep other runs and all durable records in place.

## Capabilities

### New Capabilities

- `runtime-worktrees`: separate state-backed execution checkouts from durable evidence.

## Acceptance criteria

The home guard accepts both implementation and integration working directories. Reopening the same run selects the same root. Reject redirected paths. Clean up successful checkouts without removing quarantined work.

## Impact

Runtime worktree locations only. No changes to tests protecting real state, worker permissions, approval, or budget policy.
