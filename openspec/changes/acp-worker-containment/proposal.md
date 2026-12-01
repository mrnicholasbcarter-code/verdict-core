# Contain an ACP worker's processes with a subreaper supervisor

## Why

The ACP client ends an attempt by sending SIGKILL to a process-group number (`os.killpg` in `_Run.shutdown`, and `os.killpg(os.getpgid(...))` when the caller cancels during spawn) while asyncio's child watcher reaps the agent on its own schedule. A helper the agent starts with `setsid` is not in that group, so nothing ends it, and it can keep writing to the attempt's checkout after the executor has returned its result. The number itself can, in principle, come to name another process group. Three review rounds on #1448 tried to patch this and each left a hole. Issue #1452 asks for one mechanism that is right by construction, and the research findings posted on it compare four.

How this serves the mission (ETHOS.md): ACP workers are how Verdict drives free-model agents through one executor, and a worker whose helpers outlive its attempt has not done its task safely, so ACP cannot leave opt-in until this holds. It adds no route or model capacity by itself.

## What Changes

The decisions are in [ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md), Proposed. In short:

- A new stdlib-only supervisor module. The client starts it instead of the agent; it marks itself a child subreaper (`prctl(PR_SET_CHILD_SUBREAPER)` through `ctypes`), starts the agent, and when the agent exits or the client's control pipe says "kill" or closes, kills and reaps every process it has adopted until `waitpid(-1)` reports ECHILD, within 3 s. It reports the agent's exit status, and whether ECHILD was reached.
- The ACP client sends no process-group signal on any path. Its one last resort is SIGKILL to the supervisor alone, through a pidfd, when the supervisor does not exit within the client's bound. The turn's result says whether cleanup was verified.
- Linux only, fail closed: where the supervisor cannot be set up, the ACP attempt is refused before the agent starts. No fallback to group signalling.
- Cleanup that is not verified fails the attempt, and its checkout is quarantined: left in place, not salvaged, not removed, not used by a retry.
- The `acp-client` and `acp-executor` specs and the `acp-client` design are corrected to promise only this.

Not in this change: the default OpenCode executor (`executor_opencode.py` `_kill_process_group`) and `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`), which also signal a group by number. They are a separate follow-up story (ADR-055 Decision 5). ACP stays opt-in until this change is built and its live check passes.

## Capabilities

### New Capabilities

- `orchestration-acp-containment`: how an ACP attempt's processes are contained and ended, and what happens when that cannot be done or proved.

## Impact

Build files (by slice, in `tasks.md`): a new `verdict/orchestration/acp_reaper.py` (the supervisor); `verdict/orchestration/acp_client.py`; `verdict/orchestration/acp_executor.py`; `verdict/orchestration/contracts.py` and `verdict/orchestration/runtime.py` (quarantine); new and existing tests under `tests/`; the `acp-client` and `acp-executor` change texts. No CLI, schema, config or receipt change, and no new dependency. The default executor is unchanged.

Invariants this touches (AGENTS.md): attempts are bounded. Shutdown gets a stated bound, tested with a saturated default thread pool and with a supervisor that never exits. Because it touches an invariant, this is a slow-lane change: the operator approves this design before the build.

## Evidence boundary

- **KNOWN** (research findings on #1452: kernel and CPython sources read, local probes with throwaway `sh` and `sleep` children on this host): a subreaper supervisor adopted `setsid` and double-forked orphans, killed them, and `waitpid(-1)` reported ECHILD, on Python 3.10 and 3.12; a group signal does not reach a helper that called `setsid`; an unreaped zombie leader pins its group id; joining the group of an agent started in its own session fails with EPERM.
- **INFERRED:** the supervisor is about 100 lines (the findings' estimate); the client's bound for the supervisor (5 s, proposed in `design.md`) is long enough for the 3 s sweep.
- **NOT AVAILABLE / unverified:** a cgroup scope or the systemd user manager on CI runners; unprivileged user namespaces on CI runners; `/proc/<pid>/children` on CI kernels; any run of the supervisor itself, which is not written yet; a live ACP run with a helper that outlives the agent.

## Acceptance criteria

From #1452, all on Linux, against real subprocesses:

- After `run_turn` returns on every exit path (normal end, deadline, repeated cancel, leader already reaped, cancel during spawn), no descendant of the agent is alive: one in the agent's group, one that called `setsid`, and one that double-forked.
- The client sends no process-group signal on any path.
- Shutdown ends within its stated bound with the default thread pool saturated, and when the supervisor never exits.
- Where the supervisor cannot be set up, the attempt is refused before the agent starts.
- When cleanup cannot be verified, the attempt fails and its checkout is quarantined, not reused by a retry.
- The `acp-client` spec and design promise only what the code does.
- (post-merge) A live ACP run on installed main whose agent starts a helper that outlives it leaves no descendant and records verified cleanup.
