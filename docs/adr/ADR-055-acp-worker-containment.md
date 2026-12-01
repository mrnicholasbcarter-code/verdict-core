# ADR-055: An ACP agent runs under a subreaper supervisor, and the client sends no process-group signal

**Status:** Proposed. The controller recommends it; the operator approves or changes it by reviewing the pull request that adds it. Nothing in it is built yet.
**Date:** 2026-12-01
**Deciders:** Operator (approval); controller (text)
**Amends:** [ADR-054](ADR-054-acp-worker-executor.md) Decision 7. ADR-054 says the executor "kills the attempt's process group by the marker the existing executor uses". This ADR replaces that last step for the ACP executor: the attempt's processes are ended by a supervisor process, and the ACP client sends no process-group signal at all.
**Relates to:**
[ADR-053](ADR-053-opencode-worker-adapter.md) (the default OpenCode executor, which keeps its own cleanup for now; Decision 5),
[ADR 0001](0001-verdict-control-plane-invariants.md) (attempts are bounded),
GitHub issue #1452 (the problem and the research findings).

## Context

The ACP client (#1425, #1442) starts the agent with `start_new_session=True` and, on every exit path, ends it with `os.killpg(self.proc.pid, signal.SIGKILL)` in `_Run.shutdown`. The path that runs when the caller cancels during spawn calls `os.killpg(os.getpgid(proc.pid), signal.SIGKILL)`. Both identify the attempt by a number. Meanwhile asyncio's child watcher reaps the agent on its own schedule. Three review rounds on #1448 tried to patch this and each variant left a hole (the table in #1452).

**Evidence.** The research for #1452 (findings comment on the issue, 2026-12-01) read the kernel and CPython sources and ran local experiments with throwaway `sh` and `sleep` children on this host (kernel 6.8, Python 3.10 to 3.14). Every fact in this section is from those findings. Where they mark something unverified, so does this ADR.

- **When the watcher reaps.** On Python 3.10 and 3.11 the child watcher is `ThreadedChildWatcher`: one thread per child runs `os.waitpid(pid, 0)`, so the leader is reaped the moment it exits, off the loop thread. On 3.12 and 3.13 it is `PidfdChildWatcher` when pidfds are usable, and the reap runs on the loop thread the next time the loop runs. The pull-request `test` job in CI runs 3.10 only.
- **When a group id can be reused.** Reaping the leader does not by itself free the number. In Linux v6.8 `kernel/pid.c` (`__change_pid`) a pid is freed only when no task uses it as PID, TGID, PGID or SID; POSIX XBD 4.14 says a process group id is not reused until the group's lifetime ends. An unreaped zombie leader is still a group member and pins the id. A freed number comes back only after the pid allocator wraps (`idr_alloc_cyclic`; `pid_max` is 4,194,304 on this host) and the new owner itself becomes a group leader. So the harm the #1448 reviews named is real in principle and narrow in practice, and it cannot be excluded by design: a container with a small `pid_max` makes it less narrow.
- **Signal 0 proves nothing.** A group whose only member is a zombie still answers `killpg(pgid, 0)`.
- **The certain defect is the other one.** Helpers of an agent that exits by itself, and helpers that call `setsid`, are not contained. A helper in a new session is not in the agent's group, so no group signal reaches it (probe B in the findings). Such a helper can keep writing to the attempt's checkout after the executor has returned its result.
- **The default executor has the same shape.** `executor_opencode.py` `_kill_process_group` sends `killpg` SIGTERM, waits 5 s, then SIGKILL by number even when the leader is already reaped; `_reap_attempt` then runs `_reap_marked`, a sweep of `/proc/*/environ` for the attempt's `VERDICT_WORKER_ATTEMPT` marker that signals through a pidfd opened before it rechecks the marker. That sweep is pid-safe and reaches `setsid` escapees that keep the environment, not ones that scrub it, and it ends without proof that nothing is left. `executors.py` `PrimeHeadlessExecutor._kill_group` and `_signal_group` use `os.getpgid` and `os.killpg` by number too. The ACP client has no marker sweep at all.
- **A subreaper sees every orphan.** In probe C a supervisor that set `PR_SET_CHILD_SUBREAPER` adopted `setsid` and double-forked orphans, killed them, and then `waitpid(-1)` reported ECHILD, on Python 3.10 and 3.12.

## Decision

**1. Containment: a small supervisor process that is the agent's parent and a child subreaper. Linux only.**
The client starts `python -I <supervisor module> -- <agent argv>` instead of the agent, with the environment, working directory and stdio it uses today, and passes it the read end of a control pipe. The supervisor uses only the standard library. It calls `prctl(PR_SET_CHILD_SUBREAPER, 1)` through `ctypes`, then starts the agent with the inherited stdio and waits for it. When the agent exits, or the control pipe says "kill" or reaches end of file, it runs a bounded sweep: it lists its own children by scanning `/proc` for processes whose parent is the supervisor, kills each by pid, calls `waitpid(-1, WNOHANG)`, and repeats until `waitpid` reports ECHILD or 3 s have passed. It exits 0 only after ECHILD and passes the agent's exit status to the client on a status line; it exits 71 when children survive the sweep.

Signalling a pid is safe here because the supervisor signals only its own children that it has not yet reaped, and a pid that is not reaped cannot be reused (findings, option d). The client sends no process-group signal on any path. Its one last resort is for a supervisor that does not exit within the client's bound: SIGKILL through a pidfd for the supervisor only, opened right after spawn and checked to be the client's child. It then reports the cleanup as unverified (Decision 4). Shutdown does not use the default thread pool, so a saturated pool cannot stretch it.

The control pipe also covers the controller's own death: when the client process dies, the pipe reaches end of file and the supervisor sweeps.

*Why.* It is the only option the research found that meets the three needs of #1452 at once without systemd: ECHILD is a positive proof that every descendant it adopted is gone, `setsid` and double-fork included; no signal goes to a number the client cannot prove is its own; and it needs no privileges and runs on the CI runners. The findings estimate about 100 lines.
*Alternative.* Client-owned reaping with a pidfd (not chosen; Decision 6).

**2. Fail closed where the supervisor cannot be set up.**
On a platform that is not Linux the client refuses the attempt before it starts any process. Where `prctl` fails, or `ctypes` cannot load it, the supervisor exits with status 70 before it starts the agent, and the client returns a typed failure; the agent never runs. There is no fallback to group signalling.

*Why.* A silent fallback would bring back exactly the defect this ADR removes, and ACP is opt-in (ADR-054 Decision 10), so refusing an ACP attempt costs only that attempt; the default executor is unaffected.
*Alternative.* Fall back to a group kill and record the attempt as "group only". Not chosen: the record would be honest, but the risk would be back for every host where the supervisor fails.

**3. "Everything it starts" means the agent's descendants.**
Containment covers every process descended from the agent, including ones that call `setsid` or double-fork. A process the agent starts through another daemon (for example `docker` or `systemd-run`) is the daemon's descendant, not the agent's: it is out of scope, and nothing in this ADR finds or ends it. The research found no option that covers it, the cgroup option included.

*Why.* It is what a subreaper can prove, and the only scope the research could make provable.
*Alternative.* Wider scope through a cgroup, which still misses daemon-started processes (Decision 6).

**4. Cleanup that cannot be verified fails the attempt and quarantines its checkout.**
If the client does not see the supervisor report ECHILD within its bound (the supervisor exits 71, does not exit and is killed, or dies before reporting), the turn's result says cleanup is unverified. The executor then returns a failed terminal, even when the turn itself ended well. The attempt's checkout is quarantined: the runtime leaves it in place, does not salvage files from it, does not remove it, and records an event naming it. A retry of the node starts in a new checkout and takes nothing from the quarantined one.

*Why.* A process that may still be alive may still be writing to that checkout, so neither its result nor its files can be trusted. Leaving it in place keeps the evidence and keeps the runtime from racing a writer.
*Alternative.* Return the turn's own result with a warning. Not chosen: it is the defect #1452 names ("one can keep writing to the attempt checkout after the terminal result is returned").

**5. The default OpenCode executor and `executors.py` are a separate follow-up story.**
`executor_opencode.py` `_kill_process_group` and `executors.py` `PrimeHeadlessExecutor._kill_group` / `_signal_group` signal a group by number in the same way. This change does not touch them. ACP stays opt-in, and the ACP executor is not made the default, until this change is built and its live check passes.

*Why.* For those executors the by-number risk is narrow: a zombie leader pins the group id, and reuse needs the group empty and the allocator wrapped. The defect that is certain is uncontained helpers, and the default executor already has a marker sweep that reaches some of them. Building the supervisor once for ACP, proving it live, and then moving the other executors onto it keeps each change small and its risk visible.
*Alternative.* Fix all three executors in this change. Not chosen: about twice the files, and the default executor's behaviour would change before the mechanism has a live result.

**6. Not chosen.**

- **Client-owned reaping with a pidfd** (option a in the findings). The client starts the agent with `Popen`, holds the leader unreaped (pidfd or `waitid(WNOWAIT)`), sends `killpg` only while its own leader is a zombie, then reaps. It kills helpers in the agent's group (probe D, Python 3.10 and 3.12) but not a helper that called `setsid` (probe B), which it can only find through an environment marker and cannot prove gone. It replaces the asyncio stdio with `connect_read_pipe` and `connect_write_pipe` (about 80 lines). **This is the fallback if the operator rejects a helper process or `ctypes`**: it would report its result as "group only", with escapees unchecked, and pair it with the default executor's marker sweep.
- **A sentinel process held in the agent's group** (option b). Probed infeasible from outside: joining the group of an agent started with `start_new_session` fails with EPERM, because it is in a different session. Making it work means starting the sentinel first as a group leader in the client's session and putting the agent in its group, which drops the agent's session isolation. A zombie leader pins the id equally, so it adds nothing over option a.
- **A cgroup v2 scope per attempt, ended with `cgroup.kill`** (option c). It kills `setsid` and double-fork helpers by membership, with no ids. It needs the systemd user manager and delegation. On this host the user manager has `Delegate=yes`, but creating a scope was not exercised and the user manager's state is "degraded". Whether CI runners have a usable user manager is **unverified**, so a CI test would likely be skipped and the mechanism would be unproven in CI.

## Consequences

- An ACP attempt starts one more short-lived Python process. On a host where the supervisor cannot be set up, every ACP attempt is refused; the default executor is unaffected.
- The ACP client's promise changes from "ends the agent's whole process group" to "every descendant is gone, or the result says it is not". The `acp-client` spec, its design and the `acp-executor` spec are corrected in the same build (OpenSpec change `acp-worker-containment`).
- The supervisor itself is a single point. If it is killed from outside, its adopted children go to init and are not ended (a gap the findings name). A descendant that makes itself a subreaper is another gap the findings name. Both end as unverified cleanup (Decision 4), not as a pass.
- Touches the invariant "attempts are bounded" (ADR 0001): shutdown gets a stated bound, which the build states in the `acp-client` spec and tests with a saturated default thread pool and with a supervisor that never exits.
- Until the follow-up story (Decision 5), the default and Prime executors keep the by-number group kill.

## Not yet shown

- The supervisor module itself; every result above is from the research's probes, not from Verdict code.
- Cgroup and systemd user-manager support on the CI runners (unverified; the findings give a throwaway workflow to check it).
- Unprivileged user namespaces on the CI runners (unverified). No CI test may rely on `unshare` or a pid namespace to force pid reuse.
- Whether `/proc/<pid>/children` is available on the CI kernels (needs `CONFIG_PROC_CHILDREN`; unverified on CI), which is why the supervisor scans `/proc` by parent pid instead.
- A live ACP run on installed main with a helper that outlives the agent.

## Build slices

Per the findings' size check, in the OpenSpec change `acp-worker-containment`:

- **A.** The supervisor module and its unit tests.
- **B.** The client and executor wiring, the removal of group signalling, the quarantine, and the end-to-end tests, in two pull requests of about five files each (B1 client, B2 executor and runtime). A and B1 land together, because the supervisor has no production caller until the client starts it.
- **C.** The live check on merged main.

The OpenCode and `executors.py` follow-up (Decision 5) is its own story.
