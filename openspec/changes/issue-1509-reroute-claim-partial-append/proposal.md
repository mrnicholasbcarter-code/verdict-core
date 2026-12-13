# Reroute reservation during an event append (#1509)

## Why

The extra worker-reroute confirmation batch from `issue-1461-bounded-worker-reroute` is reserved once per run. Before it reserves, `RerouteConfirmations._claim` checks `events.jsonl` for an earlier batch. It opens the log with `EventLog(repair=False)`, whose constructor parses the whole file strictly. Since #1462 several threads of one run append to that log, so the check can meet another thread's half-written last line. It then raises `torn tail`, and the batch ends with `reservation_unavailable`: the run loses its only extra batch because of a line that was about to be finished.

The independent review of #1504 reproduced `reservation_unavailable` on an incomplete last line (#1509). #1504 added `EventLog.read_complete()`, which parses only up to the last newline, for the same race in the openspec progress projection.

## What Changes

- The reservation check validates every complete event and ignores only an unfinished last line, using the existing `EventLog.read_complete()`. No second event-log parser.
- A corrupt complete event still makes prior state unvalidatable, so the reservation stays unavailable and nothing is sent.
- Before authorizing a send, require a successful durable append and re-read the run log under the claim. Require exactly one new, complete reservation matching this batch. A corrupt line or a sink that returns without writing the reservation cannot authorize a send.
- A read-only `EventLog(repair=False)` opens on its complete lines and refuses to append; its `read()` still reports a torn tail.
- Every live append checks for a complete line boundary under the writer lock. An ordinary event cannot hide an abandoned fragment by appending to it before the reservation arrives. Startup repair is unchanged.
- If a live write might have reached the log but did not complete durably, stop that writer until recovery. A newline alone cannot prove the in-memory sequence is safe to reuse.

## Capabilities

### Modified Capabilities

- `route-selection`: adds one requirement on how reservation state is validated while another thread appends. The delta is in [specs/route-selection/spec.md](specs/route-selection/spec.md). It refines, and does not change, the requirement "The extra confirmation batch has one durable reservation per run" in the active change `issue-1461-bounded-worker-reroute`.

## Impact

Slow lane (operator, 2026-12-12): this changes when the spend-authorizing reservation succeeds. The batch budgets, the one-reservation-per-run rule, eligibility and admission are unchanged. A transient false refusal is removed, but a sink that only collects events in memory can no longer authorize a batch. This keeps the bounded chance to confirm a qualified replacement without spending against an unrecorded reservation.

Governing constraints: [ADR-012: consent and budgets](../../../docs/adr/ADR-012-consented-budgeted-probes.md), [ADR-036: bounded recovery](../../../docs/adr/ADR-036-goal-to-receipt-orchestration.md), [ADR 0001: control-plane invariants](../../../docs/adr/0001-verdict-control-plane-invariants.md).

## Evidence boundary

- **KNOWN:** on `main` `4c7b9502`, `EventLog(path, repair=False)` raises `torn tail at line N` from its constructor when the last line has no newline, and `reserve()` maps that to `reservation_unavailable`. A tested build of this design exists on branch `duet/1509-reroute-claim-partial-append` (draft PR #1520), whose new tests fail on `main` with `reservation_unavailable`.
- **INFERRED:** in a live run, the window is any `reserve()` that overlaps another thread's `emit`; no installed-run occurrence has been captured yet.

## Acceptance criteria

- A batch that reserves while another thread's append is unfinished obtains the reservation, and the log then shows that event and the reservation event, each complete (test; fails on `main` with `reservation_unavailable`).
- Four concurrent reservations during an append give exactly one reservation, three `reservation_spent` and one reservation event (test).
- A reservation recorded as a complete event is still seen behind an unfinished line, giving `reservation_spent` and no send (test).
- A corrupt complete event, or a fragment no writer finishes, gives `reservation_unavailable`, releases the claim and sends nothing (test).
- A successful sink response with missing, mismatched or duplicate reservation evidence cannot authorize a send. An unrelated append after a matching durable reservation does not invalidate it (tests).
- `EventLog(repair=False)` opens beside an unfinished line, `read()` still raises `torn tail` and `emit` refuses (test).
- On merged main, an installed reroute that reaches the extra batch while other threads emit records exactly one reservation event and a digest-verified receipt (post-merge, separate authorization).
