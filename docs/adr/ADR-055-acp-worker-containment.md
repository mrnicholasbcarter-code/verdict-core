# ADR-055: Contain an ACP attempt's processes: a cgroup scope per attempt (recommended) or a subreaper supervisor

**Status:** Proposed. The controller recommends it; the operator approves or changes it by reviewing the pull request that adds it. Nothing in it is built yet. Revision 2 (2026-12-01) answers the 14 findings of the cross-family design review of revision 1 (`cx/gpt-6.2-sol`, head `b6268416`) and adds the cgroup facts that revision 1 lacked.
**Date:** 2026-12-01
**Deciders:** Operator (approval); controller (text)
**Amends:** [ADR-054](ADR-054-acp-worker-executor.md) Decision 7, which says the executor "kills the attempt's process group by the marker the existing executor uses". For the ACP executor that step is replaced by this ADR, and the ACP client sends no process-group signal at all.
**Relates to:**
[ADR-053](ADR-053-opencode-worker-adapter.md) (the default OpenCode executor, unchanged here; Decision 5),
[ADR 0001](0001-verdict-control-plane-invariants.md) (attempts are bounded),
OpenSpec change `controller-operation-safety` (the existing cgroup containment for supervised workers in `verdict/orchestration/controller_operations.py`),
GitHub issue #1452.

## Context

The ACP client (#1425, #1442) starts the agent with `start_new_session=True` and ends it with `os.killpg(self.proc.pid, signal.SIGKILL)` in `_Run.shutdown`, or `os.killpg(os.getpgid(proc.pid), signal.SIGKILL)` when the caller cancels during spawn. Both name the attempt by a number, while asyncio's child watcher reaps the agent on its own schedule. A helper that calls `setsid` is not in the group and is never ended; it can keep writing to the attempt's checkout after the result is returned. Three review rounds on #1448 patched this and each left a hole.

Revision 1 of this ADR chose a subreaper supervisor. The design review found 14 problems with it (10 high). Nine of them come from tracking processes by pid from user space. This revision specifies both mechanisms in full, says which findings each leaves open, and recommends the one where the kernel defines the set of processes.

### Sources

Every fact about the kernel, systemd or Python below comes from one of these, cited by its key.

- **[R]** The research findings posted on #1452 (kernel and CPython sources read, local probes on this host, Python 3.10 to 3.14).
- **[P-host]** Step 1 probe on this host, 2026-12-01: read-only checks plus transient user scopes that ended with their command.
- **[P-CI]** Step 1 probe on a GitHub-hosted `ubuntu-latest` runner, the image every job in `.github/workflows/ci.yml` uses: run https://github.com/mrnicholasbcarter-code/verdict-core/actions/runs/46630140380, from a throwaway branch that has been deleted.
- **[K]** Linux v6.8 `Documentation/admin-guide/cgroup-v2.rst`.
- Man pages on this host (systemd 249): systemd-run(1), systemd.scope(5), cgroups(7), prctl(2), wait(2), pidfd_open(2), proc(5).
- **[Py]** CPython 3.10 `Lib/subprocess.py`.
- **[Repo]** `verdict/orchestration/controller_operations.py` and `verdict/orchestration/runtime.py` on main.

### What the probes found

| Fact | This host [P-host] | CI runner [P-CI] |
|---|---|---|
| Kernel | 6.8.0-1070-gcp | 7.0.0-1020-azure |
| systemd | 249 (249.11-0ubuntu3.23) | 259 (259.9-0ubuntu0.1) |
| `/sys/fs/cgroup` | `cgroup2fs` | `cgroup2fs` |
| User manager | running, state `degraded` (some unit failed); `user@1001` has `Delegate=yes` (controllers `memory pids`); the delegated directory is writable by the user; linger on | running; `user@1001` active with `Delegate=yes`; linger already on before the probe changed anything |
| `systemd-run --user --scope --quiet true` | exit 0, 19 to 27 ms | exit 0, with no setup step |
| Scope's `cgroup.kill` | present and writable by the user | present and writable by the user (user scope, after a redundant `enable-linger`) |
| `cgroup.kill` on a scope with a `setsid` helper and a double-forked helper (4 processes, 2 sessions) | user scope: emptied and removed in 12 ms; nothing left | root scope (`sudo systemd-run --scope`): emptied and removed in 15 ms; 0 survivors |
| Where the command runs | `systemd-run` kept the caller's pid (it exec'd the command), and the command's first instruction was already in the scope | not probed |
| Job's own cgroup | not applicable | `/system.slice/hosted-compute-agent.service`; its `cgroup.kill` is root-owned |
| Unprivileged user namespaces | not probed | `unprivileged_userns_clone=1`, but `apparmor_restrict_unprivileged_userns=1` |
| Python | 3.10.12 system; 3.11 to 3.14 through uv | toolcache 3.11 to 3.15, system 3.14.4; the PR `test` job installs 3.10 |

Not probed on CI: a kill through a *user* scope (only its writability), and whether `systemd-run --scope` execs on systemd 259. The probe's check for `/proc/<pid>/children` was faulty and proves nothing.

### What the kernel and systemd documents say

- cgroups(7): "A child process created via fork(2) inherits its parent's cgroup memberships. A process's cgroup memberships are preserved across execve(2)." In `cgroup.events`, `populated` is "0 meaning cgroup (and its descendants) contain no (nonzombie) member processes".
- [K] `cgroup.kill`: "Writing "1" to the file causes the cgroup and all descendant cgroups to be killed. This means that all processes located in the affected cgroup tree will be killed via SIGKILL. Killing a cgroup tree will deal with concurrent forks appropriately and is protected against migrations."
- [K]: "A cgroup which doesn't have any children or live processes can be destroyed by removing the directory."
- [K], Delegation Containment: "while a delegatee may migrate processes around freely in the delegated sub-hierarchy it can't pull in from or push out to outside the sub-hierarchy."
- systemd-run(1): with `--scope`, the command "will be executed by systemd-run itself as parent process and will thus inherit the execution environment of the caller".
- systemd.scope(5) `RuntimeMaxSec=`: if the scope is active for longer than this, "it is terminated and put into a failure state".
- prctl(2) `PR_SET_CHILD_SUBREAPER`: an orphan is reparented to "the nearest still living ancestor subreaper", which "fulfills the role of init(1) for its descendant processes".
- wait(2): `__WALL` means "Wait for all children, regardless of type ("clone" or "non-clone")", and these options "can also, since Linux 4.7, be used with waitid()". `WNOWAIT` leaves "the child in a waitable state".
- pidfd_open(2): when the process terminates, poll, select and epoll "indicate the file descriptor as readable".
- proc(5) `NSpid` (ordered as for `NStgid`): "The leftmost entry shows the value with respect to the PID namespace of the process that mounted this procfs ..., followed by the value in successively nested inner namespaces."
- [R]: a pid that is not yet reaped is not reused (Linux v6.8 `kernel/pid.c`, `__change_pid`); a group whose only member is a zombie still answers `killpg(pgid, 0)`.
- [Py]: `Popen.__del__` adds an instance to `_active` only when it is deleted while its process is still running, and `_cleanup` reaps only the instances in `_active`.

### Prior art in this repository

`controller_operations.py` already contains workers for supervised runs with cgroup v2. It creates a `verdict-<token>` leaf under an explicitly delegated root (`VERDICT_CONTROLLER_CGROUP_ROOT`, or `auto`, which takes the controller's own cgroup when it is writable), has a launch wrapper join the leaf before it execs the worker, and treats "kernel cgroup.kill plus populated=0" as the worker-absence authority, with a timeout. The ACP executor does not use it today.

## Decision

### 1. Mechanism: a cgroup v2 scope per ACP attempt (Option C), ended with `cgroup.kill`

Option C is recommended. Option S, below, is specified in full as the alternative, so that the operator can choose it instead without another design round.

**Why C.** In C the kernel defines the set of processes: every process the agent forks is in the scope by inheritance (cgroups(7)), and one write to `cgroup.kill` sends SIGKILL to all of them, with concurrent forks and migrations handled (K). Verdict never names a process by number, so the nine pid-tracking findings do not apply (table below). The proof of emptiness, `populated 0`, comes from the kernel, not from a scan in our code. Step 1 showed that the mechanism works without setup on this host and on the CI runner image, and that it ended `setsid` and double-forked helpers in 12 to 15 ms. The repository already uses the same authority for supervised workers. What C costs: it depends on a systemd user manager (Decision 2 refuses where there is none), it adds a short `systemd-run` call per attempt, and if the controller itself dies, the scope runs on until `RuntimeMaxSec`.

#### Option C, specified

- **C1. Creation.** The client starts the agent as `systemd-run --user --scope --quiet --collect --unit=verdict-acp-<128-bit random hex>.scope --property=RuntimeMaxSec=<turn deadline + shutdown bound> -- <python> -I <path of acp_containment.py> --gate -- <agent argv>`, through `create_subprocess_exec` with the agent's stdio pipes and two extra inherited descriptors: a control pipe (read end) and a status pipe (write end). The unit name is unique per attempt. The agent stays the client's child, reaped by asyncio as today; the client never signals it.
- **C2. Placement before any agent code.** `systemd-run` puts itself into the new scope and then runs the gate in the same process (systemd-run(1); [P-host]: same pid, first instruction already in the scope). The gate is a small stdlib-only entry point in the new `acp_containment.py`. It reads its own `/proc/self/cgroup`, writes `ready <cgroup path>` to the status pipe, and blocks on the control pipe. Only on `go` does it close both pipes and exec the agent. On end of file, or on anything other than `go`, it exits 70 without starting the agent. If `systemd-run` fails to create the scope, no gate runs; if it ran the command outside a scope (not probed), the client's checks in C3 fail and no `go` is sent. Either way the agent never runs uncontained.
- **C3. Client checks before `go`.** The `ready` line names a path whose last component is the requested unit name. The client's own cgroup (from its own `/proc/self/cgroup`) differs from that path. The directory under `/sys/fs/cgroup` exists and the client records its `(st_dev, st_ino)`. `cgroup.kill` exists and is writable. `cgroup.events` is readable. Then it writes `go`. If any check fails, the client closes the control pipe, the gate exits 70, and the attempt is refused (Decision 2).
- **C4. Shutdown, on every path.** Close the agent's stdin if the turn ended politely and wait up to the exit grace, polling `cgroup.events` (not stdio end of file and not `Process.wait`). Then write `1` to `cgroup.kill` and poll until `populated 0` or the kill bound (proposed 2 s) passes. If the directory is gone (`--collect` removes the scope), that counts as empty, because a cgroup with live processes cannot be removed (K) and the random unit name cannot come back. A directory whose `(st_dev, st_ino)` differs from the recorded one is treated as gone. Then close the client's read ends after the bounded drain, and give asyncio a bounded wait to reap the agent.
- **C5. Verified or not.** `contained` is true only when `populated 0` or the directory's removal was seen within the bound. A failed write to `cgroup.kill`, or a bound that passes, gives `contained` false.
- **C6. No signal by number.** On ACP paths the client calls none of `os.killpg`, `os.kill`, `Process.kill`, `Process.terminate` or `pidfd_send_signal`. Only `cgroup.kill` ends processes.
- **C7. Exit notification.** The end of an attempt is `populated 0`, which no inherited pipe can hold open. Every wait, on the transport, the pipes and the poll, is bounded. One cleanup owner runs it (Decision 4, "Single cleanup owner").
- **C8. Controller death.** If the client process dies, nothing ends the scope until `RuntimeMaxSec`, when systemd terminates it (systemd.scope(5)). That systemd then ends every process in it was not probed. The checkout stays quarantined (Decision 4). This is weaker than Option S, which ends its sweep on control-pipe end of file.
- **C9. What it needs from the host.** cgroup v2 at `/sys/fs/cgroup`, a reachable systemd user manager for the user that runs Verdict (`systemd-run --user`), and `cgroup.kill` in the created scope. These are checked at each attempt (C3), not assumed from a kernel version. Where any is missing, the attempt is refused (Decision 2). Both this host and the CI runner image have all three [P-host, P-CI]. Not verified: that `verdict orchestrate` under the operator's installed services sees the user manager (its environment needs `XDG_RUNTIME_DIR`). The live check covers it.
- **C10. Gaps.** Processes started through another daemon (`docker`, `systemd-run`) are not in the scope (Decision 3). A same-uid process could migrate itself out of the scope to another cgroup inside the user's delegated subtree; K permits a delegatee to migrate processes freely in its sub-hierarchy, and on this host the user can write that subtree [P-host]. This was not probed. Such a process escapes `cgroup.kill` and `populated` alike, so C contains ordinary helpers, not an agent that tries to escape. Option S has the same limit through daemons.

**Reuse.** C reuses the absence check of `controller_operations.py` (write `cgroup.kill`, wait for `populated 0` within a timeout, identity by device and inode). The build may move the shared part into one function. It does not reuse that module's creation path (a leaf under a configured root): it needs operator configuration, and on the CI runner the job's own cgroup is root-owned [P-CI], so `auto` would not resolve there.

#### Option S, specified (the alternative)

- **S1. Spawn with one wait owner.** The client starts the supervisor with `subprocess.Popen`, not `create_subprocess_exec`, so no asyncio child watcher registers it, and keeps the `Popen` object alive. [Py]: such an instance is reaped only by its own `wait` or `poll`. The client calls `os.pidfd_open(pid)` at once: the pid cannot have been reused, because it is the client's unreaped child [R]. The client reaps only after the pidfd reports exit. The stdio pipes are connected to asyncio with `connect_read_pipe` and `connect_write_pipe` [R, option a].
- **S2. Launch only after authorisation.** The supervisor sets `PR_SET_CHILD_SUBREAPER` through `ctypes` (prctl(2)), runs S3, writes `ready` to the status pipe, and waits for `go` on the control pipe. The client sends `go` only once it holds the pidfd. On end of file before `go`, the supervisor exits 70 without starting the agent.
- **S3. Same pid namespace for `/proc` and `kill`.** Before launch, the supervisor requires that `/proc/self/status` `NSpid` has exactly one field and that it equals `os.getpid()`. By proc(5) this means the mounted procfs belongs to the supervisor's own pid namespace, the one in which `kill(2)` resolves numbers. Otherwise it exits 70.
- **S4. One wait owner inside the supervisor.** It starts the agent with fork and exec, opens a pidfd for it at once, and watches that pidfd and the control pipe without reaping (pidfd_open(2)). No other code in the supervisor waits: no SIGCHLD handler, no `subprocess`, no threads.
- **S5. Sweep, bounded, with the deadline checked between every step and inside the scan.**
  1. *Collect:* scan `/proc/<n>/stat` and take every `n` whose parent pid is the supervisor.
  2. *Signal:* send SIGKILL to each by pid. No wait call happens between collect and signal, so every collected pid is still the supervisor's unreaped child, live or zombie, and cannot have been reused [R].
  3. *Reap:* call `waitid(P_ALL, 0, WEXITED | WNOHANG | __WALL)` until no child is ready (wait(2)).
  4. *Check:* call `waitid(P_ALL, 0, WEXITED | WNOHANG | WNOWAIT | __WALL)`. ECHILD ends the sweep; otherwise go back to step 1. Orphans adopted after a scan are found on the next loop (prctl(2)), and a nested subreaper's orphans come to the supervisor when it dies. A child the scan cannot see (an incomplete procfs view) is never killed, so the loop runs to the bound and ends unverified.
- **S6. Exit notification.** The client polls the supervisor's pidfd (pidfd_open(2)). The status pipe, which the agent never holds, carries the agent's exit status and an `echild` line. Neither depends on the agent's stdio.
- **S7. Last resort.** If the supervisor does not exit within its bound, the client sends `pidfd_send_signal(pidfd, SIGKILL)` to the supervisor alone. The result is `contained` false.
- **S8. What ECHILD proves.** With `__WALL`, ECHILD means the supervisor has no child of any kind, live or zombie, at that instant (wait(2)). Because an orphan is reparented to the nearest living ancestor subreaper (prctl(2)), every living descendant of the agent is then a descendant of the supervisor. No child therefore means no living descendant at that instant. ECHILD does not prove anything about processes started through a daemon, which never were descendants. It also proves nothing if the supervisor dies before it reports: its adopted children go to the next subreaper above it or to init (prctl(2)), and the client sees no `echild` line, so the result is unverified.
- **S9. Controller death.** Control-pipe end of file starts the sweep.
- **S10. What it needs.** Linux, `prctl` through `ctypes`, `pidfd_open` (checked at start), and a procfs of the supervisor's own pid namespace (S3). Each missing piece means refusal (Decision 2). It needs no systemd and no delegation; the research's probe C ran on Python 3.10 and 3.12 [R].

#### The review's findings against each option

| # | Finding (short) | Option C | Option S |
|---|---|---|---|
| 1 | Pid pinning: one wait owner, zombies kept, no reaping between collect and signal | Does not apply: no pid is signalled (C6) | S4, S5 steps 1 and 2 |
| 2 | Agent launched before the client holds an identity-safe handle | Answered by the gate: no agent code before the scope is checked (C2, C3) | S1, S2 |
| 3 | `waitpid(-1, WNOHANG)` without `__WALL`; what ECHILD means | Does not apply: emptiness is `populated 0` (C4) | S5, S8 |
| 4 | Exit notice that does not rely on stdio end of file; one cleanup owner; partial spawn; client death | C4, C7, C8 (client death covered only by `RuntimeMaxSec`), Decision 4 | S6, S9, Decision 4 |
| 5 | Quarantine lost through the outer `finally` and through cancellation | Decision 4 | Decision 4 |
| 6 | `containment_unavailable` ambiguous | Decision 2 | Decision 2 |
| 7 | The executor and runtime half must land with the client half | Decision 6 | Decision 6 |
| 8 | Readiness signals in tests; forced failures kept apart; cancellation outcome checked separately | Spec delta, test requirement | Same |
| 9 | A pidfd opened after spawn does not bind to the spawn | Does not apply: no pidfd and no signal (C6) | S1 |
| 10 | `/proc` may belong to another pid namespace | Does not apply: `/proc` is read only through `/proc/self` (C2, C3) | S3 |
| 11 | Quarantine over the whole attempt lifecycle in `runtime.py` | Decision 4 | Decision 4 |
| 12 | Landing A and B1 makes `contained=False` reachable before B2 | Decision 6 | Decision 6 |
| 13 | The index row overstates what ECHILD proves | Index row rewritten; daemon exclusion stated | S8 |
| 14 | Nested subreapers, clone children, adoption after the last scan | Does not apply: membership is by fork inheritance and `cgroup.kill` handles concurrent forks (cgroups(7), K) | S5 |

Left open by C: controller death until `RuntimeMaxSec` (C8), migration out of the scope within the delegated subtree (C10), and the dependency on the user manager (C9). Left open by S: a supervisor killed from outside (S8), and correctness that rests on our own `/proc` scan and wait discipline in Python rather than on the kernel.

### 2. Fail closed, as one distinct outcome

Where containment cannot be set up, the ACP attempt is refused before the agent runs. With Option C that means no user manager, no scope, a failed check in C3, or a platform that is not Linux. With Option S it means `prctl`, `pidfd_open` or the S3 check fails, or the platform is not Linux. There is no fallback to group signalling.

The refusal has one outcome, `containment_unavailable`, and it applies only when the agent provably never started: the gate or supervisor never received `go`, and whatever did start (the gate, or the supervisor) is verified gone. Then the executor returns a not-ok terminal whose error starts `containment_unavailable:`. The recovery classifier maps that prefix to BLOCK with no route cooldown, as it already does for `harness_configuration:`. The node ends BLOCKED, is not retried on another route (every route on this host would be refused), and nothing is quarantined, because no agent code ran.

**Precedence.** If any agent code may have run, or the gate or supervisor is not verified gone, the outcome is unverified cleanup (Decision 4), never `containment_unavailable`. Unverified comes first, then unavailable, then the turn's own result.

*Why:* a fallback would bring back the defect, and ACP is opt-in, so a refusal costs one node on one host. *Alternative:* fall back to a group kill marked "group only". Not chosen.

### 3. What is contained

Every process descended from the agent, including ones that call `setsid` or double-fork. Not contained, with either option: processes started through another daemon (`docker`, `systemd-run`), which are the daemon's descendants. With Option C, also a same-uid process that deliberately migrates itself out of the scope (C10). With Option S, also the children of a supervisor that is killed from outside (S8). These limits are stated in the spec and in the index; nothing claims more.

### 4. Unverified cleanup fails the attempt, and the checkout is quarantined for its whole lifecycle

**Marker first, cleared only on proof.** Before the client starts anything, the ACP executor writes a marker file next to the attempt's worktree: `<worktree path>.containment`, a sibling of the worktree directory, outside it. The marker says `pending`. The executor deletes it only when the turn's result has `contained` true, or when the outcome is `containment_unavailable` (nothing ran). Quarantine is therefore the default. A cancellation that produces no terminal, an exception, or the controller's own death all leave the marker in place.

**Terminal.** When `contained` is false, the executor returns a not-ok terminal whose error starts `containment_unverified:`, even when the turn itself ended well. The classifier gives it no route cooldown and allows a retry on the node's attempt budget, in a new worktree.

**Runtime, in `verdict/orchestration/runtime.py`.** The marker on disk, not a terminal field, carries the decision, so no rebuild of a terminal can drop it.

- `Git.remove_worktree` refuses to remove a worktree whose marker exists and returns without touching it. This one choke point covers every caller: `DagRuntime._attempt` (its outer `finally`, the removals when a node is blocked before dispatch, and the removal once the commit is on its branch), `DagRuntime._fail` (its own `finally`), and `DagRuntime._integrate_node`.
- `DagRuntime._fail` does not save owned files from a quarantined worktree into `<run_dir>/salvage/<node>`. Salvage saved by earlier attempts stays.
- `DagRuntime._attempt`'s `worker_blocked` rebuild, which copies named fields into a new `WorkerTerminal`, needs no change for quarantine, because the decision is on disk. It is tested so that it stays that way.
- **Cancellation without a terminal.** `_execute` is awaited inside the first `try` of `_attempt`, whose `finally` only releases the origin pin. A cancellation there skips the second `try` and its removal. The marker keeps the worktree quarantined for every later remover. `_attempt` also emits `checkout_quarantined` from that path before re-raising, on a best-effort basis; the marker is the authority.
- **Event.** `_attempt` emits one `checkout_quarantined` event (node, attempt, worktree path) whenever an attempt ends with its marker present.
- **New attempts and resume.** `Git.add_worktree` refuses a path whose marker exists, and the node goes on with a new attempt number. No attempt ever runs in a quarantined worktree.

**Single cleanup owner.** `run_turn` starts exactly one cleanup task, shields it from cancellation, and awaits it again on each repeated cancellation until it ends or its bound passes. On a partial spawn it closes every pipe end it created. The cleanup outcome is written to the turn's containment record before a `CancelledError` propagates, so the executor can keep or delete the marker before it re-raises.

*Why:* a process that may still be alive may still write to that checkout, so neither its result nor its files can be trusted. *Alternative:* return the turn's result with a warning. Not chosen; that is the defect in #1452.

### 5. The other executors are a follow-up story

Three more places signal a group by number: `executor_opencode.py` `_kill_process_group`, `executors.py` `PrimeHeadlessExecutor._kill_group` and `_signal_group`, and `runtime.py` `subprocess_runner` (the verification-command runner). This change does not touch them. ACP stays opt-in until this change is built and its live check passes.

*Why:* for those executors the by-number risk is narrow. A zombie leader pins the group id, and reuse needs the group empty and the allocator wrapped [R]. The certain defect is uncontained helpers, and the default executor already sweeps for them by marker. Proving the mechanism on ACP first keeps each change small. *Alternative:* fix all of them now. Not chosen: about twice the files, and a default-path change before the mechanism has a live result.

### 6. Landing: the consumer first, then producer and mapping together

- **Merge 1, runtime quarantine (inert).** `Git.remove_worktree`, `Git.add_worktree`, `_fail` and `_attempt` honour the marker, with tests that create markers by hand. Nothing in production writes a marker yet, so main behaves as before.
- **Merge 2, containment, client and executor, through one `integration/1452-acp-containment` branch.** Built as two reviewed slices: the mechanism module and its tests, then the client and executor wiring with their tests. They merge to main in one pull request. The code that can produce `contained=False` and `containment_unavailable` (the client) and the code that acts on them (the executor's terminal mapping and marker, plus the classifier entries) arrive together, on top of a runtime that already honours the marker. After this merge an ACP attempt is contained and ACP is still opt-in.
- **After merge 2:** the live check on installed main. Merge 1 alone is safe; merge 2 never lands without merge 1 under it.

### 7. Not chosen

- **Client-owned reaping with a pidfd** (option a in [R]). It ends helpers in the agent's group but not `setsid` escapees (probe B in [R]). It is the fallback only if the operator rejects both C and S.
- **A sentinel process held in the agent's group** (option b in [R]). Joining the group of an agent in its own session fails with EPERM [R].
- **A leaf under a configured delegated root** (the creation path of `controller_operations.py`). It needs operator configuration, and on CI the job's cgroup is root-owned [P-CI]. Its absence check is reused (Decision 1, Reuse).

## Consequences

- With Option C, every ACP attempt makes one `systemd-run` call (19 to 27 ms on this host [P-host]) and one short `python -I` gate process. Hosts without a user manager refuse ACP attempts; the default executor is unaffected.
- The ACP client's promise changes from "ends the agent's process group" to "every descendant of the agent is gone, or the result says it is not". The `acp-client` and `acp-executor` texts are corrected in merge 2.
- "Attempts are bounded" (ADR 0001): shutdown gets a stated bound, tested with a saturated default executor and with cleanup that never empties.
- Quarantined worktrees stay on disk until someone removes them. Each one has an event and a marker.
- The default, Prime and verification-runner paths keep their group kill until the follow-up story.

## Not yet shown

- Any Verdict code for either option. All results above come from probes, not from Verdict.
- Whether `systemd-run --scope` execs in the same process on systemd 259 (CI). The gate's check (C3) does not depend on it.
- A kill through a *user* scope on CI (only writability was probed), and how systemd ends a scope at `RuntimeMaxSec`.
- Whether a same-uid process can migrate itself out of a user scope on these hosts (C10).
- Whether the operator's installed services give `verdict orchestrate` a reachable user manager.
- Unprivileged user namespaces on CI. No test may rely on `unshare`.
- A live ACP run on installed main with a helper that outlives the agent.
