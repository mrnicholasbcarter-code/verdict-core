# Design: read-only closeout observation

## Context

The machine already has a strict `CLOSEOUT_PASSED` guard. The production adapter currently cannot satisfy it because cycle status does not include `passed`; calling that cycle from lifecycle also crosses the closeout ledger write boundary without its lock. The observer can use existing declaration, identity, spawn, evidence, and checker contracts without changing machine behavior.

## Goals / Non-Goals

Goals: connect valid accepted evidence to the existing DONE guard, refuse untrusted installed roots, and keep lifecycle observation read-only.

Non-goals: closeout timers, GitHub confirmation/evidence PR automation, new machine states, ledger kinds, schema changes, or changes to closeout cycle behavior.

## Decisions

The observer first selects a declaration by delivered PR number, then checks installed-main identity, then checks evidence existence, then invokes non-draft `check_dod` with the existing 120-second timeout. Only a no-failure exit code zero yields the machine's exact success mapping. All other outcomes remain in CLOSEOUT with an internal waiting reason. The injected `closeout_reader` path and outer stage checks are unchanged.

## Risks / Trade-offs

The stage can remain in CLOSEOUT until humans complete accepted evidence; this slice does not automate confirmation or evidence submission. The checker runs in the installed root and can take up to the existing 120-second draft checker timeout. Failure details are intentionally not persisted or exposed as acceptance evidence.

## Security / trust implications

Installed-main identity is checked before reading the accepted evidence for acceptance. A mismatch, dirty tree, or unknown unit identity refuses checking. The only spawned command uses the existing closeout `execute.spawn` boundary, which applies process limits and output scrubbing. Checker output is not surfaced as accepted evidence.

## Routing / context / memory implications

None. This stage has no model routing, context, or memory behavior.

## Migration / rollback

No data migration is required. Revert the stage observer change to restore prior behavior; no closeout ledger rows or evidence files are created by this observer.

## ADR impact

No new ADR is required. The change reuses the existing closeout identity, checker, evidence schema, and lifecycle transition contracts.
