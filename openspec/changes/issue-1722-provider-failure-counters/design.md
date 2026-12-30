## Context

A stage debit is saved before its work starts. `debit_void` already returns a debit when no model was called. Provider failures happen after a model call, so they stayed charged.

## Goals / Non-Goals

Goals: separate provider failures from design defects, keep every retry bounded, survive a crash at any point.

Non-goals: retries in PLAN or EXECUTE, new routes, any change to spend caps.

## Decisions

- **One entry moves the charge.** `debit_move` returns the SPECIFY debit and charges the counter together. It cannot be half written, so a crash leaves either the original debit or the finished move. The ledger refuses a second move or void of the same dispatch.
- **Class from typed fields only.** Infrastructure is HTTP 408, 429, 500, 502, 503, 504 or 529, or the client's own `timeout` or `transport` token. Malformed is a reply cut off at the length limit, an empty or unreadable reply, or one that is not the JSON verdict asked for. A reply from another model than the one asked is never retried, however it ended. When there is an HTTP status, the error text is ignored. Everything else, including 401, 402, 403 and a wrong model, is unclassed and is not retried.
- **One real defect decides the attempt.** If any draft in the attempt met a real finding or an unknown failure, the attempt stays charged.
- **All routes must agree.** The builder may try several routes. Its failure is recoverable only if every one was a provider failure; any malformed reply uses the smaller counter.
- **Stop when the counter is used up.** The last charge also blocks the story. If a crash prevents the block, the next run blocks before doing any work. After an operator resumes the story, further failures use ordinary design attempts.
- **A model call stops at the time left.** Drafter, builder and reviewer calls stop after 600 seconds or the drafting time left, whichever is shorter, counted over the whole call. Nothing is published once the drafting time is used.
- **A crash between the two draft-state files stays readable.** The checksum file names both versions while the state is replaced, and always the one on disk, so repeated crashes stay readable. A file that matches neither is refused.
- **Wait between outages.** 15 seconds more after each infrastructure failure, up to 60.

## Risks / Trade-offs

- A long outage uses the five retries in a few minutes and then waits for the operator, as today.
- A provider that keeps returning broken JSON costs three calls before the story stops.

## Security / trust implications

Model text cannot choose the class: a reply that says "timeout" is an ordinary reply. Denials are never retried.

## Routing / context / memory implications

Each retry selects its routes again through the normal eligibility checks. Context and memory do not change.

## Migration / rollback

No migration. Older code does not know `debit_move`, so it still counts the returned attempts as spent. It may then refuse the ledger as invalid, which stops the story instead of adding work.

## ADR impact

No ADR change. The two-repair limit and approval rules stay as they are.
