# Design: Ambiguous PR creation

## Context

A timeout after GitHub applies a create leaves no delivery record. An empty lookup cannot distinguish that outcome from a request GitHub never received.

## Goals / Non-Goals

Prevent a second create for the same run. This change does not implement automatic replacement of closed PRs, migration of historical runs, or broader story scheduling.

## Decisions

Claim `pr-create.intent` exclusively and flush the marker and its directory before invoking create. Put that correlation marker in the PR body. On retry, accept only a unique open draft with matching marker, expected head revision and branch filters. Otherwise report `creation_unconfirmed`.

## Risks / Trade-offs

A crash after reserving intent but before sending create can require operator reconciliation. This favors avoiding duplicate effects over unattended retries.

## Security / Trust Implications

The marker is correlation data, not authorization. Existing worktree and independent review gates remain in force.

## Routing / Context / Memory Implications

No model selection, context, or provider policy changes. Intent belongs to the existing run directory.

## Migration / Rollback

No migration for earlier runs. Do not retry outstanding intents with an older binary that ignores them; reconcile remotely first.

## ADR Impact

No change to ADR-052: the operator still owns merge, and publishing a draft does not establish readiness or Done.
