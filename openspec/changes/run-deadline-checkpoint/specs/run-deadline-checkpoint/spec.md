# Spec Delta

## ADDED Requirements

### Requirement: The run deadline checkpoints each in-flight node's owned files
When a run reaches its deadline, the system SHALL cancel each in-flight node, wait for
it to stop, and then commit that node's changed owned files on the node's own branch
in the node's worktree. The system SHALL NOT commit a file the node does not own, and
SHALL NOT push, merge or move any other branch. An owned file that the normal path
would commit, including an owned file that is git-ignored, SHALL be committed.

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

#### Scenario: Several nodes in flight
- **WHEN** nodes `a` and `b` are both running at the deadline
- **THEN** each node's branch gets its own checkpoint commit holding only its own files

### Requirement: Each checkpoint is recorded in the event log
The system SHALL record one `checkpoint` event per checkpointed node, carrying the
attempt, the commit SHA, the committed paths (at most 50, with `file_count` and
`evidence_truncated`) and an `error` field. A checkpoint that fails SHALL be recorded
with an empty SHA and the redacted error, and SHALL NOT change the run's BLOCKED
outcome. A node with no changed owned files SHALL get no commit and no event.

#### Scenario: Successful checkpoint
- **WHEN** a checkpoint commit is made for node `a`
- **THEN** the `checkpoint` event for `a` has `sha` equal to the branch head and an empty `error`

#### Scenario: Failed checkpoint
- **WHEN** git cannot write in node `a`'s worktree at the deadline
- **THEN** the `checkpoint` event for `a` has an empty `sha` and a non-empty `error`
- **AND** the run still ends BLOCKED with reason `run deadline exceeded`

### Requirement: Delivery still refuses a run that ended at its deadline
The system SHALL keep refusing delivery of a run whose `run_finished` outcome is not
COMPLETE, whether or not the run made checkpoint commits.

#### Scenario: Checkpointed deadline run
- **WHEN** delivery is planned for a run that ended BLOCKED at its deadline after checkpointing a node
- **THEN** delivery is refused with `RUN_NOT_COMPLETE`
