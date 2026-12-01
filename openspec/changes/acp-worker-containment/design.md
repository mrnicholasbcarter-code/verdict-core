# Design: containing an ACP worker's processes

## Context

The decisions, both mechanisms in full, their sources and the review's findings are in [ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md) (Proposed, revision 2). This file says how the recommended mechanism, Option C (a cgroup v2 scope per attempt), is built. If the operator chooses Option S instead, sections 1 to 3 below are replaced by ADR-055 S1 to S10, and the rest stands.

Facts about the kernel, systemd and Python come only from the sources listed in ADR-055: the research findings on #1452, the Step 1 probes on this host and in CI run https://github.com/mrnicholasbcarter-code/verdict-core/actions/runs/46630140380, the Linux v6.8 cgroup-v2 documentation, the named man pages, and CPython 3.10 `Lib/subprocess.py`. What those sources mark unverified stays unverified here.

Code on main today:

- **ACP client.** `verdict/orchestration/acp_client.py` starts the agent with `create_subprocess_exec(..., start_new_session=True)`. `_Run.shutdown` sends `os.killpg(self.proc.pid, signal.SIGKILL)`, and the spawn-cancel cleanup sends `os.killpg(os.getpgid(proc.pid), signal.SIGKILL)`. The `acp-client` spec ("A turn is bounded and leaves no process behind") and its design decision 7 ("Whole-group shutdown") promise that one group kill ends every helper. That promise does not hold for a `setsid` helper.
- **Runtime.** `verdict/orchestration/runtime.py` gives each attempt a new worktree, `<run_dir>/worktrees/<node>-a<attempt>`, created by `Git.add_worktree` in `DagRuntime._attempt`. `Git.remove_worktree` is called from `_attempt` (when a node is blocked before dispatch, once the commit is on its branch, and in the outer `finally`), from `DagRuntime._fail` (its own `finally`) and from `DagRuntime._integrate_node`.
- **Salvage.** `_fail` saves the node's owned files to `<run_dir>/salvage/<node>` (BOD-308) unless the attempt was rejected, and the next attempt restores them.
- **Cancellation.** `_attempt` awaits `_execute` inside a first `try` whose `finally` only releases the origin pin. A cancellation there skips the second `try` and its removal.
- **`worker_blocked` rebuild.** `_attempt` rebuilds an ok `WorkerTerminal` into a `worker_blocked:` failure by copying named fields.
- **Classifier.** `recovery.py` maps `harness_configuration:` to BLOCK with no route cooldown.
- **Prior art.** `verdict/orchestration/controller_operations.py` already ends supervised workers by writing `cgroup.kill` and waiting for `populated=0` within a timeout.

## Goals / Non-Goals

**Goals**

- When `run_turn` returns, every descendant of the agent is gone, including `setsid` and double-forked ones, or the result says cleanup is unverified.
- The ACP client signals no process and no process group by number on any path.
- Shutdown ends within a stated bound, using neither the default executor nor `asyncio.to_thread`.
- An attempt whose cleanup is unverified fails, and nothing from its checkout reaches a retry, the salvage directory or a removal, whatever path ends the attempt.
- Refusal is one distinct outcome that neither quarantines nor retries on another route.

**Non-Goals**

- Processes the agent starts through another daemon (`docker`, `systemd-run`), and a same-uid process that deliberately migrates itself out of its scope (ADR-055 Decision 3, C10).
- The OpenCode executor, `executors.py` and `runtime.py` `subprocess_runner` (ADR-055 Decision 5).
- Making ACP the default executor.

## Decisions

### 1. The containment module: `verdict/orchestration/acp_containment.py`, stdlib only

The client side (a library):

- `scope_argv(unit, runtime_max_s, gate_args, agent_argv) -> list[str]` builds `systemd-run --user --scope --quiet --collect --unit=<unit> --property=RuntimeMaxSec=<n> -- <sys.executable> -I <this file> --gate -- <agent argv>`. The unit name is `verdict-acp-<secrets.token_hex(16)>.scope`.
- `check_scope(ready_path, unit, own_cgroup) -> ScopeHandle | Refusal` runs the checks of ADR-055 C3. The handle records the directory's `(st_dev, st_ino)`.
- `kill_and_wait(handle, bound_s) -> bool` writes `1` to `cgroup.kill`, then polls `cgroup.events` every 10 ms until `populated 0`, until the directory is gone or has another `(st_dev, st_ino)`, or until the bound passes. It returns true only for the first two. It shares its core with `controller_operations.py`'s absence check; moving that core into one function is part of the build if it fits the slice.
- `poll_empty(handle, bound_s) -> bool` does the same wait without the kill, for the polite exit grace.

The gate (`python -I acp_containment.py --gate -- <agent argv>`):

1. Read `/proc/self/cgroup`, write `ready <path>\n` to the status descriptor, and block reading the control descriptor.
2. On exactly `go\n`, close both descriptors and `os.execvp` the agent. On anything else, or end of file, exit 70.

The gate receives the descriptors through `pass_fds`; their numbers come on its command line.

The module never calls `os.kill`, `os.killpg`, `signal.pidfd_send_signal` or any other process signal.

### 2. The client: `run_turn` and `_Run.shutdown`

1. **Platform.** Refuse with `containment_unavailable` before creating anything when `sys.platform` is not Linux, or when `systemd-run` is not on `PATH`.
2. **Spawn.** Create the control and status pipes and spawn `scope_argv(...)` with `create_subprocess_exec`: the agent's stdio pipes, and `pass_fds` for the gate's two ends only. `start_new_session=True` stays. It no longer serves cleanup; it keeps the agent out of the client's terminal session.
3. **Check.** Read the `ready` line within the spawn bound (proposed 10 s, for a cold user manager). Run `check_scope`. On success write `go`. On any failure, or no `ready` line, close the control pipe. The gate exits 70, or `systemd-run` already failed. Then verify that whatever started is gone:
   - if a handle exists, run `kill_and_wait`;
   - if not, give the transport a bounded wait for `systemd-run`, which is the client's own child and either exits or blocks on a closed pipe.

   The outcome is `containment_unavailable` only when that verification succeeds, and unverified otherwise (precedence, ADR-055 Decision 2).
4. **Shutdown, every path.** Exactly one cleanup task per turn, shielded from cancellation and awaited again on each repeated cancellation until it ends or its bound passes:
   1. close the agent's stdin when polite, and `poll_empty` up to the exit grace;
   2. `kill_and_wait` up to the kill bound (proposed 2 s);
   3. drain stdout and stderr up to the drain bound, then close the client's read ends;
   4. give the transport a bounded wait to reap the agent, which by now is dead or verified unreachable.

   No step uses `asyncio.to_thread` or the default executor. No step waits without a bound on stdio end of file or `Process.wait`.
5. **Result.** The turn result gets `contained: bool` and `containment: "verified" | "unverified" | "unavailable"`. The cleanup outcome goes into a containment record owned by the caller before any `CancelledError` propagates, so the executor can act on it while it re-raises.
6. **Bound.** The `acp-client` spec states the total as a number for the default graces: exit grace, plus kill bound, plus drain bound, plus reap bound, plus spawn bound on the refusal path.
7. **Partial spawn.** If `create_subprocess_exec` raises, the client closes every pipe end it created. No process exists, so the outcome is `containment_unavailable`.

### 3. The executor: `acp_executor.py`

- **Before calling `run_turn`:** write `<worktree path>.containment`, a sibling of the worktree directory, with `{"state": "pending", "unit": ..., "attempt": ...}`.
- **`verified`:** delete the marker and map the turn's result as today.
- **`unavailable`:** delete the marker and return a not-ok terminal starting `containment_unavailable:`.
- **`unverified`:** rewrite the marker as `{"state": "unverified", ...}`, keep it, and return a not-ok terminal starting `containment_unverified:`, even when the turn ended well.
- **On `CancelledError`:** apply the same rule from the containment record, then re-raise. If the record is missing, the marker stays.
- **`recovery.py`:** `containment_unavailable:` gives BLOCK with no route cooldown, as `harness_configuration:` does. `containment_unverified:` gives a retry on the node's attempt budget with no route cooldown.

### 4. The runtime: `runtime.py`, landing first and inert

- `Git.remove_worktree(path)` returns without removing anything when `<path>.containment` exists. This one change covers every caller.
- `Git.add_worktree(path, ...)` refuses a path whose marker exists. `_attempt` then records the attempt as quarantined and goes on with the next attempt number.
- `DagRuntime._fail` skips the salvage save when the attempt's marker exists. Salvage from earlier attempts stays.
- `DagRuntime._attempt` emits one `checkout_quarantined` event (node, attempt, worktree path) when the attempt ends with its marker present. That covers the outer `finally` and the cancellation path out of the first `try`, where the event is best effort before re-raising; the marker is the authority.
- The `worker_blocked` rebuild is unchanged, because quarantine does not ride on the terminal. A test pins that an ok terminal rebuilt into `worker_blocked:` with a marker present still quarantines.

## Test design

Two kinds of test, kept in separate classes.

**Expected success: helpers that really existed are really gone.** The tests need real processes on Linux with a working `systemd-run --user`. On GitHub Actions they must run, and they fail if `systemd-run --user --scope` is unavailable, so a runner change cannot turn them into silent skips: the Step 1 probe shows the runner image has it. Elsewhere they skip with the reason.

- **Fake agent.** It starts the helper kinds {same group, `setsid`, double-fork}. Each helper writes `ready <pid>` to its own file under `tmp_path` once it runs in its final form: after `setsid`, or after the intermediate parent has exited. The agent then tells the test it is ready over its ACP stdout. The test asserts every readiness file exists before it starts shutdown.
- **Helper behaviour.** Each helper sleeps 30 s and writes a second file after 1 s.
- **After `run_turn` returns.** `containment` is `verified`. Each helper's `/proc/<pid>` is absent. Its second file was never written. The scope's cgroup directory is gone or `populated 0`.
- **Paths.** Normal end, deadline, repeated cancel, the agent exiting by itself first, and cancel during spawn.
- **Cancellation.** Assert the cleanup outcome, that is the containment record, the marker state and helper absence, separately from asserting that `CancelledError` propagated.

**Forced failure: the outcome is right and nothing is left behind.**

- **Refusal.**
  - `sys.platform` patched.
  - `systemd-run` missing from `PATH`.
  - A fake `systemd-run` that exits non-zero.
  - A fake that runs the gate outside any scope, so the C3 check fails.

  Each gives `containment_unavailable`, the agent's readiness file never appears, no marker is left, and the node is BLOCKED with no route cooldown and no quarantine event.
- **Unverified.** A fake cgroup directory under `tmp_path` whose `cgroup.events` stays at `populated 1`, or whose `cgroup.kill` is not writable, gives `contained=False` within the bound, keeps the marker as `unverified`, and gives a `containment_unverified:` terminal.
- **No signal by number.** In the client process, `os.kill`, `os.killpg`, `signal.pidfd_send_signal`, `asyncio.subprocess.Process.kill` and `Process.terminate` are patched to raise and record. Zero calls on every path above.
- **Bounded.** The default executor is replaced by `ThreadPoolExecutor(1)` holding a blocked task, and shutdown returns within the stated bound.
- **Runtime (merge 1).** With a hand-made marker, `Git.remove_worktree` leaves the worktree. `_fail` saves no salvage from it. `add_worktree` refuses the path. A retry's worktree does not contain the quarantined attempt's changed file. One `checkout_quarantined` event is emitted. With a fake executor whose task is cancelled, the marker-bearing worktree survives and is never reused.

**Interpreters.** The pull-request CI job runs Python 3.10. The containment tests also run locally on 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_containment.py tests/test_acp_client_containment.py`), with the output in the pull request.

**Not in CI.** Nothing relies on `unshare` or pid namespaces, which are restricted on the runner (ADR-055, Step 1).

## Risks / Trade-offs

- **Dependency on the user manager.** Hosts without one refuse ACP attempts. The default executor is unaffected.
- **Controller death.** The scope runs until `RuntimeMaxSec`, and the checkout stays quarantined (ADR-055 C8).
- **Deliberate escape.** A same-uid process can, per the kernel documentation, migrate itself within the user's delegated subtree. This was not probed (ADR-055 C10).
- **Cost per attempt.** One `systemd-run` call (19 to 27 ms on this host) and one short `python -I` gate.
- **Quarantined worktrees stay on disk** until someone removes them. Each has an event and a marker.

## Security / trust implications

The gate gets the agent's environment and must not log it. Neither the gate nor the client needs privileges. The control and status descriptors are closed before the agent starts, so the agent cannot use them. The marker sits outside the worktree, but it is not a security boundary: a surviving same-uid process could delete it. It exists for the runtime's correctness, not against a hostile agent.

## Routing / context / memory implications

None. No route, admission or memory change.

## Migration / rollback

ACP is opt-in and stays so. Rollback is reverting merge 2, then merge 1. Merge 1 alone changes nothing, because no marker is written.

## ADR impact

[ADR-055](../../../docs/adr/ADR-055-acp-worker-containment.md), Proposed, amends ADR-054 Decision 7. ADR-054 is not edited.

## Open questions

- Whether `verdict orchestrate` under the operator's installed services reaches the user manager (`XDG_RUNTIME_DIR`). The live check answers it. If it does not, the attempt is refused, which is safe but makes ACP unusable there until the environment is fixed.
