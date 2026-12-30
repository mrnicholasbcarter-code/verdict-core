## Why

After two rejected attempts, a run already tries a stronger route. When none qualified, it went back to routes no stronger than the ones that had just failed. After a crash, it also forgot which routes had failed and why (#1725).

KNOWN: the failures, excluded routes and escalation level were saved only when a run ended.
KNOWN: the escalation choice already goes through the ordinary eligibility gate, with a tier ceiling and, at the top tier, free or subscription capacity only.
INFERRED: repeating the work on an equally weak route mostly spends attempts.
NOT AVAILABLE: live escalation results; the gateway is not reachable from the session that wrote this change.

Risk tier: medium. It only removes route choices.

## What Changes

- A story node whose work was rejected twice moves only to a stronger qualified route. If there is none, it stops and says so.
- After a crash, the node keeps its failures, excluded routes, escalation level and attempt count.
- Every route change is saved with its reason, and a new worker sees what earlier attempts got wrong.

## Capabilities

### New Capabilities

- `story-escalation`: where stalled story work may move, and what it carries with it.

### Modified Capabilities

None.

## Impact

Code: `runtime.py` and `run.py` in `verdict/orchestration/`, `handoff.py` and `execute_stage.py` in `verdict/story_lifecycle/`.

`verdict orchestrate` keeps its fallback to any admitted route. Attempt limits, spend caps and eligibility rules do not change.

## Acceptance criteria

- Finished nodes do not run again after a worker failure or a crash, and a result whose proof changed is not reused.
- Escalation keeps the capacity, tool-proof, spend and reviewer rules.
- Each route change and its reason is on record, and the story stops explicitly when no stronger route qualifies.
