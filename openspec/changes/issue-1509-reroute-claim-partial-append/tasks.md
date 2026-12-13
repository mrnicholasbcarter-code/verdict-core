# Tasks

**Goal:** an event append in flight never refuses an otherwise valid reroute reservation, and every state refused today stays refused.

**Architecture:** reuse `EventLog.read_complete()` (#1504) in `RerouteConfirmations._claim` and in the read-only `EventLog` constructor, with a re-read after the reservation event. See [design.md](design.md) D1 to D4 and the [spec delta](specs/route-selection/spec.md). Slow lane: the build starts after the operator approves this change.

## 1. Red tests

Construct one writable `EventLog` before starting any thread or seeding a fragment. Pass its emitter to every contender. Change `_batch()` so it never constructs a repair-enabled log when an emitter is supplied: doing so can truncate the test's in-flight line. Use barriers to pause the writer under its lock and to observe the reservation read before releasing the writer. Never use sleeps as ordering evidence.

- [ ] 1.1 In `tests/test_orch_reroute_confirmations.py`, add tests with a controlled paused writer that holds the log's lock mid-line: reservation during an append (with and without earlier events), four concurrent reservations during an append (one winner, three `reservation_spent`, one reservation event), and a recorded reservation behind an append with the claim file lost (`reservation_spent`, no send). Add a read-only `EventLog` test: it opens beside an append, `read_complete()` returns the complete events, `read()` still raises `torn tail`, `emit` refuses and the file is unchanged. Run them on `main` and record that they fail with `reservation_unavailable` or `torn tail`.
- [x] 1.2 Add guard tests that pass before and after: a corrupt complete event in the middle and as the last complete line, each with and without an unfinished tail (`reservation_unavailable`, claim released, file unchanged, no send), and a stale fragment that no writer finishes (`reservation_unavailable`, no send). Make the existing `events_read` failure-injection case patch both `read` and `read_complete` so it still injects the failure.

- [ ] 1.3 Exercise a successful non-writing sink with both a clean log and a stale fragment. Inject a different node, wrong state, changed counts or limits, duplicate reservations and a failed post-append read. Assert `reservation_unavailable`, release of only the owned claim and zero sends. With a durable matching reservation, allow an unrelated complete or in-flight append after it. Show the clean non-writing case fails on main and the stale-fragment case fails with a parse-only re-read.

- [x] 1.4 Leave an unterminated whitespace fragment and, separately, a partial JSON object before a real reservation append. Assert refusal, claim cleanup, zero sends and a byte-for-byte unchanged log. Also check a successful append followed by a failed re-read: retry without the claim must see the recorded batch and refuse a second one.

- [x] 1.5 Inject `FileExistsError` first from the audit sink and separately from the post-append read. Both must give `reservation_unavailable`, release only the owned claim and send nothing. Keep the existing `reservation_spent` expectations for exclusive-create contention and a recorded batch.

- [ ] 1.6 With barriers, put a normal `emit` between `_claim`'s first read of an abandoned whitespace fragment and the reservation append. Both writes must refuse, preserving the bytes and counter, releasing the claim and sending nothing. Prove that restricting the boundary check to `RESERVED` breaks this case. Cover first append to an absent or empty log and unchanged startup repair separately.

- [x] 1.7 Resume with the claim left by a crashed claimant and no reservation event. Even after log repair, assert `reservation_spent`, no claim replacement and no send. Exercise the production event wrapper with a shared writer and show a failed append cannot report a successful reservation.

- [x] 1.8 Inject a corrupt complete line after a successful audit and before verification. Assert `reservation_unavailable`, no send, owned-claim cleanup and no repair of the log. Keep the assertion that corruption already present at the first read prevents any append.

- [x] 1.9 Fail the log's fsync after flushing a complete reservation line, not the claim or directory fsync. Assert `reservation_unavailable`, owned-claim cleanup, zero sends, and that another ordinary append is refused without changing the bytes. Retire the writer, reopen normally, verify the next event has the next sequence and the retained reservation still prevents another batch. Repeat with a partial write and check startup repair removes only its torn tail.

## 2. Build

- [ ] 2.1 Implement D1 to D4 in `verdict/orchestration/receipt.py` and `verdict/orchestration/reroute_confirmation.py`. Use the run's shared durable writer in successful reservation tests, wrapping it for observation where needed. Preserve all budget, fencing and no-send assertions. Verify that removing the locked boundary check breaks the unchanged-log test for an abandoned whitespace fragment, removing the re-read breaks the non-writing sink test, and a parse-only re-read fails the mismatched evidence test. Run `tests/test_progress_thread_safety.py`, `tests/test_runs_api.py`, the reroute, deliver and receipt tests.
- [ ] 2.2 Run ruff, ruff format, `mypy verdict --strict`, `scripts/check_lint_gates.py`, strict OpenSpec validation of this change, the full suite under the shared lock, the real vgate hook, and a cross-family `ocr` review of the exact build commit.

## 3. Verify installed main

- [ ] (post-merge) 3.1 With operator authorization and a probe budget (ADR-012), run an installed-main reroute that reaches the extra batch while other threads emit, and verify exactly one reservation event, no `reservation_unavailable` caused by an unfinished line, and a valid `verdict run-receipt`. A run that never reaches the extra batch is not evidence.
