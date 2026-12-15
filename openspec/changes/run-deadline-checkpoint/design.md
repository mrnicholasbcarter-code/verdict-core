# Design: run deadline checkpoint

## Context
- The run loop checks the deadline at the top of each pass. On expiry it cancels the
  pending node tasks, waits for them, and finishes the run BLOCKED with reason
  `run deadline exceeded`.
- A cancelled attempt keeps its worktree, `run_dir/worktrees/<node>-a<attempt>`, on
  branch `verdict/run-<run>/<node>-a<attempt>`. Cancellation does not remove it.
- `Git.changed_files` stages the deliverable the way the normal path does: `add -A`
  with tool byproducts excluded, then owned ignored files force-added after its
  symlink, regular-file and credential checks. It does not filter by ownership.

## Goals / Non-Goals
Goals: no owned work is lost when a run ends at its deadline, and the log says where
it is. Non-goals: restoring a checkpoint in a later run, delivering it, and nodes
that are between attempts at the deadline (their partial files are already in the
run's salvage directory).

## Decisions
- The checkpoint runs after the cancelled tasks are awaited, so no cancelled worker
  is still writing through the runtime.
- It stages with `changed_files`, keeps only the paths the node owns (`_is_owned`
  over `_safe_owned_set`, the same helpers salvage uses), resets the index and
  re-adds exactly those paths with `-f`. `-f` is required: without it git refuses an
  owned ignored file that `changed_files` already accepted, and the whole checkpoint
  fails. Because only paths `changed_files` staged are re-added, nothing it refused
  can enter.
- It commits only when something is staged against the branch head, with the same
  local identity and `--no-verify` as `Git.commit_all`.
- It never raises. A failure is recorded on the `checkpoint` event (`sha` empty,
  `error` redacted and cut to 300 characters) so it cannot hide the BLOCKED result
  and is not silent.
- The event's file list is bounded like the `salvage` event's: `files` (at most 50),
  `file_count` and `evidence_truncated`.

## Test strategy
`tests/test_orch_deadline_checkpoint.py` runs a real `DagRuntime` on a temporary git
repository with a scripted worker. The deadline fires only once every node has
written its files, so the tests do not race the wall clock. Cases: the owned file is
committed on the node branch; an unowned file is not; the event records the branch
SHA; an owned ignored file is committed with the rest; two in-flight nodes each get
their own checkpoint; a failed checkpoint (a held `index.lock`) is recorded and the
run stays BLOCKED; delivery refuses the real checkpointed run.

## Risks / Trade-offs
- The checkpoint runs one node at a time after the cancel, so a slow git call adds to
  the time between the deadline and the BLOCKED result. Each git call keeps
  `Git.call`'s own timeout.
- A worker that committed its own work leaves nothing staged against the branch
  head; the checkpoint then makes no commit and records no event, because that head
  may also hold files the node does not own.

## Security / trust implications
The commit is local to the run's worktree and is never pushed. Only paths that
`changed_files` accepted are re-added, so its refusals (symlinks, credential-shaped
content, byproducts) still hold. The recorded error is passed through `redact_text`.

## Routing / context / memory implications
None. Selection, admission and route health are untouched.

## Migration / rollback
A new event type and a new code path at the deadline only. Reverting the change
removes both; existing run logs stay readable.

## ADR impact
None. ADR-036's BLOCKED outcome at the deadline and the delivery gate are unchanged.
