# Design: containing an ACP worker's processes

## Context

[ADR-056](../../../docs/adr/ADR-056-acp-worker-containment.md) holds the decision, the sources, the probes and the answer to each review finding. This file turns the recommended option, C (revision 3), into build detail. If the operator chooses Option S, ADR-056 S1 to S10 replace section 1 below and the rest stands.

The ACP client starts the agent with `start_new_session=True` and ends it with `os.killpg(self.proc.pid, signal.SIGKILL)` in `_Run.shutdown` (and `os.killpg(os.getpgid(proc.pid), ...)` on a cancel during spawn). A `setsid` helper is not in that group and survives. Revision 2 added a gate process, two inherited descriptors, a `go` byte and path-based cgroup checks, and the second review found 17 problems in that protocol. Revision 3 removes it.

## Goals / Non-Goals

**Goals**

- After `run_turn` returns with `contained` true, the named scope's cgroup tree holds no process.
- The agent's first instruction runs inside the named scope, by construction, not by a check.
- When that cannot be done or proved, say so, fail closed with exactly one of three outcomes, and keep the checkout away from retry, salvage, removal and commit.
- One shutdown deadline, with no blocking call on the event loop.

**Non-Goals**

- Containing a hostile same-uid agent (ADR-056 C10, Q3).
- The default, Prime and verification-runner kill paths (ADR-056 Decision 5).
- Any change to `verdict/` outside the five files in the proposal.

## Decisions

### 1. The containment module: `verdict/orchestration/acp_containment.py`, stdlib only

- `build_argv(unit, agent_argv, run_for, stop_after, expand_ok) -> list[str]`: the `systemd-run` argv of ADR-056 C1. `build_argv` adds `--property=OOMPolicy=continue` when `systemctl --version` is 253 or newer and omits it on 249 (L6-3). `expand_ok` is `True` when `systemd-run --help` lists `--expand-environment=`, checked once per process under a short timeout. When it is false the option is simply left out (systemd 249, the operator's host, never lists it and does not expand `$` or `%` in `--scope` argv; the literal-argv test of task 2.1 shows it). The executor refuses the attempt as case B (`unavailable`, a `containment_unavailable:` terminal; nothing is spawned) only when the `--help` check fails or times out, or when `systemctl --version` is 254 or newer and the option is not listed.
- `new_unit_name() -> str`: `verdict-acp-<secrets.token_hex(16)>.scope`.
- `async preflight() -> bool`: the same argv with `/usr/bin/true` and a `verdict-acp-pre-<token>` unit. Exit 0 means a scope can start. It runs a bounded asyncio subprocess and stops a left-over preflight unit.
- `async cleanup(unit, proc, deadline) -> Containment`:
  - `systemctl --user kill --signal=SIGKILL` and `stop --no-block`, repeated about every 100 ms until the launcher is reaped (no signal to any process number, and no `Process.kill`);
  - a bounded poll of the launcher's `returncode`;
  - `show -p LoadState -p ActiveState -p Result -p ControlGroup -p InvocationID`, repeated, with `kill` and `stop` repeated on each pass while the unit is loaded and shows no failure evidence; the `InvocationID` is recorded at the first `show` after `initialize` has answered (the launcher is then known alive and the unit exists), and a read of another ID stops the kill and stop;
  - the verdict latches `unverified` on failure evidence only, a closed list: `ActiveState=failed`; a `Result` other than `success`; an `InvocationID` other than the recorded one; a `systemctl` error other than "not loaded", or a timeout (return code 124 or −9); or the deadline. `active`, `deactivating` and `loaded`/`inactive`/`success` are polled through, never latched (P5-1: a correct cleanup of a scope with a 200 MiB helper reads `loaded/inactive/success` first, 20 of 20 runs);
  - `reset-failed` only after the verdict, only for a `failed` unit with an empty `ControlGroup`.
  Verified only when the launcher is reaped and two reads at least 200 ms apart show `not-found` with no failure evidence before them; `inactive`/`success` is never evidence of absence, and a populated scope that `reset-failed` turned `inactive`/`success` never reaches `not-found`, so it ends unverified at the deadline.
- Every `systemctl` call is `timeout -k 2 <remaining> systemctl --user ...`, started with `asyncio.create_subprocess_exec` and waited for by a bounded poll of its `returncode`; a timeout ends the call by itself (return code 124, or −9 if `timeout` itself is killed). The client never signals or cancels it. The module opens no file under `/sys`, reads no cgroup file, uses neither `to_thread` nor the default executor, and signals no pid or group by number.

*Why no cgroup path or descriptor:* the manager holds the identity and the end state; going around it by path is what findings 3 and 5 attack, and held descriptors would only guard operations that this design does not perform (ADR-056, "Alternative inside C").

### 2. The client: `run_turn` and `_Run.shutdown`

- Before the spawn the executor creates the absolute setup deadline, chooses the unit name, writes the marker, runs the `--help` check and the preflight under that deadline, and fills the holder itself (`unavailable` on a refusal, `not_launched` once the marker is written), all before it calls `run_turn`; `run_turn` takes the deadline, only spawns and drives the turn, writes `unverified` into the holder immediately before it calls `create_subprocess_exec` for the launcher, and replaces it only with `verified` on proof (R6-1: `not_launched` is valid only before that instant). It starts the launcher as a tracked task `_Run.spawn_task`, with `stdin`, `stdout`, `stderr` pipes and no other descriptor, with a launcher environment equal to the agent's plus `XDG_RUNTIME_DIR` (and the bus address if set). It does not set `start_new_session`: no group is ever signalled, and the launcher is the agent's pid.
- `shutdown(deadline)` (R4-3: nothing in it signals a process number or cancels a subprocess-owning task; each `systemctl` is `timeout -k 2 <t> systemctl ...` polled by `returncode`): revoke authorization (a flag; no later step may start a turn or answer an agent request); run `cleanup` (which does not wait for the spawn); then await the spawn task, all within the one absolute deadline together with the polite-exit grace and the drain. When the spawn task finishes, the client owns its process, transport and pipes and closes the pipe ends one at a time; it keeps the `Process` referenced until its returncode is set and closes the subprocess transport only after that reap, and only when cleanup is verified (L6-2). When the spawn is not done at the deadline, the result is unverified and a done-callback on the task closes only the pipe ends of what the task later returns, keeps the `Process` referenced until its returncode is set (closing the transport only after the reap), and repeats `cleanup`, clearing the marker only on proof.
- The result carries `Containment(outcome: "verified" | "unverified" | "unavailable" | "not_launched", unit, reason)`, set on every path including `CancelledError` through a `ContainmentHolder` that the executor creates and passes to `run_turn`, and that the client fills (`unverified` immediately before it calls `create_subprocess_exec` for the launcher, `verified` only on proof) before it returns or re-raises (the executor's `except BaseException` and `finally` read the holder; an empty holder is `unverified`); `contained` is derived from it. The client keeps no pid, pgid or inode anywhere.
- A turn's own result (success, crash, timeout, protocol error, cancellation record) is kept in case A. Case B is returned before any spawn. Case C overrides a successful result.

### 3. The executor: `acp_executor.py`

- Before the preflight and any spawn, create `<worktree path>.containment` (write, `fsync` the file and its directory). A failed write refuses the attempt as case B (`unavailable`) and nothing starts.
- Case A, B (`unavailable`) or `not_launched` (valid only before the launch instant): delete the marker. Case C (including an empty holder), or the controller's death: leave it. A late clear by the client's done-callback deletes only the marker; the runtime has already kept the marked checkout and the receipt lists it once.
- Case B returns a not-ok terminal with `containment_unavailable: <reason>`. Case C returns a not-ok terminal with `containment_unverified: <reason>`, even when the turn itself ended well. `recovery.py`'s `FailureIntelligence.classify` maps the first to BLOCK with no route cooldown (as `harness_configuration:`) and the second to a retry on the node's budget with no cooldown.

### 4. The runtime: `runtime.py`, landing first and inert

- `Git._remove_worktree_unlocked` checks `<path>.containment` first, under the worktree lock, and does nothing to a marked worktree (no `git worktree remove --force`, no `shutil.rmtree`). `add_worktree` calls it directly, so the guard lives there; `add_worktree` also checks before `git worktree add -f -B` and raises `CheckoutQuarantined`. `remove_worktree` returns.
- `DagRuntime._attempt`, right after the executor returns and before the success checks and `commit_all`: a marker on disk turns the attempt into a `containment_unverified` failure, whatever the terminal says, with no commit and no integration; the `finally` keeps a marked worktree.
- `DagRuntime._fail` saves no salvage from a marked worktree.
- At most one `acp_worker_quarantined` event per `(node, attempt)`, from a set held in the run, never retried under cancellation. The marker is the authority.

## Test design

Each test names the mutation it must fail on.

- **Helpers are ended.** Helper kinds {same group, `setsid`, double-fork}, each with a readiness file asserted before shutdown; after `run_turn` no process of the attempt is alive (state other than `Z`, and the unit absent), the helpers' second file is never written, and the post-cleanup write check compares file size across a fixed window. Paths: normal end, deadline, repeated cancel, agent exited first. Fails if cleanup is skipped.
- **Verification.** A fake `systemctl` drives each branch of ADR-056 C5: reaped plus two absent reads is verified; `active`, `deactivating`, `failed`, `Result=timeout`, a timeout and an unreaped launcher are not; **a same-named replacement `active` unit is never evidence**. Fails if the check reads state without the reap, or reads the replacement.
- **Three cases.** Case B (non-Linux, no `systemd-run`, no `XDG_RUNTIME_DIR`, preflight exit 1, marker write failure): readiness file absent, no marker, BLOCKED, no cooldown. Case C (`show` always `active`; a `show` timeout; a scope ending `failed`, a populated scope that `reset-failed` has turned `inactive`/`success`): marker kept, not BLOCKED. Case A after a crash: the agent's failure kept, no marker. Fails if any failure after launch becomes BLOCK.
- **No signal by number.** `os.kill`, `os.killpg`, `signal.pidfd_send_signal` and `Process.kill` are counted as zero on every path; the only signals are the by-name `systemctl kill` calls.
- **Cancellation, split.** Before the spawn call: nothing starts. After it: by-name cleanup; case A or C. While the spawn is pending (a fake `systemd-run` that sleeps before the exec): cleanup by name runs without a handle, the task's process and pipes are closed by the client, and an unresolved spawn at the deadline is unverified and repeats the cleanup in the callback.
- **No blocking.** A fake `systemctl` that never answers with a heartbeat task on the loop; a saturated default executor; the call (wrapped in `timeout -k`) ending by itself at the deadline.
- **Transport.** A failure path closes no subprocess transport and signals nothing through it; pipes close one at a time. On Python 3.10 and 3.12.
- **Runtime marker.** Every guard of section 4, a plain OK terminal with a marker publishes nothing, and each caller of `add_worktree` and `remove_worktree` fails safe.
- **Controller death.** A client in a subprocess killed with `SIGKILL` after a helper reports readiness; the marker still exists; the unit is absent within `RuntimeMaxSec + TimeoutStopSec` plus the stated margin, or the test reports the elapsed time (host-dependent; the guarantee stays "marker retained").
- **CI, mandatory, unprivileged.** The production argv builder with a real `systemd-run --user --scope` on the CI runner: stdio round trip, launcher pid equals agent pid and its `/proc/self/cgroup` ends in the unit, `$X` and `%h` arguments literal, the cleanup of section 1. It fails, not skips, when a scope cannot start.
- **Live, post-merge.** One real ACP attempt on installed main with a `setsid` helper that outlives the agent.

## Risks / Trade-offs

- **Dependency on the user manager.** Hosts without one refuse ACP attempts (case B). The default executor is unaffected.
- **Sweep (R4-8).** A scheduled sweep acts only on units named in markers, and only when the marker's controller (pid, start ticks, boot id and pid-namespace inode) is provably gone (a marker from another pid namespace is never judged by the pid test, and falls back to the age bound) or the marker is older than `RuntimeMaxSec + TimeoutStopSec + MARGIN`; populated failed units are reported and never reset (ADR-056 Q2).
- **Controller death.** The scope runs until `RuntimeMaxSec`, observed to end a `SIGTERM`-ignoring tree in about 5.8 s on one host. A backstop, not a bound; the checkout stays quarantined (ADR-056 C8, Q2).
- **Deliberate escape.** A same-uid process can leave the scope by migration or by asking the manager for another unit. The guarantee names the scope's tree only (ADR-056 C10, Q3).
- **Version drift.** systemd 259 expands `$` in agent arguments unless `--expand-environment=no` is given; 249 rejects the option. The builder checks `--help`, and the CI test uses literal `$X` and `%h`.
- **Failed scopes stay loaded** without `--collect` until `reset-failed`; the client runs it after reading the state.
- **Cost per attempt.** One preflight (median 11 ms, max 29 ms here) and one `systemd-run`.
- **Quarantined worktrees stay on disk** until someone removes them. Each has a marker, and usually an event.

## Security / trust implications

The launcher environment holds `XDG_RUNTIME_DIR` and possibly the bus address; the `env -u` wrapper removes them and `INVOCATION_ID` before the agent starts. The agent's own environment is exactly what the executor passes today, and the client must not log it. The agent can still reach the user manager's default bus path as the same uid (ADR-056 C10). No privileges are needed. The marker sits outside the worktree, but it is not a security boundary: a surviving same-uid process could delete it. It exists for the runtime's correctness, not against a hostile agent.

## Routing / context / memory implications

None. No route, admission or memory change.

## Migration / rollback

ACP is opt-in and stays so. Rollback is reverting merge 2, then merge 1. Merge 1 alone changes nothing, because no marker is written.

## ADR impact

[ADR-056](../../../docs/adr/ADR-056-acp-worker-containment.md), Proposed, amends ADR-054 Decision 7. ADR-054 is not edited.

## Open questions

The operator's four decisions are in ADR-056 "Open questions" (Q1 mechanism: C; Q2 controller death: backstop plus marker plus a scheduled sweep that never runs `reset-failed` on a populated unit; Q3 guarantee scope: accept, with ACP staying off unattended runs and not the default; Q4 hosts without a user manager: refuse); each is a recommended default that this design uses and the operator confirms before approval. One matter is answered only by the live check: whether `verdict orchestrate` under the operator's installed services reaches the user manager (`XDG_RUNTIME_DIR`). If it does not, the attempt is refused, which is safe but makes ACP unusable there until the environment is fixed. This host's `verdict-serve.service` does have it (ADR-056 P3-15).
