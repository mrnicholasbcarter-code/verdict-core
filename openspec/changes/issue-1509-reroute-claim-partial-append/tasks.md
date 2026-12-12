# Tasks

**Goal:** an event append in flight never refuses an otherwise valid reroute reservation, and every state refused today stays refused.

**Architecture:** reuse `EventLog.read_complete()` (#1504) in `RerouteConfirmations._claim` and in the read-only `EventLog` constructor, with a re-read after the reservation event. See [design.md](design.md) D1 to D4 and the [spec delta](specs/route-selection/spec.md). Slow lane: the build starts after the operator approves this change.

## 1. Red tests

- [ ] 1.1 In `tests/test_orch_reroute_confirmations.py`, add tests with a controlled paused writer that holds the log's lock mid-line: reservation during an append (with and without earlier events), four concurrent reservations during an append (one winner, three `reservation_spent`, one reservation event), and a recorded reservation behind an append with the claim file lost (`reservation_spent`, no send). Add a read-only `EventLog` test: it opens beside an append, `read_complete()` returns the complete events, `read()` still raises `torn tail`, `emit` refuses and the file is unchanged. Run them on `main` and record that they fail with `reservation_unavailable` or `torn tail`.
- [ ] 1.2 Add guard tests that pass before and after: a corrupt complete event in the middle and as the last complete line, each with and without an unfinished tail (`reservation_unavailable`, claim released, file unchanged, no send), and a stale fragment that no writer finishes (`reservation_unavailable`, no send). Make the existing `events_read` failure-injection case patch both `read` and `read_complete` so it still injects the failure.

## 2. Build

- [ ] 2.1 Implement D1 to D4 in `verdict/orchestration/receipt.py` and `verdict/orchestration/reroute_confirmation.py`. Verify the new tests pass, the stale-fragment test fails when the re-read is removed, and `tests/test_progress_thread_safety.py`, `tests/test_runs_api.py`, the reroute, deliver and receipt tests pass unchanged.
- [ ] 2.2 Run ruff, ruff format, `mypy verdict --strict`, `scripts/check_lint_gates.py`, strict OpenSpec validation of this change, the full suite under the shared lock, the real vgate hook, and a cross-family `ocr` review of the exact build commit.

## 3. Verify installed main

- [ ] (post-merge) 3.1 With operator authorization and a probe budget (ADR-012), run an installed-main reroute that reaches the extra batch while other threads emit, and verify exactly one reservation event, no `reservation_unavailable` caused by an unfinished line, and a valid `verdict run-receipt`. A run that never reaches the extra batch is not evidence.
