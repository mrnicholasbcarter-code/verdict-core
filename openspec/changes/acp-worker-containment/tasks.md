# Tasks: containing an ACP worker's processes

Build only after the operator approves ADR-055 (and chooses Option C or S) and this change. The tasks below are for Option C, the recommendation. If the operator chooses S, slice 2 is rewritten against ADR-055 S1 to S10, and the rest stands.

Landing (ADR-055 Decision 6):

- **Merge 1 (slice 1) goes straight to main and is inert.** Nothing in production writes a marker yet, so main behaves exactly as before.
- **Merge 2 (slices 2 and 3) comes after merge 1, through one `integration/1452-acp-containment` branch, as one pull request to main.** The code that can produce `contained=False` and `containment_unavailable` lands together with the code that acts on them. After merge 2, ACP attempts are contained, and ACP is still opt-in.
- **The live check (group 4) runs on merged main after merge 2.**

## 1. Slice 1 (merge 1): the runtime honours a quarantine marker

Files: `verdict/orchestration/runtime.py`, `tests/test_orch_runtime_quarantine.py` (new). Verification: the tests below, each shown failing before the change.

- [ ] 1.1 Tests first, shown failing, all with a hand-made `<worktree>.containment` marker:
  - `Git.remove_worktree` leaves the worktree;
  - `DagRuntime._fail` saves no salvage from it, and salvage from an earlier attempt stays;
  - `Git.add_worktree` refuses the path, and the node goes on with the next attempt number;
  - a retry's worktree does not contain the quarantined attempt's changed file;
  - one `checkout_quarantined` event names node, attempt and path;
  - an ok terminal rebuilt into `worker_blocked:` with a marker present still quarantines;
  - a fake executor's cancelled task leaves the marker-bearing worktree in place, and it is never reused.
- [ ] 1.2 Implement the marker checks in `Git.remove_worktree`, `Git.add_worktree`, `DagRuntime._fail` and `DagRuntime._attempt`, plus the event.
- [ ] 1.3 Test that without a marker, the existing runtime tests pass unchanged (`tests/test_orch_runtime.py`).

## 2. Slice 2 (merge 2, part 1): the containment module

Files: `verdict/orchestration/acp_containment.py` (new), `tests/test_acp_containment.py` (new), and `verdict/orchestration/controller_operations.py` only if its absence check moves into the shared function. Verification: the tests below, each shown failing, on Python 3.10 and locally on 3.12.

- [ ] 2.1 Tests first, shown failing:
  - `scope_argv` builds the unit name, `--collect`, `RuntimeMaxSec` and the gate argv;
  - `check_scope` refuses a path whose last component is not the unit, the client's own cgroup, a missing or unwritable `cgroup.kill`, and a missing `cgroup.events`;
  - `kill_and_wait` returns true for `populated 0` and for a removed directory, and false for a directory stuck at `populated 1`, an unwritable `cgroup.kill`, and a directory replaced by another `(st_dev, st_ino)` that is still populated;
  - the gate execs only on `go\n` and exits 70 on end of file or other input;
  - the module calls no process signal.
- [ ] 2.2 Real-scope test, Linux with `systemd-run --user`, required on GitHub Actions and skipped elsewhere with its reason: a gate that receives `go` starts an agent whose `setsid` and double-forked helpers, each with a readiness file, are all gone after `kill_and_wait`.
- [ ] 2.3 Implement `acp_containment.py`: stdlib only, no environment logging, no process signal.
- [ ] 2.4 Run the tests on Python 3.10 and locally on 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_containment.py`). Put both outputs in the slice's pull request.

## 3. Slice 3 (merge 2, part 2): client and executor wiring

Files: `verdict/orchestration/acp_client.py`, `verdict/orchestration/acp_executor.py`, `verdict/orchestration/recovery.py`, `tests/test_acp_client_containment.py` (new), `openspec/changes/acp-client/specs/orchestration-acp-client/spec.md` with `openspec/changes/acp-client/design.md` and `openspec/changes/acp-executor/specs/orchestration-acp-executor/spec.md` (text). Existing tests in `tests/test_acp_client.py` and `tests/test_acp_executor.py` change only where they pin the group kill. Verification: the tests below, each shown failing on main, on Python 3.10 and locally on 3.12.

- [ ] 3.1 Expected-success tests, shown failing on main. Helper kinds {same group, `setsid`, double-fork}, each with a readiness file asserted before shutdown starts. All gone after `run_turn` returns, their second file never written, `containment` `verified`. Paths: normal end, deadline, repeated cancel, agent exited first, cancel during spawn. Cancellation's cleanup outcome is asserted separately from the propagated `CancelledError`.
- [ ] 3.2 Forced-failure tests, in their own class:
  - **Refusal** (platform, `systemd-run` missing, a fake `systemd-run` that fails, a fake that runs the gate outside a scope): `containment_unavailable`, no agent readiness file, no marker left, node BLOCKED with no route cooldown and no quarantine.
  - **Unverified** (a fake cgroup stuck at `populated 1`): `containment_unverified:`, the marker kept as `unverified`.
  - **No signal by number:** `os.kill`, `os.killpg`, `signal.pidfd_send_signal`, `Process.kill` and `Process.terminate` called zero times on every path.
  - **Bounded:** shutdown within the stated bound with a saturated default executor.
- [ ] 3.3 Change `run_turn` and `_Run.shutdown` as in `design.md` section 2. Remove both `os.killpg` calls.
- [ ] 3.4 Change `acp_executor.py` as in `design.md` section 3: marker before launch, deleted only on `verified` or `unavailable`, and the same rule on `CancelledError`. Add the two classifier entries in `recovery.py`.
- [ ] 3.5 Correct the `acp-client` requirement "A turn is bounded and leaves no process behind", its design decision 7, and the `acp-executor` text "reap the whole process group on every path", so they promise only this. State the total shutdown bound for the default graces as a number.
- [ ] 3.6 Test that the default executor is still OpenCode and that ACP is still opt-in.
- [ ] 3.7 Run the tests on Python 3.10 and locally on 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_client_containment.py`). Put both outputs in the slice's pull request.

## 4. Live check on merged main

Verification: the live run's recorded output is the proof; fixture tests do not count for this group.

- [ ] (post-merge) 4.1 On installed main, run one opt-in ACP attempt whose agent starts a `setsid` helper that outlives it. Record the command, the head SHA, `containment` `verified` in the turn result, and a process listing taken after the attempt that shows no helper left. Record also whether `verdict orchestrate` reached the user manager under the installed services.
- [ ] (post-merge) 4.2 Write the DoD evidence file for #1452 and run `scripts/check_dod.py` on it before archiving this change.

## 5. Follow-up, not in this change

The default OpenCode executor (`executor_opencode.py` `_kill_process_group`, `_reap_attempt`), `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`) and `runtime.py` `subprocess_runner` move onto the same containment in their own story, with its own issue (ADR-055 Decision 5).

Verification: none in this change; that story carries its own tests and proof.
