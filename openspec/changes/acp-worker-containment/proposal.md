# Contain an ACP worker's processes

## Why

The ACP client ends an attempt by sending SIGKILL to a process-group number (`os.killpg` in `_Run.shutdown`, and `os.killpg(os.getpgid(...))` when the caller cancels during spawn), while asyncio's child watcher reaps the agent on its own schedule. A helper the agent started with `setsid` is not in the group and is never ended, and it can keep writing to the attempt's checkout after the result is returned. Three review rounds on #1448 patched this and each left a hole.

Revision 1 of this change chose a subreaper supervisor; its review found 14 problems, nine from tracking processes by pid. Revision 2 recommended a cgroup scope but launched the agent behind a gate process with two inherited descriptors, a `go` byte and cgroup path checks; its review found 17 problems (8 high), all in that launch protocol. Revision 3 keeps the cgroup scope and removes the protocol: the agent is started directly by `systemd-run --scope`, systemd puts it in the scope before its first instruction, and everything afterwards is done through systemd by unit name.

How this serves the mission (ETHOS.md): ACP workers are how Verdict drives free-model agents through one executor, and a worker whose helpers outlive its attempt has not done its task safely, so ACP cannot leave opt-in until this holds. It adds no route or model choice and no new dependency.

## What Changes

The decisions are in [ADR-056](../../../docs/adr/ADR-056-acp-worker-containment.md) (Proposed, revision 7). In short:

- **Mechanism (recommended, Option C):** each ACP attempt runs in its own transient systemd user scope, started directly: `systemd-run --user --scope --quiet --unit=verdict-acp-<token>.scope ... -- <agent>`. There is no gate, no extra descriptor and no `go`. Cleanup is `systemctl --user kill`, `stop` and `show` by unit name, and "verified" means the launcher was reaped and the unit reads `not-found` on two reads at least 200 ms apart (`inactive`/`success` is not evidence).
- **Three exclusive outcomes:** case A, launched and cleanup verified, keeps the turn's own result; case B, refused before any launch (`containment_unavailable`), blocks the node with no route cooldown and quarantines nothing; case C, anything else after launch (`containment_unverified`), fails the attempt and keeps the checkout quarantined.
- **Quarantine:** a marker file written and flushed before the spawn, deleted only on proof. The runtime honours it in the shared worktree-removal helper, in `add_worktree`, in `_fail`, and in `_attempt` before any commit, whatever the terminal says.
- **Landing:** the runtime quarantine lands first, inert. The mechanism, the client and the executor follow in one merge through an integration branch.
- The `acp-client` and `acp-executor` texts are corrected to promise only this.

Not in this change: the default OpenCode executor (`executor_opencode.py` `_kill_process_group`), `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`) and `runtime.py` `subprocess_runner`, which also signal a group by number. They are a follow-up story once ACP has a live result.

## Capabilities

### New Capabilities

- `orchestration-acp-containment`: how an ACP attempt's processes are contained and ended, and what happens when that cannot be done or proved.

## Impact

Build files, by merge (`tasks.md`):

- **Merge 1:** `verdict/orchestration/contracts.py` (one event type), `verdict/orchestration/runtime.py` (`Git._remove_worktree_unlocked`, `Git.remove_worktree`, `Git.add_worktree`, `DagRuntime._fail`, `DagRuntime._attempt`) and its tests.
- **Merge 2:** a new `verdict/orchestration/acp_containment.py` (argv builder, preflight, cleanup, verification), `verdict/orchestration/acp_client.py`, `verdict/orchestration/acp_executor.py`, `verdict/orchestration/recovery.py` (two classifier entries), their tests including a mandatory unprivileged CI test, and the `acp-client` and `acp-executor` spec texts.

One new event type (`acp_worker_quarantined`, `contracts.py`), a `verdict doctor` check and a scheduled sweep timer; no schema, config or receipt change, and no new dependency. Option C runs the `systemd-run` and `systemctl` binaries that are already on the host. The default executor is unchanged.

Invariants this touches (AGENTS.md): attempts are bounded. Shutdown gets one stated deadline, tested with a saturated default executor and with a `systemctl` that never answers. Because it touches an invariant, this is a slow-lane change: the operator approves this design before any code.

## Evidence boundary

- **KNOWN.**
  - Probes on this host (systemd 249, kernel 6.8, unprivileged; ADR-056 "Probe record"):
    - `systemd-run --user --scope` execs the command in its own pid, inside the scope at its first instruction, with stdio passed through.
    - `systemctl --user kill` then `stop`, by name, ended scopes holding `setsid` and double-forked helpers, a 364-process tree, and a continuously forking adversary of about 270 processes, each ending `not-found`, `inactive`, `Result=success` (651 to 910 ms for the adversary).
    - Without `--collect`, a scope that ended by timeout stays visible as `failed`.
    - `reset-failed` on a failed scope with live processes turns it into `inactive`, `Result=success` with the processes still alive and the unit still loaded; only `not-found` is evidence (ADR-056 P4-1).
    - A scope left empty by a killed launcher stays `active` until `stop`.
    - After a controller `SIGKILL`, `RuntimeMaxSec` ended a scope whose processes ignored `SIGTERM` in about 5.8 s (3.2 s with `KillSignal=SIGKILL`). One host, one version: a backstop, not a bound.
    - Cgroup v2 cannot rename a directory (`EPERM`).
  - Systemd source (v249, v259): the launcher is placed in the scope before the exec; v259 expands `$` in agent arguments unless told not to.
  - Revision 2's CI run (https://github.com/mrnicholasbcarter-code/verdict-core/actions/runs/46630140380): systemd 259, kernel 7.0, user manager running, `systemd-run --user --scope` works.
  - Research findings on #1452: a group signal does not reach a `setsid` helper; an unreaped zombie leader pins its group id.
- **INFERRED.** The deadline chosen in the design is enough, given 3 to 910 ms in the probes.
- **NOT AVAILABLE / unverified.**
  - Any behaviour of systemd 259 beyond its source: the same-pid property, stdio and `$` expansion are proven by the mandatory CI test, not before.
  - The time to empty at `RuntimeMaxSec` on any other host.
  - Whether the operator's installed services reach the user manager at attempt time (this host's `verdict-serve.service` does).
  - Any Verdict code for either option.

## Acceptance criteria

From #1452 and the reviews, on Linux, against real processes:

- After `run_turn` returns with the result saying contained, on every exit path (normal end, deadline, repeated cancel, agent already reaped, cancel during spawn), the named scope holds no process: one helper in the agent's group, one that called `setsid`, and one that double-forked, each shown to exist before shutdown, are all gone, counted by liveness (state other than `Z`) and by the unit's absence.
- The ACP client sends no signal to any process number on any path; it ends the scope only by `systemctl kill` and `stop` on the unit name.
- Shutdown ends within one stated deadline with the default executor saturated, and when `systemctl` never answers.
- Where nothing was launched because containment cannot be set up (case B), the attempt is refused before the agent runs, the outcome is distinct, blocks without a route cooldown, and quarantines nothing. **Any failure after the launch call needs verified cleanup (the turn keeps its own result) or is `containment_unverified`.**
- When cleanup is unverified, the attempt fails and its checkout is quarantined, also after a cancellation that produces no terminal and after the controller's death. No retry, salvage, removal or commit touches it, including an OK terminal.
- The guarantee is worded as the named scope's cgroup tree, and the same-uid migration, other-daemon and lost-manager exclusions are stated in the spec and the index.
- The `acp-client` and `acp-executor` texts promise only what the code does.
- (post-merge) A live ACP run on installed main whose agent starts a helper that outlives it leaves no descendant and records verified cleanup.
