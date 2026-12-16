# Spec Delta

## ADDED Requirements

### Requirement: The run deadline checkpoints each in-flight node's owned files
When a run reaches its deadline, the system SHALL cancel each in-flight node, wait for
it to stop, and then commit that node's changed owned files on the node's own branch
in the node's worktree. The system SHALL NOT commit a file the node does not own, and
SHALL NOT push, merge or move any other branch. An owned file that the normal path
would commit, including an owned file that is git-ignored or whose name git would
quote (non-ASCII, a double quote, a tab), SHALL be committed, and an uncommitted rename
between owned paths SHALL keep both halves. A node cancelled after its worker returned
(verification, lint autofix, review, repo gates) or while a failed attempt is being
salvaged SHALL be checkpointed the same way. An owned file the worker already deleted
in its own commit SHALL NOT make the checkpoint fail, and neither SHALL an
`index.lock` left in the checkout by a git process the cancel killed, even one that
took the lock while it was being killed. A lock dated after every cancelled node task
ended SHALL be left in place and the failure recorded. A checkout quarantined under ADR-056 (a `<worktree>.containment` marker)
SHALL NOT be touched, and the kept checkout SHALL be recorded as
`acp_worker_quarantined`. What is committed SHALL NOT depend on a listing of changed
files, so a node with a long change list is checkpointed whole.

#### Scenario: Owned work at the deadline
- **WHEN** node `a`, owning `a.txt`, has written `a.txt` and the run reaches its deadline
- **THEN** the run ends BLOCKED with reason `run deadline exceeded`
- **AND** branch `verdict/run-<run>/a-a1` has a commit containing `a.txt`

#### Scenario: Unowned file in the worktree
- **WHEN** node `a`, owning only `a.txt`, has also written `stray.txt`
- **THEN** the checkpoint commit contains `a.txt` and not `stray.txt`

#### Scenario: Owned ignored file
- **WHEN** node `a` owns `a.txt` and `build/out.txt`, `build/` is git-ignored, and both are written
- **THEN** the checkpoint commit contains both files

#### Scenario: Cancelled during verification
- **WHEN** node `a`'s worker has returned and its verification command is still running at the deadline
- **THEN** branch `verdict/run-<run>/a-a1` has a commit containing `a.txt`

#### Scenario: Owned file deleted in the worker's own commit
- **WHEN** the worker deleted the owned `old.txt` in its own commit and left `a.txt` uncommitted
- **THEN** the checkpoint commit contains `a.txt`, the branch head has no `old.txt`, and no error is recorded

#### Scenario: Quarantined checkout
- **WHEN** node `a`'s checkout carries an ADR-056 `<worktree>.containment` marker at the deadline
- **THEN** nothing in that checkout is staged, committed or unlocked, no `checkpoint` event is recorded, and one `acp_worker_quarantined` event records the kept checkout

#### Scenario: Long change list
- **WHEN** node `a`, owning `many`, has written 100 files under `many` whose names together exceed the 4000 characters the git runner keeps
- **THEN** the checkpoint commit contains all 100 files and the event has `evidence_truncated` true

#### Scenario: Several nodes in flight
- **WHEN** nodes `a` and `b` are both running at the deadline
- **THEN** each node's branch gets its own checkpoint commit holding only its own files

### Requirement: Each checkpoint is recorded in the event log
The system SHALL record one `checkpoint` event per checkpointed node, carrying the
attempt, the commit SHA, the owned paths it holds against the checkout's base (at most
50, with `file_count`, the true count, and `evidence_truncated`, true whenever fewer
names are shown than counted), a `worker_committed` flag, a `stale_index_lock_removed` flag
and an `error` field. `worker_committed` SHALL be true when the branch head differs
from the commit the checkout was created on. When the worker's own commit already holds every owned change,
the event SHALL record the branch head without a new commit. A checkpoint that fails
SHALL be recorded with an empty SHA and the redacted error, and SHALL NOT change the
run's BLOCKED outcome. A node with no changed owned files SHALL get no commit, and no
event unless a stale lock was removed from its checkout.

#### Scenario: Successful checkpoint
- **WHEN** a checkpoint commit is made for node `a`
- **THEN** the `checkpoint` event for `a` has `sha` equal to the branch head and an empty `error`

#### Scenario: Worker committed its own work
- **WHEN** the worker committed `a.txt` itself and nothing owned is left uncommitted
- **THEN** the `checkpoint` event for `a` has `sha` equal to the branch head and `worker_committed` true

#### Scenario: Failed checkpoint
- **WHEN** git cannot write in node `a`'s worktree at the deadline
- **THEN** the `checkpoint` event for `a` has an empty `sha` and a non-empty `error`
- **AND** the run still ends BLOCKED with reason `run deadline exceeded`

#### Scenario: The event names owned files despite unowned churn
- **WHEN** node `a`, owning `a.txt`, has written `a.txt` and 200 unowned files whose names together exceed the 4000 characters the git runner keeps
- **THEN** the checkpoint commit holds only `a.txt`, and the event lists `a.txt` with `file_count` 1 and `evidence_truncated` false

### Requirement: Delivery still refuses a run that ended at its deadline
The system SHALL keep refusing delivery of a run whose `run_finished` outcome is not
COMPLETE, whether or not the run made checkpoint commits.

#### Scenario: Checkpointed deadline run
- **WHEN** delivery is planned for a run that ended BLOCKED at its deadline after checkpointing a node
- **THEN** delivery is refused with `RUN_NOT_COMPLETE`
