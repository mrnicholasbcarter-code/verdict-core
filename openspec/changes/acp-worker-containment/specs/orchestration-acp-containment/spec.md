# Spec Delta

## ADDED Requirements

### Requirement: An ACP agent runs under a subreaper supervisor

On Linux the ACP client SHALL start every ACP agent as the child of a supervisor process, never directly. The supervisor SHALL use only the Python standard library, SHALL mark itself a child subreaper with `prctl(PR_SET_CHILD_SUBREAPER, 1)` before it starts the agent, and SHALL give the agent the client's stdio, environment and working directory. The supervisor's control and status pipes SHALL NOT be passed to the agent. When the agent exits, or the control pipe carries "kill" or reaches end of file, the supervisor SHALL repeatedly send SIGKILL by pid to each of its own unreaped children and reap them, until `waitpid(-1)` reports ECHILD or 3 seconds have passed. It SHALL exit 0 only after ECHILD, SHALL exit 71 when a child survives the sweep, and SHALL report the agent's exit status on its status pipe.

#### Scenario: The sweep signals only the supervisor's own children

- **WHEN** the sweep runs with an injected child listing and an injected kill
- **THEN** every pid it signals is in the listing it was given, and it signals no other pid

#### Scenario: End of file on the control pipe starts the sweep

- **WHEN** the client process that holds the control pipe dies while the agent and a helper are running
- **THEN** the supervisor sees end of file, kills and reaps the agent and the helper, and exits 0 after ECHILD

#### Scenario: A child that survives the sweep is reported

- **WHEN** a child of the supervisor is still present after the 3 second sweep
- **THEN** the supervisor exits 71, not 0

### Requirement: Every descendant of the agent is gone when a turn returns

When `run_turn` returns, on every exit path (the agent ending the turn, the turn deadline, the awaiting task cancelled once or repeatedly, the agent already exited and reaped before shutdown, the awaiting task cancelled during spawn), no descendant of the agent SHALL be alive, or the turn's result SHALL say that cleanup is unverified (`contained` is false). A descendant includes a process in the agent's process group, a process that called `setsid`, and a process that was double-forked. A process started through another daemon (for example `docker` or `systemd-run`) is not a descendant, and this requirement does not cover it.

#### Scenario: A helper in the agent's group

- **WHEN** the agent starts a helper in its own process group that sleeps for 30 seconds and writes a file after 1 second, and the agent exits at once
- **THEN** after `run_turn` returns, the helper's `/proc/<pid>` entry is absent, the file was never written, and the result has `contained` true

#### Scenario: A helper that called setsid

- **WHEN** the agent starts the same helper in a new session with `setsid` and exits at once
- **THEN** after `run_turn` returns, the helper's `/proc/<pid>` entry is absent, the file was never written, and the result has `contained` true

#### Scenario: A double-forked helper

- **WHEN** the agent starts the same helper through a double fork, so that the helper's parent exits first, and the agent exits at once
- **THEN** after `run_turn` returns, the helper's `/proc/<pid>` entry is absent, the file was never written, and the result has `contained` true

#### Scenario: The deadline path

- **WHEN** the turn deadline passes while the agent and a `setsid` helper are still running
- **THEN** after `run_turn` returns, neither the agent nor the helper is alive

#### Scenario: Cancel during spawn

- **WHEN** the awaiting task is cancelled while the supervisor is being started
- **THEN** the cleanup still runs through the supervisor, and once it ends no descendant of the agent is alive

### Requirement: The ACP client sends no process-group signal

The ACP client SHALL NOT call `os.killpg`, and SHALL NOT signal a process group by any other means, on any path. The only signal it MAY send is SIGKILL to the supervisor alone, through a pidfd opened right after the supervisor was spawned and checked to be the client's child, and only when the supervisor has not exited within the client's bound. There SHALL be no fallback to group signalling when the supervisor is unavailable.

#### Scenario: No group signal on any path

- **WHEN** `os.killpg` is patched in the client process to raise, and a turn runs to its normal end, to its deadline, through repeated cancellation, with the agent already reaped before shutdown, and with cancellation during spawn
- **THEN** `os.killpg` is called zero times on every path

#### Scenario: Only the supervisor is ever signalled

- **WHEN** the targets of `os.kill` and `signal.pidfd_send_signal` in the client process are recorded across those paths
- **THEN** there are none, or the only target is the supervisor

#### Scenario: A bystander survives

- **WHEN** a `sleep` process in its own session, not started by the agent, runs during the turn
- **THEN** it is still alive after `run_turn` returns

### Requirement: ACP shutdown is bounded

Shutdown of an ACP turn SHALL end within a stated bound: the polite exit grace, plus the client's bound for the supervisor to exit, plus the pipe-drain bounds. The `acp-client` spec SHALL state this total as a number for the default graces. Shutdown SHALL NOT use `asyncio.to_thread` or the loop's default executor. After the bounded drain the client SHALL close its read ends of the agent's pipes, even when a surviving process still holds their write ends.

#### Scenario: Saturated default executor

- **WHEN** the loop's default executor is a one-thread pool occupied by a blocked task, and a turn shuts down
- **THEN** shutdown returns within the stated bound

#### Scenario: A supervisor that never exits

- **WHEN** the supervisor does not exit after the control pipe says "kill" and is closed
- **THEN** the client sends SIGKILL to the supervisor through its pidfd, and `run_turn` returns within the client's bound with `contained` false

#### Scenario: A survivor holds the pipes

- **WHEN** a process still holds the write ends of the agent's stdout or stderr after the agent is gone
- **THEN** the client stops draining after the drain bound and closes its read ends, and `run_turn` returns

### Requirement: An ACP attempt is refused where containment cannot be set up

When the supervisor cannot be set up, the ACP attempt SHALL be refused before the agent starts, with a typed failure of kind `containment_unavailable`. On a platform that is not Linux the client SHALL refuse before it starts any process. When `prctl` fails, or `ctypes` cannot load it, the supervisor SHALL exit 70 without starting the agent. The ACP executor SHALL turn this failure into a not-ok terminal whose error starts `containment_unavailable:`.

#### Scenario: Not Linux

- **WHEN** `run_turn` is called and `sys.platform` is not Linux
- **THEN** it returns a `containment_unavailable` failure and no process was started

#### Scenario: prctl fails

- **WHEN** the supervisor's `prctl` call is forced to fail through an environment switch that only the supervisor reads
- **THEN** the supervisor exits 70, `run_turn` returns a `containment_unavailable` failure, the agent never started, and the client sent no signal to any process group

### Requirement: Unverified cleanup fails the attempt and quarantines its checkout

When a turn's result has `contained` false, the ACP executor SHALL return a not-ok terminal whose error starts `containment_unverified:` and which marks the checkout for quarantine, even when the turn itself ended well. For such a terminal the runtime SHALL NOT save files from that attempt's worktree to the node's salvage directory, SHALL NOT remove that worktree, and SHALL emit a `checkout_quarantined` event that names the node, the attempt and the worktree path. A retry of the node SHALL start in a new worktree and SHALL take no file from the quarantined one.

#### Scenario: A successful turn with unverified cleanup fails

- **WHEN** the agent ends its turn normally but the result has `contained` false
- **THEN** the executor's terminal is not ok, its error starts `containment_unverified:`, and it marks the checkout for quarantine

#### Scenario: The retry takes nothing from the quarantined checkout

- **WHEN** an attempt that changed an owned file ends with its checkout marked for quarantine, and the node is retried
- **THEN** the changed file is not in the node's salvage directory and not in the retry's worktree, the quarantined worktree is still on disk, and one `checkout_quarantined` event names it

### Requirement: ACP stays opt-in until containment is proven live

The default worker executor SHALL stay the OpenCode executor, and the ACP executor SHALL be chosen only by explicit option, until this change is built and its live check on merged main has passed.

#### Scenario: The default is unchanged

- **WHEN** the worker executor registry is asked for its default
- **THEN** it names the OpenCode executor, not the ACP executor
