# Design: Research-basis re-entry ordering

## Context

`ResearchBasis.record()` reads the folded stage ledger. It must return a previously recorded base revision idempotently, but it must reject a first capture once any transition reaches `SPECIFY`. Evaluating the late-capture guard first incorrectly blocks valid reuse after controller recovery.

## Goals / Non-Goals

Goals:
- Reuse the original recorded revision regardless of later SPECIFY transitions.
- Continue rejecting a new capture after SPECIFY.
- Make the smallest code change and protect both behaviors with tests.

Non-goals:
- Changing `pin_execution_base`, ledger entries, transition rules, or recovery behavior outside research-basis capture.

## Decisions

Search the folded entries for `research_basis` first and immediately return its `base_revision`. Only when no such entry exists, inspect transitions for `to == SPECIFY` and raise `research_basis_too_late`; otherwise read and append the current HEAD as before. Document this ordering in a one-line method docstring.

### Security / trust implications

No new trust boundary is introduced. Reuse trusts the same durable ledger entry that was previously used; the SPECIFY guard remains effective for all first-time captures.

### Routing / context / memory implications

None. This change only affects lifecycle research-basis lookup ordering and performs no additional model or routing work.

### Migration / rollback

No migration is needed. The change is backward compatible with existing ledgers. Reverting restores the prior ordering but does not alter stored entries.

### ADR impact

None. This is a localized correction to existing lifecycle behavior, not an architectural decision.

## Risks / Trade-offs

A malformed existing `research_basis` entry remains subject to the existing ledger validation and field access behavior. The implementation intentionally does not broaden validation or alter `pin_execution_base`.
