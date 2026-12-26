# Design: Revision feedback

## Context

Rebuilding from the original prompt and only the newest failure discards the previous finding when the failing gate changes.

## Goals / Non-Goals

Keep both findings visible without carrying stale feedback across attempts or changing publication criteria.

## Decisions

Collect the status and sanitized detail for each permitted revision in order. Use the collection length for the existing revision limit. Fence the combined text once when rebuilding from the original prompt.

### Security / trust implications

The existing nonce check covers the complete feedback payload. Findings remain untrusted data, not instructions or approval.

### Routing / context / memory implications

The final revision can include one additional 500-character detail plus its status. No routing, call budget, storage or wall-clock change.

### Migration / rollback

No state migration. Reverting restores latest-only prompts on subsequent attempts.

### ADR impact

ADR-052 review and operator approval gates remain unchanged.

## Risks / Trade-offs

An earlier finding may already be resolved. Chronological order retains the newer context without treating either finding as a new gate.
