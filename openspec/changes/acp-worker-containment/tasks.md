# Tasks: containing an ACP worker's processes

Build only after the operator approves ADR-056 (and chooses Option C or S) and this change. The tasks below are for Option C, the recommendation, as revised in revision 3 (a direct `systemd-run --scope` launch, cleanup by unit name; no gate, no inherited descriptor, no cgroup path). If the operator chooses S, slice 2 is rewritten against ADR-056 S1 to S10, and the rest stands.

Landing (ADR-056 Decision 6):

- **Merge 1 (slice 1) goes straight to main and is inert.** Nothing in production writes a marker yet, so main behaves exactly as before.
- **Merge 2 (slices 2 and 3) comes after merge 1, through one `integration/1452-acp-containment` branch, as one pull request to main.** The code that can produce `contained=False` and `containment_unavailable` lands together with the code that acts on them. After merge 2, ACP attempts are contained, and ACP is still opt-in.
- **The live check (group 4) runs on merged main after merge 2.**

## 1. Slice 1 (merge 1): the runtime honours a quarantine marker

Files: `verdict/orchestration/runtime.py`, `verdict/orchestration/contracts.py` (the `acp_worker_quarantined` event type), `tests/test_orch_runtime_quarantine.py` (new). Verification: the tests below, each shown failing before the change.

- [ ] 1.1 Tests first, shown failing on main, all with a hand-made `<worktree>.containment` marker:
  - `Git.remove_worktree` leaves the worktree;
  - `Git._remove_worktree_unlocked` does not run `git worktree remove --force` or `shutil.rmtree` on it, called directly and through `add_worktree`;
  - `Git.add_worktree` raises `CheckoutQuarantined` before `git worktree add -f -B` runs, and the marked directory is untouched;
  - `DagRuntime._fail` saves no salvage from it, and salvage from an earlier attempt stays;
  - **a plain OK terminal with output and no blocked report, with the marker present, publishes nothing:** `commit_all` is never called, nothing is integrated, the attempt is charged as `containment_unverified`, and the worktree stays;
  - a terminal rebuilt by the `worker_blocked` path gives the same result, because the decision is on disk;
  - the cancellation path (`finally`) keeps the worktree. The cancel is injected by cancelling the task that runs `_attempt` while it awaits the executor (a fake executor that blocks on an event), once with the marker present and once without.
- [ ] 1.2 In `Git._remove_worktree_unlocked`, under the worktree lock, check the marker first and do nothing to a marked worktree. In `Git.add_worktree` check before `git worktree add -f -B` and raise `CheckoutQuarantined`. `Git.remove_worktree` returns without removing.
- [ ] 1.3 In `DagRuntime._attempt`, right after the executor returns and before `if not terminal.ok or not output.strip()` and before `commit_all`, check the marker and turn the attempt into a `containment_unverified` failure whatever the terminal says. `DagRuntime._fail` takes no salvage from a marked worktree. Emit at most one `acp_worker_quarantined` event per `(node, attempt)` from a set held in the run, never retried under cancellation.
- [ ] 1.4 Caller coverage: a test per caller that reaches a removal or an add (`_attempt`'s outer `finally`, its post-commit removal, `_fail`, `_integrate_node`, the scratch and gate-base worktrees) shows a marked path survives and the caller fails the attempt or node instead of continuing.
- [ ] 1.5 Run `uv run python scripts/check_lint_gates.py --wip` and the slice's tests on Python 3.10 and 3.12. Put both outputs in the slice's pull request.

## 2. Slice 2 (merge 2, part 1): the containment mechanism

Files: `verdict/orchestration/acp_containment.py` (new), `tests/test_acp_containment.py` (new), `tests/test_acp_containment_ci.py` (new, the mandatory CI test). Verification: the tests below.

- [ ] 2.1 Tests first for the argv builder: unit name `verdict-acp-<32 hex>.scope`, `--user --scope --quiet`, no `--collect`, the `env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS -u INVOCATION_ID --` wrapper, `--expand-environment=no` only when the `--help` text lists it, `RuntimeMaxSec`, `TimeoutStopSec` and `KillSignal=SIGKILL` present, and no inherited descriptor other than stdin, stdout and stderr.
- [ ] 2.2 Tests first for verification with a fake `systemctl`: verified only when the launcher is reaped and two reads at least 200 ms apart show `not-found`, or `inactive` with `Result=success`; `active`, `deactivating`, `failed`, `Result=timeout`, a failed or timed-out `systemctl`, and an unreaped launcher are each unverified; **a same-named replacement unit that is `active` is never evidence** (the answer is taken from the client's own unit's reads); `inactive`/`success` while the unit is still loaded is unverified (a populated failed scope after `reset-failed`); the verdict latches, so a later `not-found` does not upgrade it; `reset-failed` is never run on a unit whose `ControlGroup` is non-empty; a unit with another `InvocationID` is never signalled.
- [ ] 2.3 Implement `acp_containment.py`: argv builder, `preflight`, `cleanup` (by-name `kill` and `stop --no-block` repeated about every 100 ms until the launcher is reaped, then `show -p LoadState -p ActiveState -p Result -p ControlGroup -p InvocationID` twice 200 ms apart; no signal to any process number; the verdict latched; `reset-failed` only after the verdict and only on a `failed` unit with an empty `ControlGroup`), `verify`, all as asyncio subprocess calls under `asyncio.wait_for`, each killed and reaped on timeout, with no file I/O under `/sys` and no `to_thread`.
- [ ] 2.4 **Unprivileged CI test, mandatory in CI** (`VERDICT_REQUIRE_SYSTEMD_SCOPE=1` is set in the CI workflow; without it the test skips with a reason, with it the test fails when a scope cannot start) on the CI runner's systemd (259 at the time of writing): production argv builder, a real `systemd-run --user --scope`; it fails, not skips, when a scope cannot start. It checks the stdio round trip, that the launcher pid is the agent pid and `/proc/self/cgroup` ends in the unit name, that `$X` and `%h` arguments arrive literally, and the cleanup of 2.3 with a `setsid` helper and a double-forked helper.
- [ ] 2.5 Preflight tests: exit 0 means a scope can start; any non-zero exit or a timeout is case B, including a missing bus (no `XDG_RUNTIME_DIR`, `XDG_RUNTIME_DIR` with no socket); a preflight unit left behind is stopped.
- [ ] 2.6 Run `uv run python scripts/check_lint_gates.py --wip` and the tests on Python 3.10 and 3.12.

## 3. Slice 3 (merge 2, part 2): client and executor wiring

Files: `verdict/orchestration/acp_client.py`, `verdict/orchestration/acp_executor.py`, `verdict/orchestration/recovery.py`, `tests/test_acp_client_containment.py` (new), `openspec/changes/acp-client/specs/orchestration-acp-client/spec.md` with `openspec/changes/acp-client/design.md` and `openspec/changes/acp-executor/specs/orchestration-acp-executor/spec.md` (text). Existing tests in `tests/test_acp_client.py` and `tests/test_acp_executor.py` that assume a process-group kill are rewritten, not deleted. Verification: the tests below, shown failing on main.

- [ ] 3.1 Expected-success tests, shown failing on main. Helper kinds {same group, `setsid`, double-fork}, each with a readiness file asserted before shutdown starts. After `run_turn` returns, no process of the attempt is alive (counted by `/proc/<pid>/stat` state other than `Z`, not by the disappearance of `/proc/<pid>`, and by the unit's absence), their second file is never written, and the result says contained. Paths: normal end, deadline, repeated cancel, agent exited first. The post-cleanup write check lets a helper append to a file at a fixed interval, then compares the file's size across a fixed window after cleanup; it does not rely on "starts within a second".
- [ ] 3.2 Forced-failure tests, in their own class:
  - **Case B** (non-Linux, `systemd-run` missing, `XDG_RUNTIME_DIR` unset, a fake `systemd-run` whose preflight exits non-zero): `containment_unavailable`, the agent's readiness file absent, no marker left, node BLOCKED with no route cooldown and no quarantine.
  - **Case C** (a fake `systemctl` whose `show` always says `active`; a `show` that times out; a scope that ends `failed`): `containment_unverified:`, the marker kept.
  - **Case A after a failing turn:** the agent crashes, cleanup is verified, the result is the agent's failure, `contained` is true, no marker, node not blocked.
  - **No signal to a process number:** `os.kill`, `os.killpg`, `signal.pidfd_send_signal` and `Process.kill`/`send_signal`/`terminate` are called zero times on every path; the only signals are the by-name `systemctl kill` calls.
- [ ] 3.3 Cancellation tests, split in two: **before the spawn call** (nothing starts, no unit exists) and **after it** (cleanup by name, case A or C). Both with the cancellation record asserted by the three cases.
- [ ] 3.4 A fake `systemctl` that never answers: a heartbeat task on the loop keeps ticking, the call is killed at the one deadline, the result is unverified. A saturated default executor does not change the outcome.
- [ ] 3.5 A failure path (cleanup unverified) does not close the subprocess transport and sends no signal through it; the agent's pipes are closed one at a time. Repeat on Python 3.10 and 3.12.
- [ ] 3.6 **Cancel while the spawn is pending:** a fake `systemd-run` that sleeps before the exec. Cleanup by name runs without a `Process`; the task's process, transport and pipes are closed by the client; the cleanup ends within the deadline as verified or unverified; an unresolved spawn at the deadline is unverified with the marker kept and the done-callback repeats the cleanup.
- [ ] 3.7 Controller-death test: the client runs in a subprocess; after a helper reports readiness the client is killed with `SIGKILL`; assert the marker still exists; then observe the unit's absence within `RuntimeMaxSec + TimeoutStopSec` plus a stated margin. The test is host-dependent: on a miss it reports the elapsed time, and the guarantee stays "marker retained".
- [ ] 3.8 The marker is a hard prerequisite: a failed marker write refuses the attempt as case B before the preflight and before any spawn. The executor deletes the marker only in case A or case B, and a cancellation, an exception or a killed controller leaves it.
- [ ] 3.9 Classifier: `containment_unavailable:` maps to category `containment_unavailable`, action `BLOCK`, no route cooldown; `containment_unverified:` to category `containment_unverified`, action `RETRY_INFRA`, no cooldown, charged to the node's attempt budget in a new worktree. Both categories are added to the session ledger exclusion, with a test that `record_session_outcome` is not called for either. Update `recovery.py` and `session_feedback.py` and the acp-client and acp-executor spec text (the process-group promise replaced).
- [ ] 3.10 Test that the default executor is still OpenCode and that ACP is still opt-in.
- [ ] 3.11 Run the tests on Python 3.10 and locally on 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_client_containment.py`). Put both outputs in the slice's pull request.

- [ ] 3.15 The `Containment(outcome, unit, reason)` value is returned on every path, including `CancelledError`, through the turn result or `_Run.containment`; tests: normal end, deadline, repeated cancel, cancel before the spawn call (`not_launched`, marker deleted), cancel during the preflight (`not_launched`), a result with no `Containment` treated as `unverified`.
- [ ] 3.12 `verdict doctor` reports every remaining `*.containment` marker (unit, phase, age) as a warning; test with a hand-made marker.
- [ ] 3.13 Scheduled sweep (a `verdict` user timer, installed by `verdict setup`, checked by `verdict doctor`): stops `verdict-acp-*` units whose scope is `failed` with an empty `ControlGroup`, or older than `RuntimeMaxSec + TimeoutStopSec + MARGIN` with no live controller; reports the rest; never runs `reset-failed` on a unit with a non-empty `ControlGroup` or on a unit not `failed`; never deletes a marker. Tests with a fake `systemctl`.
- [ ] 3.14 The bound constants (`SETUP_BOUND` 30 s, `SHUTDOWN_BOUND` 20 s, `MARGIN` 30 s, `TimeoutStopSec` 10 s) are module constants and `RuntimeMaxSec` is their sum with the turn timeout; a test asserts the formula.

## 4. Live check on merged main

Verification: the live run's recorded output is the proof; fixture tests do not count for this group.

- [ ] (post-merge) 4.1 On installed main, run one opt-in ACP attempt whose agent starts a `setsid` helper that outlives it. Record the command, the head SHA, `contained` true in the turn result, the unit read absent by `systemctl --user show`, and a process listing taken after the attempt that shows no helper left. Record also whether `verdict orchestrate` reached the user manager under the installed services.
- [ ] (post-merge) 4.2 Write the DoD evidence file for #1452 and run `scripts/check_dod.py` on it before archiving this change.

## 5. Follow-up, not in this change

The default OpenCode executor (`executor_opencode.py` `_kill_process_group`, `_reap_attempt`), `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`) and `runtime.py` `subprocess_runner` move onto the same containment in their own story, with its own issue (ADR-056 Decision 5).

Verification: none in this change; that story carries its own tests and proof.
