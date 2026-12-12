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
- **D3. A read-only log refuses `emit`.** With D2, a read-only log could otherwise append after an unfinished line with a stale counter. No production caller emits on a read-only log; refusing makes that impossible.
- **D4. Re-read after the reservation event.** The audit append goes through the same lock as every `emit`, so a genuine in-flight line is finished first. A fragment that no writer will finish (for example a write that failed with ENOSPC or EIO) is not: the audit line is appended to it and forms one corrupt complete line. `_claim` re-reads with `read_complete()` after the audit, inside the claim, so that case raises, the claim is released and no send is authorized. The re-read requires only that the log parses, so sinks that do not write `events.jsonl` (in-memory test sinks) keep working.

## Why the one-reservation guarantee holds

The O_EXCL claim file stays the single-winner guard. A crash leaves it in place, and resume opens the log with repair, which drops a crash-torn last line. The log check is the second guard, for a run whose claim file was lost. Under D1 it still sees every complete reservation event; only a line still being written is skipped, and that line cannot be a competing reservation, because a competitor would have lost on the claim file first.

## Risks / Trade-offs

- After D4 refuses a stale fragment, the log holds one corrupt complete line, so later reservations in that run also fail closed. That run already failed closed on `main`.
- Only an unterminated last line is tolerated. Any other damage remains a hard error.

## Security / trust implications

The reservation is the authority for up to eight extra live confirmation sends, so this change only narrows the cases that refuse it: an unfinished line written by the same run's own writer. It does not trust any new input. A corrupt complete event, a lost or taken claim, a failed durable write and a fragment no writer finishes all still refuse (D1, D4). The log stays digest-bound, and no event content is relaxed or rewritten. A read-only log can no longer append at all (D3).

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
