# Change: Reuse recorded research basis on lifecycle re-entry

## Why

A cleared lifecycle re-entry may see an existing durable `research_basis` followed by a transition to `SPECIFY`. `ResearchBasis.record()` currently rejects the SPECIFY transition before consulting the recorded basis, so re-entry fails even though the correct source revision is already persisted. First-time capture after SPECIFY must remain forbidden.

## What Changes

- Reuse an existing `research_basis` before checking whether first-time capture is too late.
- Preserve the `research_basis_too_late` error when SPECIFY has been reached and no basis exists.
- Leave execution-base pinning unchanged.

## Capabilities

### Modified Capabilities

- `story-lifecycle-research-basis`: durable research-base capture and idempotent reuse during lifecycle re-entry.

## Impact

- Affected code: `verdict/story_lifecycle/research.py` and its research-basis tests.
- Affected behavior: retries/re-entry after a basis was recorded return the original revision without ledger writes or Git reads.
- No ledger format, transition, or execution-base behavior changes.

## Acceptance criteria

1. Re-entry after a durable basis and SPECIFY transition returns the original revision without appending a ledger entry.
2. First-time capture after SPECIFY continues to raise `research_basis_too_late`.
3. Strict OpenSpec validation and the focused lifecycle verification gates pass.

KNOWN:
- The existing basis is stored in the stage ledger as `research_basis` with `base_revision`.
- `record()` currently checks for a transition to `SPECIFY` before searching for that entry.

INFERRED:
- Reordering these checks is sufficient because ledger folding already exposes the durable basis and transition history in one snapshot.

NOT AVAILABLE:
- Post-install live validation of the story-1234 demonstration against installed main; the PR remains WIP until that validation is recorded.
