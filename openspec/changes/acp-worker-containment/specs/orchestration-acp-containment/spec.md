# Spec Delta

## ADDED Requirements

### Requirement: An ACP agent runs only inside its attempt's own cgroup scope

On Linux the ACP client SHALL start every ACP agent inside a transient cgroup v2 scope created for that attempt alone, with a unit name that contains a 128-bit random token. The agent SHALL run no code outside the scope. A gate process inside the scope SHALL report its own cgroup path to the client and SHALL exec the agent only after it receives `go` from the client. The client SHALL send `go` only after it has checked all of the following:

- the reported path's last component is the attempt's unit name;
- the path differs from the client's own cgroup;
- the directory exists, and the client has recorded its device and inode;
- `cgroup.kill` exists and is writable;
- `cgroup.events` is readable.

On end of file or any input other than `go`, the gate SHALL exit 70 without starting the agent.

#### Scenario: The agent starts only after go

- **WHEN** the gate has reported `ready` and the client has not yet written `go`
- **THEN** no agent process exists, and when the client closes the control pipe instead, the gate exits 70 and the agent never starts

#### Scenario: A scope that fails a check is refused

- **WHEN** the gate reports a path whose last component is not the attempt's unit, or the scope has no writable `cgroup.kill`
- **THEN** the client does not write `go`, the agent never starts, and the outcome is `containment_unavailable`

### Requirement: Every descendant of the agent is gone when a turn returns

When `run_turn` returns, on every exit path, either no descendant of the agent SHALL be alive and the result's `containment` is `verified`, or the result's `containment` SHALL be `unverified`. The exit paths are: the agent ending the turn, the turn deadline, the awaiting task cancelled once or repeatedly, the agent exiting by itself before shutdown, and the awaiting task cancelled during spawn.

A descendant includes a process in the agent's process group, a process that called `setsid`, and a process that was double-forked. Not covered:

- a process started through another daemon (for example `docker` or `systemd-run`);
- a same-uid process that deliberately migrates itself out of the scope.

Tests that expect `verified` SHALL prove that each helper existed before shutdown began.

#### Scenario: Helpers that existed are gone

- **WHEN** the agent starts one helper in its own process group, one in a new session through `setsid`, and one through a double fork, each helper writes a readiness file once it runs in its final form, the test sees all three readiness files, and the turn then ends normally
- **THEN** after `run_turn` returns, `containment` is `verified`, no helper's `/proc/<pid>` entry exists, no helper wrote the file it writes after 1 second, and the scope's directory is gone or reports `populated 0`

#### Scenario: The deadline path

- **WHEN** the turn deadline passes after the same three helpers reported ready
- **THEN** after `run_turn` returns, `containment` is `verified` and none of the helpers is alive

#### Scenario: Cancellation, checked apart from the propagated cancel

- **WHEN** the awaiting task is cancelled, once and then again, after the helpers reported ready
- **THEN** `CancelledError` propagates to the caller, and separately the containment record says `verified`, no helper is alive, and the attempt's marker is deleted

### Requirement: The ACP client signals no process or group by number

On ACP paths the ACP client SHALL NOT call `os.killpg`, `os.kill`, `signal.pidfd_send_signal`, `asyncio.subprocess.Process.kill` or `Process.terminate`. Processes SHALL be ended only by writing `1` to the scope's `cgroup.kill`. There SHALL be no fallback to group signalling.

#### Scenario: No signal on any path

- **WHEN** those five calls are patched in the client process to raise and record, and turns run to their normal end, to their deadline, through repeated cancellation, with the agent exiting first, and with cancellation during spawn
- **THEN** each of them is called zero times on every path

#### Scenario: A bystander survives

- **WHEN** a process in its own session that the agent did not start runs during the turn
- **THEN** it is still alive after `run_turn` returns

### Requirement: ACP shutdown is bounded

Shutdown SHALL end within a stated bound: the polite exit grace, plus the kill bound, plus the pipe-drain bound, plus the reap bound. On the refusal path it SHALL also include the spawn bound. The `acp-client` spec SHALL state this total as a number for the default graces. Shutdown SHALL run as exactly one cleanup task per turn, shielded from cancellation. It SHALL NOT use `asyncio.to_thread` or the loop's default executor. It SHALL NOT wait without a bound on stdio end of file or on `Process.wait`. The end of the agent's processes SHALL be learned from the scope's `cgroup.events`, not from stdio end of file.

#### Scenario: Saturated default executor

- **WHEN** the loop's default executor is a one-thread pool occupied by a blocked task, and a turn shuts down
- **THEN** shutdown returns within the stated bound

#### Scenario: Cleanup that never empties

- **WHEN** the scope's `cgroup.events` stays at `populated 1` after `cgroup.kill` was written (forced with a fake cgroup directory)
- **THEN** `run_turn` returns within the stated bound with `containment` `unverified`

### Requirement: An ACP attempt is refused, as one distinct outcome, where containment cannot be set up

The ACP attempt SHALL be refused before the agent runs when any of these holds:

- the platform is not Linux;
- `systemd-run` is missing or fails to create the scope;
- the gate does not report `ready` within the spawn bound;
- a check in the scope requirement fails.

The outcome SHALL be `containment_unavailable` only when the agent provably never started (the gate never received `go`) and whatever did start is verified gone. Otherwise the outcome SHALL be `unverified`.

For `containment_unavailable`, the ACP executor SHALL return a not-ok terminal whose error starts `containment_unavailable:` and SHALL delete the attempt's marker. The recovery classifier SHALL map that prefix to BLOCK with no route cooldown, and the runtime SHALL NOT retry the node on another route or quarantine its checkout.

#### Scenario: No user manager

- **WHEN** `systemd-run --user` cannot reach a user manager (forced with a fake `systemd-run` that exits non-zero)
- **THEN** the outcome is `containment_unavailable`, the agent's readiness file never appears, no marker is left, the node ends BLOCKED with no route cooldown, and no `checkout_quarantined` event is emitted

#### Scenario: Not Linux

- **WHEN** `run_turn` is called and `sys.platform` is not Linux
- **THEN** it returns `containment_unavailable` and starts no process

#### Scenario: Unverified wins over unavailable

- **WHEN** a check fails after `ready`, and the scope that held the gate cannot be verified empty within the kill bound
- **THEN** the outcome is `unverified`, not `containment_unavailable`

### Requirement: Unverified cleanup fails the attempt and leaves a quarantine marker

Before the client starts anything, the ACP executor SHALL write a marker file `<worktree path>.containment` beside the attempt's worktree, with state `pending`. It SHALL delete the marker only when the outcome is `verified` or `containment_unavailable`. When the outcome is `unverified`, it SHALL set the marker's state to `unverified` and SHALL return a not-ok terminal whose error starts `containment_unverified:`, even when the turn itself ended well. On `CancelledError` it SHALL apply the same rule from the turn's containment record, and SHALL keep the marker when the record is missing, before re-raising. The recovery classifier SHALL give `containment_unverified:` no route cooldown and SHALL allow a retry on the node's attempt budget.

#### Scenario: A successful turn with unverified cleanup fails

- **WHEN** the agent ends its turn normally but the outcome is `unverified`
- **THEN** the executor's terminal is not ok, its error starts `containment_unverified:`, and the marker exists with state `unverified`

#### Scenario: Cancellation keeps the marker without a record

- **WHEN** the executor's task is cancelled before the turn produced a containment record
- **THEN** `CancelledError` propagates and the marker still exists

### Requirement: The runtime never removes, salvages or reuses a quarantined worktree

When `<worktree path>.containment` exists, the runtime SHALL apply all of the following:

- `Git.remove_worktree` SHALL leave the worktree in place;
- `DagRuntime._fail` SHALL NOT save files from it to the node's salvage directory;
- `Git.add_worktree` SHALL refuse that path, so that no attempt runs in it;
- `DagRuntime._attempt` SHALL emit one `checkout_quarantined` event naming the node, the attempt and the worktree path.

This SHALL hold on every way an attempt ends: a terminal, the `worker_blocked:` rebuild of a terminal, an exception, and a cancellation that produces no terminal. A retry SHALL start in a new worktree and SHALL take no file from the quarantined one. Without a marker the runtime SHALL behave as before.

#### Scenario: The retry takes nothing from the quarantined worktree

- **WHEN** an attempt that changed an owned file ends with its marker present, and the node is retried
- **THEN** the changed file is in neither the salvage directory nor the retry's worktree, the quarantined worktree is still on disk, and one `checkout_quarantined` event names it

#### Scenario: Cancellation without a terminal

- **WHEN** the executor's task is cancelled while a marker exists for its worktree
- **THEN** after the cancellation has propagated, the worktree is still on disk and no later attempt runs in it

#### Scenario: A worker_blocked rebuild keeps the quarantine

- **WHEN** an ok terminal is rebuilt into a `worker_blocked:` failure while the attempt's marker exists
- **THEN** the worktree is kept and no salvage is saved from it

### Requirement: ACP stays opt-in until containment is proven live

The default worker executor SHALL stay the OpenCode executor. The ACP executor SHALL be chosen only by explicit option until this change is built and its live check on merged main has passed.

#### Scenario: The default is unchanged

- **WHEN** the worker executor registry is asked for its default
- **THEN** it names the OpenCode executor, not the ACP executor
