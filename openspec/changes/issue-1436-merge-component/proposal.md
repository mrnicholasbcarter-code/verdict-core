## Why

The merge guards of ADR-052 judge evidence, but nothing acts on their answer: there is no component that could merge a pull request even when every guard passes (#1436).

KNOWN: ADR-052 Amendment 1 and Amendment 2 are accepted and say how Verdict may merge.
KNOWN: `merge_guard.evaluate()` exists and no code submits a merge.
NOT AVAILABLE: a trusted source for the ledger revision and head/base history, the required checks, review coverage, the risk tier and train membership, the opt-in label proof, and separation of workers from the merge identity. The matching guards refuse.

Risk tier: high. It adds the only merge command under `verdict/`. The switch is off and no merge becomes possible with today's evidence.

## What Changes

- A merge component, off unless the operator's policy outside the checkout turns it on.
- One exclusive claim per pull request, then one squash merge pinned to the checked head, run as a separate merge identity.
- The wait-for-merge stage offers an open pull request to it and records whether Verdict sent the merge.
- This replaces the sentence of `issue-1436-s04-merge-guards` that says the production submitter refuses. That change is not archived.

## Capabilities

### New Capabilities

- `merge-submission`: when and how the one merge command is sent.

### Modified Capabilities

None.

## Impact

Code: `verdict/orchestration/merge_submit.py`, `verdict/story_lifecycle/wait_merge_stage.py`. The delivery client keeps its surface without merge, approve, close or label. The surface test allows exactly this one command.

## Acceptance criteria

- With the switch off nothing but the policy is read, and no command runs.
- A missing signature, a moved head or base, or a same-family review sends nothing.
- A pull request is submitted at most once, including after an interruption.
- With today's evidence the switch being on still sends nothing, and each guard names what is missing.
