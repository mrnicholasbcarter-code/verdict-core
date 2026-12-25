# Design - story DELIVER ready gate

## Context

`make_deliver_port` dispatches `DeliverRunRequest` with `run_ready_gate=False`. The existing `deliver_run` path skips cross-family review/CI readiness, does not mark the PR ready, and does not produce `delivery-ready-evidence.json`. READY then holds because that evidence is absent.

## Goals / Non-Goals

Goals: use the existing ready gate, fail closed when readiness is absent, and reconcile an already-ready delivery without repeating publication. Non-goal: reimplement or alter the delivery service's cross-family review, CI, GitHub mutation, or evidence-writing behavior.

## Decisions

Enable `run_ready_gate` in the DELIVER request and keep `deliver_run` as the only implementation of the ready gate. After dispatch or reconciliation, require `ready is True` before emitting `DELIVERY_PUBLISHED`; otherwise block with `ready_reason`, falling back to `ready_gate_failed`. Include readiness fields when converting service outcomes and reading an existing delivery record.

## Risks / Trade-offs

A gate failure can leave a published draft PR, but DELIVER blocks and cannot claim readiness. A later resume can reconcile a persisted ready delivery record without a second publication effect. This favors fail-closed behavior over automatic retry because delivery publication is not retry-safe.

## Security / trust implications

The existing delivery service continues to own review, exact-head CI, `gh pr ready`, and evidence creation. No gate is bypassed, and an unproven ready state cannot advance the lifecycle.

## Routing / context / memory implications

None. The change adds no model route, context, or memory behavior; delivery continues to use the service's configured reviewer path.

## Migration / rollback

No data migration is required. Rollback is the prior DELIVER behavior, which skips the ready gate; delivery records remain service-owned and existing lifecycle effect reconciliation remains read-only.

## ADR impact

No ADR changes. This implements the existing policy that a story PR must pass the delivery ready gate before lifecycle progression.
