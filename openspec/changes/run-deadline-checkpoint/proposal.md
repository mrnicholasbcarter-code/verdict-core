# Change: checkpoint in-flight nodes' owned files at the run deadline (#1566)

## Why
A run that reaches its deadline cancels every in-flight node and ends BLOCKED. Until
now the files a node had written stayed uncommitted in its worktree, so the work was
lost or adopted by hand (seen on 2026-12-14 in installed `verdict orchestrate` runs,
#1566). Nothing recorded which work existed or where it was.

## What Changes
- At the run deadline, after the in-flight node tasks are cancelled and awaited, the
  runtime commits each such node's changed owned files on that node's own branch, in
  the node's worktree. This includes a node cancelled after its worker returned,
  while it was being verified or reviewed, or while a failed attempt was being
  salvaged. Files the node does not own are never
  committed. Nothing is pushed or merged.
- Each checkpoint is recorded as a `checkpoint` event with the commit SHA and the
  committed paths. A checkpoint that fails is recorded with an empty SHA and the
  error, and the run still ends BLOCKED.
- Delivery is unchanged: it still refuses any run that did not end COMPLETE, so a
  checkpoint never reaches a pull request on its own.

## Lane
Fast lane (docs/guides/way-of-working.md, section 2): a revert undoes it, and it
does not touch eligibility, spend, credentials or an invariant. The run still stops
BLOCKED at the deadline, the receipt still binds `events.jsonl`, and the delivery
gate is untouched. So this delta ships in the same pull request as the code.

## Capabilities

### New Capabilities
- **run-deadline-checkpoint**: what a run leaves behind for each in-flight node when
  it reaches its deadline.

### Modified Capabilities
None.

## Impact
- `verdict/orchestration/runtime.py`: the run loop's deadline path and a new
  `DagRuntime._checkpoint`.
- `verdict/orchestration/contracts.py`: `checkpoint` joins `EVENT_TYPES`.
- `tests/test_orch_deadline_checkpoint.py`: new.
- Depends on #1452 (PR 1594, ADR-056 worktree quarantine): the checkpoint skips a
  quarantined checkout, so PR 1594 merges first.
- Not in this change: restoring a checkpoint in a follow-up run, and nodes that are
  between attempts at the deadline (their worktree is already removed and their
  partial files are in the run's salvage directory).

## Evidence boundary
KNOWN: the twenty tests in `tests/test_orch_deadline_checkpoint.py` run a real
`DagRuntime` against a temporary git repository and pass. Three of them (the owned
ignored file, the recorded failure and the bounded event fields) fail against the
first version of this change, which re-added owned paths without `-f`; there, an
owned ignored file made git exit 1 and the whole checkpoint was skipped silently.
Four more (a cancel during verification, a deletion in the worker's own commit, a
worker's own commit, a non-ASCII path) fail against the second version; a Dec 16
review reproduced the first two. Five more (a stale index lock, an uncommitted rename,
a name git quotes, a node with two dependencies, a deadline during salvage) fail
against the third version; a second review on Dec 16 reproduced each. Four more (a
quarantined checkout left unrecorded, a lock newer than the deadline, a lock removed
with nothing else saved, a change list past the git output limit) fail against the
fourth version; a third review reproduced the last. Three more (a lock taken by a git
while the cancel killed it, a list cut exactly at an entry boundary, unowned churn
hiding the owned names) fail against the fifth version; a fourth review reproduced
each.

INFERRED: real worker executors stop their process group when the node task is
cancelled, so no worker is still writing when the checkpoint runs. The tests use a
scripted worker.

NOT AVAILABLE: a live run on the operator's installed main that hits its deadline,
tracked as a post-merge task.

## Acceptance criteria
- A run that hits its deadline leaves one commit per in-flight node, on that node's
  branch, holding only the node's changed owned files, owned ignored files included.
- Each checkpoint, and each failed checkpoint, is a `checkpoint` event in the log.
- Delivery still refuses the BLOCKED run (`RUN_NOT_COMPLETE`).
