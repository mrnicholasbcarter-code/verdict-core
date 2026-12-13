# Reroute reservation during an event append: design (#1509)

## Context

`RerouteConfirmations.reserve()` takes an O_EXCL claim file in the run directory, fsyncs it and the directory, checks `events.jsonl` for an earlier `reroute_confirmations` controller event, and then appends the `RESERVED` audit event through the run's event sink. Any `OSError`, `OrchestrationError` or `ValueError` ends the batch with `reservation_unavailable` and releases the claim file. `FileExistsError` (claim taken, or an earlier batch recorded) ends it with `reservation_spent`.

`EventLog.emit` writes one whole line, under the log's lock, with a flush and fsync. The read-only check takes no lock. A reader can therefore see a last line without its newline while another thread is between the start and the end of that write.

## Goals / Non-Goals

- **Goal:** an append in flight never refuses an otherwise valid reservation.
- **Goal:** every state that is refused today stays refused: a corrupt complete event, an earlier recorded batch, a taken claim, a failed durable write.
- **Goal:** reuse `EventLog.read_complete()` (#1504); no second parser.
- **Non-goal:** repairing a damaged log, changing budgets, or changing which nodes may reserve.

## Decisions

- **D1. Validate complete events only.** `_claim` reads prior state with `read_complete()`. A corrupt line before the last newline still raises `corrupt event`, so the reservation is unavailable.
- **D2. Read-only logs open on complete lines.** `EventLog(repair=False)` currently fails in its constructor, before any method runs, because the constructor calls the strict `read()` to set its sequence counter. It sets that counter from `read_complete()` instead. `read()` is unchanged and still raises `torn tail`, so `verdict deliver` and `verify_run_receipt`, which call `read()` right after opening, behave as before.
- **D3. A read-only log refuses `emit`.** If `repair=False`, `emit()` raises `OrchestrationError` before opening the file for append or changing the sequence counter. A read-only instance cannot serialize with the writer or safely continue its counter.
- **D4. Require the reservation itself in the durable log.** All appenders in a run, including every contender's audit sink, use the same writable `EventLog` instance, not just the same path. Its lock and sequence counter are per instance. A wrapper must delegate synchronously to that writer and propagate errors. The shared writer serializes the audit with other writes and flushes and fsyncs before returning. A genuine in-flight line finishes before the audit. A non-writing sink can return success without changing this log at all. Parsing the same prefix twice cannot prove a reservation.

  Keep the existing injection point: `_new_reroute_batch` passes `self.events.emit` through `new_reroute_confirmation` to each `RerouteConfirmations` instance. `_Progress.emit` calls its run's `self.log.emit` before publishing progress. In tests create the writable log once per run and pass `emit=log.emit` into every `_batch`; an observer calls that bound method before returning the event and never swallows a write failure. Construct a default log in `_batch` only if `emit` is absent. Do not replace the writer when resuming a live append.

  Every `EventLog.emit`, including an unrelated ordinary event, checks the line boundary under the shared writer lock before writing. Keep the lock through append, flush and fsync. An empty or not-yet-created log is valid. A nonempty log must end in a newline: even whitespace left by a failed writer could otherwise become a parseable prefix on the next ordinary append. Check only the last byte; on a failed check or read refuse the append without changing the file or counter. Do not repair a live log. Only the existing startup repair policy can remove a crash-torn tail. Neither complete-event read holds the writer lock.

  While still holding the exclusive claim, re-read the run's `events.jsonl` with `read_complete()` after the audit returns. Require the only `reroute_confirmations` controller event to be a newly appended `RESERVED` for this node and batch, after the last complete sequence observed before emission, with the requested counts and limits. Match the recorded event against the audit fields supplied to the shared writer, not merely its position or the sink's return value. Other nodes can append unrelated complete events or start a new line after the reservation. Do not require `RESERVED` to be the last line.

  Separate readers from the writer. `_claim` opens one independent `EventLog(run_dir / "events.jsonl", repair=False)` for both `read_complete()` calls. The reader needs the path, not a reference to the emitter or its lock. Only appends use the shared writable instance. The claim spans both reads and the synchronous audit between them.

  In `reserve`, construct the expected audit fields once, including the duration limit. Pass this snapshot and node ID into `_claim` and use the same values for the audit. After `yield`, inside `_claim`'s protected region, validate the second read against that snapshot. A mismatch raises `OrchestrationError`. Cleanup unlinks only the owned inode on failure and re-raises; it never decides an outcome. Convert `FileExistsError` only at the exclusive create into a private `ReservationSpent` exception; raise that same exception for a previously recorded batch. In `reserve`, catch `ReservationSpent` separately from `OSError` and validation errors. Only the former means `reservation_spent`. Audit or verification failures, including `FileExistsError`, mean `reservation_unavailable`. Set the reserved flag only after the context exits successfully.

  **Uncertain persistence fences the writer.** Under the shared lock, mark an append in doubt before writing. Clear that state only after write, flush, fsync, close and sequence publication all succeed. Propagate failures. While in doubt reject every subsequent live append before touching the file, including on a newline boundary: an fsync failure can leave a complete line with a stale in-memory sequence. Do not instantiate another live writer to clear the fence. Only normal recovery after the failed writer is retired may reopen the log, repair a torn tail and rebuild the sequence from all valid complete records. A complete reservation found then still prevents a second batch.

## Why the one-reservation guarantee holds

The O_EXCL claim file stays the single-winner guard. A crash leaves it in place, and resume opens the log with repair, which drops a crash-torn last line. The log check is the second guard, for a run whose claim file was lost. Under D1 it still sees every complete reservation event; only a line still being written is skipped, and that line cannot be a competing reservation, because a competitor would have lost on the claim file first.

## Risks / Trade-offs

- A claim is non-renewable for the entire run, including after a crash and resume. An existing file means `reservation_spent` even if the process died before recording the audit. Do not expire or reap it based on time or PID. Losing the optional batch is safer than authorizing it twice.
- A torn boundary blocks **all** further live appends, including progress and terminal events. Surface the write error; the run cannot claim a successful receipt. Accept that loss of liveness until startup repair rather than silently consuming a damaged record.

- A non-writing sink leaves a fragment untouched but fails the positive reservation check. If the write succeeded and the re-read failed, the complete event still fences a later attempt even after claim cleanup.
- Only an unterminated last line is tolerated. Any other damage remains a hard error.

## Security / trust implications

The reservation authorizes up to eight extra live confirmation sends. Only a transient in-flight append stops being a reason to refuse. A taken claim or a recorded batch still prevents a second reservation. A corrupt complete event, failed durable write, abandoned fragment or missing reservation evidence cannot authorize a send (D1, D4). The log stays digest-bound and read-only logs cannot append (D3).

## Routing / context / memory implications

None. Admission, eligibility, ranking, cost classes, budgets and which nodes may reserve are unchanged. Context packs and memory are not involved.

## Migration / rollback

No data or schema migration; existing run logs are read the same way, apart from tolerating an unfinished last line during the reservation check. A revert of the build commit restores the current behaviour exactly.

## ADR impact

No new ADR. It applies ADR-012 (consented, budgeted probes: still one bounded batch, still fail closed) and ADR-036 (bounded recovery). ADR 0001 invariants are unchanged: attempts stay bounded and unknown state still fails closed.

## Alternatives considered

- **A second, lenient parser in `_claim`.** Rejected: the operator asked for reuse of `read_complete()` and strict handling of complete records.
- **Hold the event log's lock while reading.** Rejected: the check would depend on the sink being the same `EventLog` instance, and it would serialise a read behind every writer.
- **Retry the strict read.** Rejected: a stale fragment never resolves, and a retry loop adds timing to a spend path.
