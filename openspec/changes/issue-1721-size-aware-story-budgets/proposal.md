## Why

Every new story got the same limits: three design attempts and ten execution attempts. Larger stories ran out before they could finish (#1689, #1691), and a design attempt lost to a crash cost a third of the total.

KNOWN: the limits were fixed in `DEFAULT_BUDGET_CEILINGS` and in `spec_draft.py`; intake records the verified labels.
INFERRED: limits that follow the size label let ordinary stories finish without more spend per attempt.
NOT AVAILABLE: live runs that show how many attempts each size needs.

Risk tier: high

The operator approved these numbers as written in #1721 on 2026-12-30.

## What Changes

| Size label | Draft revisions per attempt | Execution attempts |
| --- | --- | --- |
| `size:XS` | 3 | 8 |
| `size:S` | 5 | 15 |
| `size:M` | 8 | 25 |
| `size:L` | 12 | 40 |
| none | 5 | 25 |

- A new story also gets 10 design attempts, 24 draft calls and 2 hours of drafting across all of them, and a 48-hour deadline.
- `size:XL` must be split. More than one size, or an unknown one, is refused. Neither writes or starts anything.
- The limits are written once, when the story is bound. A story bound earlier keeps its own.
- Intake now accepts `size:L`. Drafting now accepts `size:XS`, `size:L` and unlabelled stories.

This replaces the size rules in the active changes `build-issue-intake` (scope labels) and `story-spec-drafting` (attempt, call and time limits), whose code it edits.

## Capabilities

### New Capabilities

- `story-size-policy`: story limits derived from the verified size label at binding.

## Impact

New module `verdict/story_lifecycle/size_policy.py`. Edits `binding.py`, `controller.py`, `story_run.py`, `intake_reads.py` and `orchestration/spec_draft.py`. A new story may use more attempts, and so more quota, than before. Spend caps, route eligibility, the two-repair limit and design approval do not change.

## Acceptance criteria

- Each size and the unlabelled case bind the limits in the table.
- `size:XL`, conflicting and unknown sizes are refused with no ledger, binding or run.
- A ledger bound earlier keeps its bytes, limits and deadline, whatever the current defaults or labels.
- Attempt, call and time limits stop at their bound under a fixed clock.
