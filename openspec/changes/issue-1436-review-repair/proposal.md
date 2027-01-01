# Repair a rejected integration once before delivery

## Why

Refs #1436, #1691, #1432. When the independent review fails an integrated result, the story
blocks and nothing can change the code. Clearing the block asks for another review of the same
work. [The proposal on #1436](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1436#issuecomment-8275063939)
asks for one bounded repair path instead.

## Evidence boundary

- KNOWN: a review that does not pass ends the run BLOCKED, and the EXECUTE stage blocks the story.
- KNOWN: the story's `repair_attempts` allowance is 2 and only CI_REPAIR charges it.
- KNOWN: the handoff record keeps the reviewer, route, verdict and reviewed commit, not the findings.
- KNOWN: merging the same node results again gives a different commit, so a repair has to start
  from the recorded rejected commit.
- INFERRED: a story step like CI_REPAIR can reuse the charge-before-dispatch accounting as it is.
- NOT AVAILABLE: a run of this path against an installed Verdict. Tests here use fixtures.

Risk tier: high (changes attempt spend and what may follow a failed review)

## What Changes

- A new story step, REVIEW_REPAIR, entered only after a complete, independent FAIL whose blocking
  findings are all recorded and inside the approved scope.
- One fixer worker per attempt, starting from the rejected commit in its own worktree.
- Each attempt is charged to the existing `repair_attempts` allowance before dispatch.
- The repaired commit is verified and reviewed again from the start of the story's diff, by a
  model family that wrote and fixed none of it.
- Off by default. With it off, a rejection blocks exactly as it does now.

## Capabilities

### Modified Capabilities

- `story-lifecycle`: a bounded repair step between a failed review and verification.

## Impact

`verdict/story_lifecycle/` (machine, controller, execute stage, handoff record) and
`verdict/orchestration/runtime.py`. No change to `verdict orchestrate`, to approved plans, to
delivery or to merge rules. Existing ledgers replay unchanged.

## Acceptance criteria

- FAIL, then a changed commit, then a fresh PASS reaches verification.
- A second FAIL with no attempt left blocks, and both attempts stay charged.
- ERROR, lost findings, a finding outside the scope, a moved commit, a stale approval or lease,
  and a same-family re-review each block without accepting anything.
- A restart during an attempt neither refunds it nor dispatches a second worker alongside it.
- With the switch off, behaviour and ledger entries match today's.
