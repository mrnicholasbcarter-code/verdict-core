# Design: run deadline checkpoint

## Context
- The run loop checks the deadline at the top of each pass. On expiry it cancels the
  pending node tasks, waits for them, and finishes the run BLOCKED with reason
  `run deadline exceeded`.
- An attempt's worktree is `run_dir/worktrees/<node>-a<attempt>`, on branch
  `verdict/run-<run>/<node>-a<attempt>`. A cancel while the worker runs leaves it in
  place. After the worker returns (verify, lint autofix, review, repo gates), the
  attempt's cleanup removes it as the cancelled task unwinds.
- `Git.changed_files` stages the deliverable the way the normal path does: `add -A`
  with tool byproducts excluded, then owned ignored files force-added after its
  symlink, regular-file and credential checks. It does not filter by ownership, and
  it lists changes against the node base, not the branch head.

## Goals / Non-Goals
Goals: no owned work is lost when a run ends at its deadline, and the log says where
it is. Non-goals: restoring a checkpoint in a later run, delivering it, and nodes
that are between attempts at the deadline (their partial files are already in the
run's salvage directory).

## Decisions
- The checkpoint runs after the cancelled tasks are awaited, so no cancelled worker
  is still writing through the runtime.
- The run loop sets `_deadline_reached` (and notes the time) before it cancels the
  nodes. The attempt's cleanup and the failure path's cleanup then leave the checkout
  in place, so a node cancelled after its worker returned, or while a failed attempt
  is being salvaged, is checkpointed too. Other cancels (operator cancel, shutdown)
  still remove it.
- A checkout with an ADR-056 quarantine marker is skipped before any git command:
  its worker is not proven gone, and ADR-056 says nothing writes there. The kept
  checkout is recorded as `acp_worker_quarantined`, because a cancelled attempt never
  reaches the attempt's own quarantine check. This builds on PR 1594 (#1452), which
  merges first.
- The deadline instant for lock checks is taken once every cancelled node task has
  ended. The runner kills a cancelled child's process group and waits for it, so an
  `index.lock` in the checkout's git directory older than that instant was left by a
  git process that is gone (including one that took the lock while it was being
  killed), and would fail every add. It is removed and the event says so
  (`stale_index_lock_removed`), even when nothing else is saved. A lock dated after
  that instant may belong to a live process, so it is left in place and the failure
  is recorded.
- The base is the commit the checkout was created on, recorded on `NodeRun` when the
  attempt starts. Recomputing `_node_base` at the deadline would build a fresh merge
  commit for a node with several dependencies, so `worker_committed` would read true
  for a worker that committed nothing.
- It stages with `changed_files`, which stages the deliverable as the normal path
  does (`add -A`, then owned ignored files force-added after its checks). It then
  unstages every path the node does not own with one `git reset -- :/` that excludes
  the owned paths by pathspec. Owned entries keep exactly what `changed_files` staged,
  so nothing it refused can enter, both owned halves of a rename stay, and an owned
  file the worker deleted in its own commit is never named.
- Nothing that decides what is committed reads a file list: the git runner keeps only
  the last 4000 characters of output, so a long list is cut. Whether owned work exists
  is `git diff --cached --quiet <base> -- <owned paths>`, and whether there is
  anything new to commit is `git diff --cached --quiet`.
- `changed_files` reads git with `-z`, so every path comes back as itself (git
  otherwise quotes non-ASCII names and names with a double quote or a tab, and the
  quoted form fails the ownership check).
- The event's list is read after unstaging, limited to the owned paths, with
  `--no-renames`, so the event names both halves of a rename and unowned churn cannot
  push owned names out of it; the normal path keeps rename pairing. The list feeds
  the event only. When it may have been cut, its first entry is dropped. The count
  comes from `--shortstat`, which is never long enough to be cut, and
  `evidence_truncated` is set whenever the event shows fewer names than the count.
- A worker that committed on its own sets `worker_committed` on the event (branch
  head differs from the base). When nothing is left to stage, its commit is the
  checkpoint and the event records the branch head; that commit was not filtered by
  ownership, which the flag makes visible.
- It commits only when owned work exists and something is staged against the branch
  head, with the same local identity and `--no-verify` as `Git.commit_all`.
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
run stays BLOCKED; delivery refuses the real checkpointed run; a node cancelled
while its verification hangs keeps its work; an owned file deleted in the worker's
own commit does not fail the checkpoint; a worker's own commit with nothing left is
recorded with `worker_committed`; a non-ASCII owned path and one git would quote are
committed; a stale `index.lock` is removed; an uncommitted rename keeps both halves;
a node with two dependencies is not marked `worker_committed`; a deadline during the
salvage of a failed attempt keeps the work; a quarantined checkout is left untouched
and recorded; a lock newer than the deadline is left and the failure recorded; a
removed lock is recorded with nothing else to save; a change list past the output
limit is committed whole.

## Risks / Trade-offs
- The checkpoint runs one node at a time after the cancel, so a slow git call adds to
  the time between the deadline and the BLOCKED result. Each git call keeps
  `Git.call`'s own timeout.
- A worker's own commit may hold files the node does not own. The checkpoint does
  not rewrite it; `worker_committed` marks the event so a reader knows.
- `changed_files` reads git output through the runner, which keeps the last 4000
  characters. The checkpoint no longer depends on that list, but the normal path's
  ownership check still does; that is not changed here.
- Removing a stale lock relies on the runner having stopped each child's process
  group. A worker child in its own session could outlive it; ADR-056's marker, once
  the executor writes it, is what keeps such a checkout untouched. A lock's age is
  read from wall-clock time, so a clock step at the deadline could misjudge it.
- `GIT_LITERAL_PATHSPECS` set in the controller's environment turns the pathspecs into
  plain names, so the checkpoint finds no owned work and saves nothing (it never
  commits an unowned file). The runner does not clear it; not changed here.

## Security / trust implications
The commit is local to the run's worktree and is never pushed. Owned entries keep
only what `changed_files` staged, so its refusals (symlinks, credential-shaped
content, byproducts) still hold. The recorded error is passed through `redact_text`.

## Routing / context / memory implications
None. Selection, admission and route health are untouched.

## Migration / rollback
A new event type and a new code path at the deadline only. Reverting the change
removes both; existing run logs stay readable.

## ADR impact
None. ADR-036's BLOCKED outcome at the deadline and the delivery gate are unchanged.
