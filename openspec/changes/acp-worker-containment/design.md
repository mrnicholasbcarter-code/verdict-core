# Design: containing an ACP worker's processes

## Context

The decisions and their evidence are in [ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md) (Proposed). This file says how they are built. Facts about the kernel, POSIX and CPython come only from the research findings on #1452 (posted on the issue, 2026-12-01); where those findings mark something unverified, this file does too.

On main today the ACP client (`verdict/orchestration/acp_client.py`) starts the agent with `create_subprocess_exec(..., start_new_session=True)`. `_Run.shutdown` sends `os.killpg(self.proc.pid, signal.SIGKILL)` on every path, and the cleanup that runs when the caller cancels during spawn sends `os.killpg(os.getpgid(proc.pid), signal.SIGKILL)`. The `acp-client` spec ("A turn is bounded and leaves no process behind") and its design (decision 7, "Whole-group shutdown") promise that one group kill ends the agent and every helper. A helper that calls `setsid` is not in that group, so the promise does not hold.

The runtime gives every attempt a new worktree (`<run_dir>/worktrees/<node>-a<attempt>`). When an attempt fails, `_fail` in `runtime.py` saves the node's owned files from that worktree into `<run_dir>/salvage/<node>` (BOD-308) unless the attempt was rejected, removes the worktree, and the next attempt restores the salvage. Salvage is the path by which a retry reuses a failed checkout's content.

## Goals / Non-Goals

**Goals**

- When `run_turn` returns, every descendant of the agent is gone, including ones that called `setsid` or double-forked, or the result says cleanup is unverified.
- The ACP client sends no process-group signal on any path.
- Shutdown ends within a stated bound, with no use of the default thread pool.
- An attempt whose cleanup is unverified fails, and nothing from its checkout reaches a retry.

**Non-Goals**

- Processes the agent starts through another daemon (`docker`, `systemd-run`). They are not its descendants, and nothing here finds or ends them (ADR-055 Decision 3).
- The default OpenCode executor and `executors.py`. Their group kill by number is a follow-up story (ADR-055 Decision 5).
- Platforms other than Linux. An ACP attempt there is refused.
- Making ACP the default executor. That stays a separate change, after this one's live check passes.

## Decisions

1. **The supervisor module.** A new `verdict/orchestration/acp_reaper.py` (the name in the findings), stdlib only, run as `python -I <path to acp_reaper.py> -- <agent argv>`. Steps:
   1. Call `prctl(PR_SET_CHILD_SUBREAPER, 1)` through `ctypes` (option 36, value 1). If `ctypes` cannot load libc or the call fails, exit 70 before starting the agent.
   2. Start the agent with the supervisor's own stdin, stdout and stderr (the client's pipes), working directory and environment. Do not pass the control or status pipe to it.
   3. Wait until the agent exits, or the control pipe carries "kill" or reaches end of file.
   4. Sweep: list the supervisor's own children by scanning `/proc/<pid>/stat` for a parent pid equal to its own, send each SIGKILL by pid, call `waitpid(-1, WNOHANG)` until it reports nothing more, and repeat until `waitpid` reports ECHILD or 3 s have passed. The agent is one of these children if it is still running.
   5. Write the agent's exit status to the status pipe, then exit 0 on ECHILD or 71 if children survived.

   Signalling by pid is safe here because the sweep signals only children it has not yet reaped, and an unreaped pid cannot be reused (findings, option d). The scan uses `/proc` parent pids, not `/proc/<pid>/children`, which needs `CONFIG_PROC_CHILDREN` and is unverified on the CI kernels. The listing and the kill are injectable so a unit test can show that every kill target came from the listing.

   The status goes over its own pipe because the agent's stdout carries the ACP messages.

2. **The client starts the supervisor, not the agent.** `run_turn` refuses before it starts anything when `sys.platform` is not Linux, and returns a typed failure of a new kind, `containment_unavailable`. Otherwise it creates a control pipe and a status pipe, starts the supervisor with `create_subprocess_exec` and `pass_fds` set to the supervisor's ends only, and, right after the spawn, opens a pidfd for the supervisor and checks that the supervisor's parent is the client. The agent's stdio reaches the client through the supervisor exactly as it does today, so the ACP reader and writer do not change. If the supervisor exits 70, the client returns `containment_unavailable`; the agent never ran.

3. **Shutdown sends no group signal.** `_Run.shutdown` and the spawn-cancel cleanup both:
   1. close the agent's stdin when polite, and wait up to the exit grace for the agent's exit status on the status pipe;
   2. write "kill" to the control pipe and close it (closing alone also works: the supervisor treats end of file as "kill");
   3. wait for the supervisor to exit for at most the supervisor bound (proposed: 5 s, above the supervisor's 3 s sweep);
   4. if it has not exited, send SIGKILL to the supervisor through its pidfd (the only signal the client sends) and wait at most one drain bound for it to go;
   5. drain stdout and stderr for at most the existing drain bound, then close the client's read ends.

   None of these steps uses `asyncio.to_thread` or the default executor. The result carries `contained: bool`: true only when the supervisor exited 0, that is, reported ECHILD. The `acp-client` spec states the total bound (exit grace + supervisor bound + the drain bounds) as a number for the default graces.

   If the client process itself dies, the control pipe reaches end of file and the supervisor sweeps without the client.

4. **The executor fails an unverified attempt.** In `acp_executor.py`, a turn whose `contained` is false gives a not-ok `WorkerTerminal` whose error starts `containment_unverified:` and which sets a new typed field, `quarantine_checkout=True`, even when the turn itself ended well. A turn that failed with `containment_unavailable` gives a not-ok terminal whose error starts `containment_unavailable:`.

5. **The runtime quarantines the checkout.** In `runtime.py` `_fail`, a terminal with `quarantine_checkout` set skips the salvage save from that worktree (salvage saved by earlier attempts is left as it is), skips the worktree removal, and emits a `checkout_quarantined` event with the node, attempt and worktree path. The next attempt gets a new worktree as it does today. A typed field, not a match on the error text, carries the decision, because the runtime's choice to keep or discard files must not depend on wording.

6. **Fail closed, never fall back.** No code path sends `os.killpg` or signals the agent's group when the supervisor is unavailable. The refusal is the whole behaviour.

## Test design

From the findings (section 7). Real subprocesses, Linux only (`skipif` not Linux), a unique pid file per test under `tmp_path`. The fake agent is a Python script that starts a helper and then exits.

- **All descendants gone.** Parametrize the helper kind over {same group, `setsid`, double-fork}. The helper is `sleep 30` plus a file it writes after 1 s. After `run_turn` returns, `/proc/<helper pid>` is absent and the file was never written. The same for the deadline path and for cancel during spawn.
- **No group signal.** Patch `os.killpg` in the client process to raise, and expect zero calls on every path: normal end, deadline, repeated cancel, leader already reaped, cancel during spawn. Record `os.kill` and `signal.pidfd_send_signal` targets: none, or only the supervisor. A bystander `sleep` in its own session survives. Unit-test the sweep with an injected child listing and kill: every kill target is in the listing.
- **Bounded.** Occupy the default executor (`loop.set_default_executor(ThreadPoolExecutor(1))` with a blocked task) and assert shutdown returns within the stated bound. A fake supervisor that never exits ends in `contained=False` within the client's bound.
- **Unavailable.** Force the `prctl` failure with an environment switch that only the supervisor reads: the result is `containment_unavailable`, and the agent never started.
- **Interpreters.** The pull-request CI job runs Python 3.10 only (nightly runs 3.10 to 3.12). The 3.12 run is a local `uv run --python 3.12 python -m pytest tests/test_acp_client_containment.py`, with its output in the pull request. Per the findings, the supervisor is its own interpreter process, so the client's child-watcher differences between versions cannot affect containment.
- **Not in CI.** No test uses `unshare` or a pid namespace to force pid reuse: unprivileged user namespaces on the CI runners are unverified.

## Risks / Trade-offs

- **Gaps the findings name.** If the supervisor is killed from outside, its adopted children go to init and nothing ends them. A descendant that makes itself a subreaper is not covered either. Both end as `contained=False`, a failed attempt and a quarantined checkout, never as a pass.
- **One more process per attempt.** A short-lived Python interpreter. Its start-up time is not measured yet.
- **Refusal on hosts without it.** On a host where `prctl` fails, every ACP attempt is refused. ACP is opt-in, so the default executor is unaffected.
- **Quarantined worktrees stay on disk** until someone removes them. The event names each one.
- **Slice landing order.** The supervisor module has no production caller until the client starts it, so `scripts/check_reachability.py` would report it as an orphan module if slice A merged alone. Slices A and B1 land together through one `integration/1452-acp-containment` branch (AGENTS.md, Workflow step 5).

## Security / trust implications

The supervisor gets the agent's environment and must not log it. It runs with no extra privileges: `PR_SET_CHILD_SUBREAPER` needs none (findings, option d). The control and status pipes never reach the agent, so the agent cannot stop its own sweep through them.

## Routing / context / memory implications

None. No route, admission or memory change.

## Migration / rollback

ACP is opt-in and stays so. Rolling back is reverting the build pull requests; the default executor is not touched.

## ADR impact

[ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md), Proposed, amends ADR-054 Decision 7. ADR-054 is not edited.

## Open questions

- **Failure class for `containment_unavailable`.** It is a host problem, not a route problem, so it should not cool the route; then the node's attempt budget ends it as BLOCKED. Slice B2 checks how `recovery.py` classifies the prefix and records the class in the `acp-executor` spec.
