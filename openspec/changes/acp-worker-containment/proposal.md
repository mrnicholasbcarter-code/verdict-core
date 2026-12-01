# Contain an ACP worker's processes

## Why

The ACP client ends an attempt by sending SIGKILL to a process-group number (`os.killpg` in `_Run.shutdown`, and `os.killpg(os.getpgid(...))` when the caller cancels during spawn), while asyncio's child watcher reaps the agent on its own schedule. A helper the agent starts with `setsid` is not in that group, so nothing ends it, and it can keep writing to the attempt's checkout after the executor has returned its result. Three review rounds on #1448 patched this and each left a hole. Issue #1452 asks for one mechanism that is right by construction.

Revision 1 of this change chose a subreaper supervisor. Its cross-family design review found 14 problems, nine of them from tracking processes by pid from user space. Revision 2 specifies two mechanisms in full and recommends a cgroup v2 scope per attempt, where the kernel defines the set of processes.

How this serves the mission (ETHOS.md): ACP workers are how Verdict drives free-model agents through one executor, and a worker whose helpers outlive its attempt has not done its task safely, so ACP cannot leave opt-in until this holds. It adds no route or model capacity by itself.

## What Changes

The decisions are in [ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md) (Proposed). In short:

- **Mechanism (recommended, Option C):** each ACP attempt runs in its own transient systemd user scope (`systemd-run --user --scope`). A small gate inside the scope starts the agent only after the client has checked the scope and sent `go`. Shutdown writes `1` to the scope's `cgroup.kill` and waits for `cgroup.events` to say `populated 0`, within a bound. The client signals no process or group by number. ADR-055 also specifies a subreaper supervisor (Option S) in full, as the alternative.
- **Fail closed:** where containment cannot be set up, the attempt is refused before the agent runs, as one distinct outcome (`containment_unavailable`). It blocks the node with no route cooldown, does not quarantine, and is never used when agent code may have run.
- **Unverified cleanup:** the attempt fails (`containment_unverified:`), and its checkout is quarantined by a marker file that is written before launch and deleted only on proof. The runtime honours the marker at every point where it would remove, salvage or reuse a worktree, including after a cancellation that produces no terminal.
- **Landing:** the runtime quarantine lands first, inert. The mechanism, the client and the executor follow in one merge through an integration branch.
- The `acp-client` and `acp-executor` texts are corrected to promise only this.

Not in this change: the default OpenCode executor (`executor_opencode.py` `_kill_process_group`), `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`) and `runtime.py` `subprocess_runner`, which also signal a group by number. They are a follow-up story (ADR-055 Decision 5). ACP stays opt-in until this change is built and its live check passes.

## Capabilities

### New Capabilities

- `orchestration-acp-containment`: how an ACP attempt's processes are contained and ended, and what happens when that cannot be done or proved.

## Impact

Build files, by merge (`tasks.md`):

- **Merge 1:** `verdict/orchestration/runtime.py` (`Git.remove_worktree`, `Git.add_worktree`, `DagRuntime._fail`, `DagRuntime._attempt`) and its tests.
- **Merge 2:** a new `verdict/orchestration/acp_containment.py` (the scope and the gate), `verdict/orchestration/acp_client.py`, `verdict/orchestration/acp_executor.py`, `verdict/orchestration/recovery.py` (two classifier entries), their tests, and the `acp-client` and `acp-executor` texts.

No CLI, schema, config or receipt change, and no new dependency. Option C runs the `systemd-run` binary that is already on the host. The default executor is unchanged.

Invariants this touches (AGENTS.md): attempts are bounded. Shutdown gets a stated bound, tested with a saturated default executor and with cleanup that never empties. Because it touches an invariant, this is a slow-lane change: the operator approves this design before the build.

## Evidence boundary

- **KNOWN.**
  - Step 1 probes, recorded in ADR-055 (this host, and CI run https://github.com/mrnicholasbcarter-code/verdict-core/actions/runs/46630140380):
    - cgroup v2 and a working systemd user manager on both.
    - `systemd-run --user --scope` works on both.
    - The scope's `cgroup.kill` is writable by the user on both.
    - `cgroup.kill` ended a scope holding `setsid` and double-forked helpers in 12 ms on this host (user scope) and 15 ms on CI (root scope), with nothing left.
  - Research findings on #1452: a group signal does not reach a `setsid` helper; an unreaped zombie leader pins its group id; a subreaper supervisor reaped `setsid` and double-forked orphans on Python 3.10 and 3.12.
  - The repository already treats `cgroup.kill` plus `populated=0` as the worker-absence authority for supervised workers (`controller_operations.py`).
- **INFERRED.** The kill bound of 2 s is enough, given 12 to 15 ms in the probes.
- **NOT AVAILABLE / unverified.**
  - A kill through a user scope on CI (only writability was probed).
  - Whether `systemd-run --scope` execs in the same process on systemd 259.
  - How systemd ends a scope at `RuntimeMaxSec`.
  - Whether a same-uid process can migrate itself out of a user scope.
  - Whether the operator's installed services reach the user manager.
  - Any Verdict code for either option.

## Acceptance criteria

From #1452 and the review, on Linux, against real processes:

- After `run_turn` returns on every exit path (normal end, deadline, repeated cancel, agent already reaped, cancel during spawn), no descendant of the agent is alive: one in its group, one that called `setsid`, and one that double-forked, each shown to exist before shutdown began. Otherwise the result says cleanup is unverified.
- The ACP client signals no process or group by number on any path.
- Shutdown ends within its stated bound with the default executor saturated, and when cleanup never empties.
- Where containment cannot be set up, the attempt is refused before the agent runs. The outcome is distinct, blocks without a route cooldown, and quarantines nothing.
- When cleanup is unverified, the attempt fails and its checkout is quarantined, also after a cancellation that produces no terminal. No retry, salvage or removal touches it.
- The `acp-client` and `acp-executor` texts promise only what the code does.
- (post-merge) A live ACP run on installed main whose agent starts a helper that outlives it leaves no descendant and records verified cleanup.
