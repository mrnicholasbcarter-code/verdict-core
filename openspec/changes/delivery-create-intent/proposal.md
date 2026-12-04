# Change: Preserve PR creation intent on ambiguous outcomes

## Why

GitHub can create a draft before the CLI receives its response. Retrying after an empty lookup can issue a second create for the same run.

## What Changes

- Claim a durable per-run creation intent immediately before the first create. Keep a correlation marker in the submitted PR body.
- On resume with outstanding intent, perform a read-only lookup. Reuse only a unique open draft matching the recorded marker, expected head revision, and branch filters. Return `creation_unconfirmed` rather than repeat the create on missing or ambiguous evidence.

## Capabilities

### Modified Capabilities
- `story-delivery`: preserve intent and reconcile ambiguous PR creation.

## Evidence boundary

KNOWN: the lost-response fixture reproduced two create calls before this fix. NOT AVAILABLE: installed-main acceptance of this revision.

## Acceptance criteria

Two invocations issue at most one create when the first response is lost. An empty lookup returns `creation_unconfirmed`; a uniquely linked matching draft can be recovered without creating again.

## Impact

Affects `story-delivery` and the `verdict deliver` publication path. No live GitHub calls are made by the regression tests. Historical runs without a creation intent cannot retrospectively gain this guarantee.
