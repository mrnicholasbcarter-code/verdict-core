# Spec Delta

## ADDED Requirements

### Requirement: An ACP agent starts directly inside its attempt's own systemd scope

On Linux the ACP client SHALL start every ACP agent with `systemd-run --user --scope --quiet`, with a unit name `verdict-acp-<token>.scope` whose 128-bit random token is chosen before the spawn, and without `--collect`. The agent SHALL be the launcher's own process: the client SHALL pass no inherited descriptor other than the agent's stdin, stdout and stderr, and SHALL run no gate, helper or wrapper process between the client and the agent except `/usr/bin/env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS -u INVOCATION_ID --`, which executes the agent in the same process. The first instruction of the agent SHALL run inside the named scope. The client SHALL pass `--expand-environment=no` when `systemd-run --help` lists that option. It SHALL refuse the attempt as `unavailable` (a `containment_unavailable:` terminal, spawning nothing) only when the `--help` check fails or times out, or when `systemctl --version` reports 254 or newer and the option is not listed. The client SHALL pass `--property=OOMPolicy=continue` when `systemctl --version` is 253 or newer, and SHALL NOT pass it on 249. On systemd 249, which never lists the option and does not expand `$` or `%` in `--scope` argv, the attempt SHALL proceed with literal argv.

#### Scenario: The agent is the launcher and is in the scope from its first instruction

- **WHEN** the production argv builder starts a program that records its pid and `/proc/self/cgroup`, then echoes a line from stdin
- **THEN** the recorded pid equals the pid of the process the client spawned, the recorded cgroup ends in the attempt's unit name, and the echoed line reaches the client's stdout

#### Scenario: Arguments are not expanded

- **WHEN** the agent is started with the argument `$HOME` and with the argument `%h`
- **THEN** the program receives the characters `$HOME` and `%h` unchanged

#### Scenario: A failed launch runs nothing

- **WHEN** `systemd-run` cannot reach the user manager, the unit name already exists, or the executable is missing
- **THEN** no agent code runs, and the attempt's outcome follows the three cases of "An attempt ends in exactly one of three cases"

### Requirement: Cleanup acts and verifies by unit name only

The client SHALL end an attempt's processes by `systemctl --user kill --signal=SIGKILL <unit>` followed by `systemctl --user stop --no-block <unit>`, repeated about every 100 ms until the launcher process has been reaped, and SHALL read the result by `systemctl --user show <unit> -p LoadState -p ActiveState -p Result -p ControlGroup -p InvocationID`. It SHALL send no signal to any process number, directly or through a process handle (every `systemctl` call SHALL bound itself with `timeout -k` and be waited for by polling its return code), SHALL never cancel a task that owns a subprocess (the spawn task in particular), and SHALL NOT open or compare a cgroup path, a device or an inode. The client SHALL record the unit's `InvocationID` at the first `show` after the ACP `initialize` request has been answered, and SHALL read evidence only from a unit with that `InvocationID`; a unit of the same name with another `InvocationID` SHALL NOT be killed by the client once that ID has been read, and SHALL be read as unverified. Cleanup SHALL be **verified** only when the launcher has been reaped (`returncode is not None`) and two reads at least 200 ms apart both show `LoadState=not-found`. `ActiveState=inactive` with `Result=success` SHALL NOT be evidence of absence, and SHALL NOT by itself fix the verdict either: while the unit is loaded and shows no failure evidence (`active`, `deactivating`, or `loaded`/`inactive`/`success`) the client SHALL keep reading, repeating `kill` and `stop`, until two `not-found` reads or the deadline. The verdict SHALL be latched `unverified` by failure evidence only, which is exactly: `ActiveState=failed`; a `Result` other than `success`; an `InvocationID` other than the recorded one; a `systemctl` error other than "not loaded", or a `systemctl` timeout; or the deadline. A later `not-found` read SHALL NOT make a latched verdict verified. The client SHALL run `reset-failed` only after the verdict is recorded, only on a unit that is `failed` with an empty `ControlGroup`, and never on a unit with a non-empty `ControlGroup`; `reset-failed` SHALL NOT clear a quarantine marker. The guarantee covers the named scope's cgroup tree and no process outside it.

#### Scenario: Escaped helpers inside the scope are ended

- **WHEN** the agent has started a `setsid` helper and a double-forked helper and then the turn ends
- **THEN** after cleanup the unit reads `not-found` twice, no process of the attempt is alive, and the result says contained

#### Scenario: A scope that ended failed is not verified

- **WHEN** the unit's final state is `failed` with `Result=timeout`
- **THEN** the cleanup is unverified, the marker stays, and the client does not run `reset-failed` while the unit's `ControlGroup` is non-empty

#### Scenario: reset-failed does not hide a populated scope

- **WHEN** a failed scope still has live processes and `reset-failed` has turned it into `inactive` with `Result=success`
- **THEN** the unit is still read as unverified at the deadline, because it is loaded and never reaches `not-found`

#### Scenario: A correct cleanup that passes through loaded and inactive is verified

- **WHEN** the agent exits first and leaves a helper holding at least 200 MiB, so the first read after the reap is `loaded`/`inactive`/`success`
- **THEN** the client keeps reading, then reads `not-found` twice, and the result is contained with no marker left

#### Scenario: A unit with another invocation is not ours

- **WHEN** after the attempt's unit ended, another unit of the same name with a different `InvocationID` is started
- **THEN** the client does not signal it, does not read evidence from it, and reports the attempt unverified unless its own unit was read `not-found` twice before that

#### Scenario: A launcher killed after the scope exists leaves an empty scope

- **WHEN** the launcher is killed after the scope was created and before the agent started
- **THEN** `kill` leaves the empty scope `active`, `stop` ends it, and cleanup is verified only after that

#### Scenario: A launcher killed before its pid was attached leaves a failed scope with no cgroup

- **WHEN** the launcher is killed in the instant before the manager attached it, leaving the unit `failed` with `Result=resources` and an empty `ControlGroup`
- **THEN** the cleanup is unverified, the marker stays, and the unit may be reset after the verdict is recorded

### Requirement: An attempt ends in exactly one of three cases

An ACP attempt is launched from the moment the client calls `create_subprocess_exec` for the launcher argv. The outcome SHALL be exactly one of: case A, launched and cleanup verified, where the turn keeps its own result and `contained` is true; case B, refused before launch because the platform is not Linux, `systemd-run` or `systemctl` is missing, `XDG_RUNTIME_DIR` is unset, the quarantine marker could not be written, or the per-attempt preflight (the same argv with `/usr/bin/true`) did not exit 0 or timed out, where the terminal's error starts `containment_unavailable:` and nothing is quarantined; case C, any other outcome after launch, where the result is `containment_unverified` and the marker stays. A node SHALL end BLOCKED for containment only in case B, with no route cooldown. The outcome SHALL reach the executor as a `Containment(outcome, unit, reason)` value with outcome `verified`, `unverified`, `unavailable` or `not_launched`, on every path including `CancelledError`, through the turn result or the executor's `ContainmentHolder`; a result with none SHALL be treated as `unverified`. A cancellation before the launcher is spawned, or during the preflight, SHALL give `not_launched` (contained, nothing quarantined). The same cases SHALL apply to the cancellation record that an out-of-band cancellation produces.

#### Scenario: A verified cleanup after a failing turn keeps the failure

- **WHEN** the agent crashes, and cleanup is verified
- **THEN** the result is the agent's failure with `contained` true, no marker remains, and the node is not blocked

#### Scenario: A host without a user manager refuses before launch

- **WHEN** `XDG_RUNTIME_DIR` is unset, or is set but holds no bus socket
- **THEN** no process is started, the terminal's error starts `containment_unavailable:`, no marker is left, and the node ends BLOCKED with no route cooldown

#### Scenario: A failure after launch with unproven cleanup is not a block

- **WHEN** the agent was launched and the cleanup's `systemctl` calls time out
- **THEN** the outcome is `containment_unverified`, the marker stays, and the node is not BLOCKED for containment

### Requirement: Cancellation has one owner and one deadline

On cancellation or error the client SHALL revoke authorization at once, keep the pending spawn as a tracked task that it owns, run the unit-name cleanup without waiting for the spawn, and then await the spawn task, all within one absolute shutdown deadline that also covers the polite-exit grace, the drain of stdout and stderr and the reap. Every `systemctl` call SHALL be `timeout -k 2 <remaining> systemctl --user ...`, an asyncio subprocess waited for by a bounded poll of its return code; a call that times out ends by itself (return code 124, or −9 if `timeout` is itself killed) and the client SHALL NOT signal or cancel it. The client SHALL NOT read or write any cgroup file, SHALL NOT use `asyncio.to_thread` or the default executor, and SHALL close the agent's pipes one at a time. It SHALL NOT close the subprocess transport of an agent whose cleanup is not verified. When the spawn task is not done at the deadline the result SHALL be unverified, the marker SHALL stay, and a done-callback SHALL close only the pipe ends of whatever the task later returns, keep that `Process` referenced until its return code is set (closing its transport only after the reap, because closing a transport signals the launcher by pid number), and repeat the unit-name cleanup, clearing the marker only on proof.

#### Scenario: Cancelled before the spawn call

- **WHEN** the attempt is cancelled before `create_subprocess_exec` is called
- **THEN** nothing starts, no unit exists, and the result is `not_launched`

#### Scenario: The cleanup cannot spawn its own helper after a launch

- **WHEN** the launcher has been spawned and the cleanup's `timeout` or `systemctl` spawn raises `OSError`
- **THEN** the holder reads `unverified` (it was set immediately before the launcher's `create_subprocess_exec`), the marker stays, and the checkout is quarantined

#### Scenario: Cancelled while the spawn is pending

- **WHEN** the attempt is cancelled while a fake `systemd-run` sleeps before the exec
- **THEN** the unit-name cleanup runs without a process handle, the spawn task's process and pipes are closed by the client, and the cleanup ends within the deadline as verified or unverified

#### Scenario: A blocked systemctl does not block the loop

- **WHEN** `systemctl` never answers
- **THEN** the event loop keeps running (a heartbeat task keeps ticking), the call ends by itself at the deadline, and the result is unverified

#### Scenario: A failure path does not close a live agent's transport

- **WHEN** cleanup fails to verify
- **THEN** the subprocess transport is not closed, and no signal is sent to a process number or through the process handle

### Requirement: Controller death leaves the checkout quarantined

The scope SHALL be created with `RuntimeMaxSec` equal to `SETUP_BOUND + turn_timeout + cancel_grace + SHUTDOWN_BOUND + MARGIN` (proposed 30 s, the executor's turn timeout, the cancel grace, 20 s, 30 s). Setup (the preflight, the spawn, `initialize`, `session/new`) SHALL share one `SETUP_BOUND` deadline, and `turn_timeout` SHALL be the executor's timeout minus `SETUP_BOUND`, `cancel_grace` and `SHUTDOWN_BOUND`, so that setup, turn, grace and shutdown fit inside the executor's own timeout and that timeout is below `RuntimeMaxSec`, with `TimeoutStopSec=10 s` and `KillSignal=SIGKILL`, as a backstop; the constants SHALL be named module constants. The backstop SHALL NOT be claimed as a bound on the time to empty. The protection SHALL be the quarantine marker written before the spawn, which SHALL still exist after the controller is killed.

#### Scenario: The controller is killed while a helper runs

- **WHEN** the client is killed with `SIGKILL` after a helper reported readiness
- **THEN** the marker still exists, and the unit is read absent within `RuntimeMaxSec` plus `TimeoutStopSec` plus the stated margin, or the test reports the elapsed time and the guarantee stays "marker retained"

### Requirement: The runtime never commits, integrates or deletes a quarantined checkout

The ACP executor SHALL create `<worktree path>.containment`, a JSON object with `v`, `run_id`, `node_id`, `attempt`, `unit`, `worktree`, `written_at`, `phase` and `controller` (the writing process's pid, start time in clock ticks, boot id and pid-namespace inode), flush it to disk before the preflight and the spawn, and rewrite `phase` from `preflight` to `launched` atomically before the launcher is spawned; a failed write SHALL refuse the attempt as case B (`unavailable`). It SHALL delete the marker only for outcomes `verified`, `unavailable` and `not_launched`, and `verdict doctor` SHALL report every remaining marker with its unit, phase and age. `Git._remove_worktree_unlocked` SHALL check the marker first, under the worktree lock, and SHALL NOT remove or `shutil.rmtree` a marked worktree; `Git.add_worktree`, which calls that helper directly, SHALL check before `git worktree add -f -B` and raise instead of overwriting; `Git.remove_worktree` SHALL return without removing. In `DagRuntime._attempt`, immediately after the executor returns and before the success checks and `commit_all`, the runtime SHALL check the marker and, if it is present, turn the attempt into a `containment_unverified` failure whatever the terminal says, with no commit and no integration. `DagRuntime._fail` SHALL NOT salvage owned files from a marked worktree. The `acp_worker_quarantined` type SHALL be added to the event types, and the runtime SHALL emit at most one such event per `(node, attempt)` from a set it holds; a missed event is allowed, never retried under cancellation, and the marker on disk is authoritative.

#### Scenario: A plain OK terminal with a marker publishes nothing

- **WHEN** the executor returns an OK terminal with output and no blocked report while the marker exists
- **THEN** no commit is made, nothing is integrated, the attempt is charged as `containment_unverified`, and the worktree is not removed

#### Scenario: Re-adding a marked path is refused

- **WHEN** `add_worktree` is called for a path whose marker exists
- **THEN** it raises, the marked directory is untouched, and `git worktree add -f` is not run

#### Scenario: A failed marker write refuses the attempt

- **WHEN** the marker cannot be created
- **THEN** no preflight and no spawn happen, and the outcome is case B

#### Scenario: Repeated cancellation emits at most one event

- **WHEN** the attempt is cancelled twice during cleanup
- **THEN** at most one `acp_worker_quarantined` event is emitted for that `(node, attempt)`, and the marker exists

### Requirement: The guarantee names what it covers

The client's result and the documentation SHALL state two things only: the agent's first instruction ran inside the named scope, and, when cleanup is verified, the named scope's cgroup tree holds no process. They SHALL NOT claim processes that left the tree (a same-uid process that migrated cgroup, or asked the user manager for another unit), processes started through another daemon, or any process after the user manager was lost.

#### Scenario: The limits are stated

- **WHEN** the ACP client documentation and the index row are read
- **THEN** each names the same-uid migration, the other-daemon and the lost-manager exclusions

### Requirement: The mechanism is tested unprivileged on the CI systemd

An unprivileged CI test SHALL use the production argv builder and a real `systemd-run --user --scope`, and, when `VERDICT_REQUIRE_SYSTEMD_SCOPE=1` (set in the CI workflow), SHALL fail, not skip, when a scope cannot be started; without the switch it SHALL skip with a stated reason. It SHALL check the stdio round trip, that the launcher pid is the agent pid, that `$X` and `%h` arguments are literal, and the unit-name cleanup of this change.

#### Scenario: The CI runner cannot start a scope

- **WHEN** the CI test cannot start `systemd-run --user --scope` and `VERDICT_REQUIRE_SYSTEMD_SCOPE=1`
- **THEN** the test fails and does not skip

### Requirement: Containment failures are classified as infrastructure facts

`FailureIntelligence.classify` SHALL map an error starting `containment_unavailable:` to category `containment_unavailable` with action `BLOCK` and no route cooldown, and an error starting `containment_unverified:` to category `containment_unverified` with action `RETRY_INFRA`, no route cooldown, retried on the node's attempt budget in a new worktree. Both categories SHALL be excluded from the session ledger by a guard in `DagRuntime._fail` that skips `_record_session_outcome` for them (the guard lands before the categories can be produced), so that a containment failure never revokes or penalises a route.

#### Scenario: A containment failure does not reach the session ledger

- **WHEN** an attempt ends `containment_unverified` or `containment_unavailable`
- **THEN** `DagRuntime._fail` does not call `_record_session_outcome` for it, the SessionLedger is unchanged, and no route cooldown is set
