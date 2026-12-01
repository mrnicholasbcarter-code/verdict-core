# Tasks: containing an ACP worker's processes

Build only after the operator approves ADR-055 and this change. Slices follow the research findings on #1452: A, then B (built as B1 and B2 to keep each pull request to about five files), then C. A and B1 land together through one `integration/1452-acp-containment` branch, because the supervisor has no production caller until the client starts it (`design.md`, Risks).

## 1. Slice A: the supervisor module and its tests

Files: `verdict/orchestration/acp_reaper.py` (new), `tests/test_acp_reaper.py` (new).

- [ ] 1.1 Write the unit tests first and show each failing: the sweep kills only pids from the injected child listing; the supervisor exits 0 only after `waitpid(-1)` reports ECHILD and 71 when a child survives the 3 s sweep; the forced `prctl` failure (environment switch read only by the supervisor) exits 70 before the agent starts; control-pipe "kill" and end of file both start the sweep.
- [ ] 1.2 Real-subprocess tests (Linux only): a `setsid` orphan and a double-forked orphan are adopted, killed and reaped, and ECHILD is reached.
- [ ] 1.3 Write `acp_reaper.py`: stdlib only, `ctypes` `prctl(PR_SET_CHILD_SUBREAPER, 1)`, `/proc` parent-pid scan (not `/proc/<pid>/children`), status pipe separate from the agent's stdio, no logging of the environment.
- [ ] 1.4 Run the tests on Python 3.10 and, locally, 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_reaper.py`); put both outputs in the pull request.

## 2. Slice B1: the client starts the supervisor and sends no group signal

Files: `verdict/orchestration/acp_client.py`, `tests/test_acp_client_containment.py` (new), `tests/test_acp_client.py` (only where an existing test pins the group kill), `openspec/changes/acp-client/specs/orchestration-acp-client/spec.md`, `openspec/changes/acp-client/design.md`.

- [ ] 2.1 Write the end-to-end tests first and show each failing on main: helper kinds {same group, `setsid`, double-fork} gone after `run_turn` returns and their file never written, on the normal, deadline and cancel-during-spawn paths; zero `os.killpg` calls in the client on every path (normal end, deadline, repeated cancel, leader already reaped, cancel during spawn); `os.kill` and `pidfd_send_signal` targets none or only the supervisor; a bystander in its own session survives.
- [ ] 2.2 Bounded-shutdown tests: shutdown returns within the stated bound with the default executor saturated; a fake supervisor that never exits ends in `contained=False` within the client's bound; the client's read ends are closed after the bounded drain while a helper still holds the pipes.
- [ ] 2.3 Refusal tests: not Linux, and the forced `prctl` failure, both return `containment_unavailable`, and the agent never started.
- [ ] 2.4 Change `run_turn` and `_Run.shutdown`: start the supervisor with the control and status pipes and a pidfd checked right after spawn; remove both `os.killpg` calls; add `contained` to the turn result; no `to_thread` or default-executor use on the shutdown path.
- [ ] 2.5 Correct the `acp-client` spec requirement "A turn is bounded and leaves no process behind" and design decision 7 so they promise only this, and state the total shutdown bound for the default graces.
- [ ] 2.6 Run the containment tests on Python 3.10 and, locally, 3.12 (`uv run --python 3.12 python -m pytest tests/test_acp_client_containment.py`); put both outputs in the pull request.

## 3. Slice B2: the executor fails unverified cleanup and the runtime quarantines the checkout

Files: `verdict/orchestration/acp_executor.py`, `verdict/orchestration/contracts.py` (`WorkerTerminal.quarantine_checkout`), `verdict/orchestration/runtime.py` (`_fail`), `tests/test_acp_executor.py`, `tests/test_orch_runtime.py`, `openspec/changes/acp-executor/specs/orchestration-acp-executor/spec.md`.

- [ ] 3.1 Tests first, shown failing: a turn that succeeded with `contained=False` gives a not-ok terminal starting `containment_unverified:` with `quarantine_checkout` set; `containment_unavailable` gives a not-ok terminal starting `containment_unavailable:`; a quarantined attempt's owned files never reach the salvage directory or the next attempt's worktree, its worktree is left in place, and a `checkout_quarantined` event names it.
- [ ] 3.2 Map `contained=False` and `containment_unavailable` in `acp_executor.py`; add the defaulted `quarantine_checkout` field; skip salvage save and worktree removal for it in `_fail` and emit the event.
- [ ] 3.3 Settle the open question in `design.md`: check how `recovery.py` classifies `containment_unavailable:` and record the class in the `acp-executor` spec.
- [ ] 3.4 Correct the `acp-executor` spec's "reap the whole process group on every path" to the contained-or-failed promise.
- [ ] 3.5 Check that the default executor is still OpenCode and ACP is still opt-in (`tests/test_acp_executor.py` or the registry test that pins the default).

## 4. Slice C: live check on merged main

Verification: the live run's recorded output is the proof; fixture tests do not count for this group.

- [ ] (post-merge) 4.1 On installed main, run one opt-in ACP attempt whose agent starts a `setsid` helper that outlives it; record the command, the head SHA, the turn's `contained=true`, and a process listing taken after the attempt that shows no descendant left.
- [ ] (post-merge) 4.2 Write the DoD evidence file for #1452 and run `scripts/check_dod.py` on it before archiving this change.

## 5. Follow-up, not in this change

The default OpenCode executor (`executor_opencode.py` `_kill_process_group`, `_reap_attempt`) and `executors.py` (`PrimeHeadlessExecutor._kill_group`, `_signal_group`) move onto the supervisor in their own story, with its own issue (ADR-055 Decision 5).

Verification: none in this change; that story carries its own tests and proof.
