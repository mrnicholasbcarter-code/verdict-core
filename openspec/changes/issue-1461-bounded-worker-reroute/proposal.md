# Bounded confirmation for worker reroutes (#1461)

## Why

In installed run `20261205T131837Z` (`b7944873`), `verdict serve` denied the worker's assigned route with `provider_unhealthy`. The replacement selection used eight confirmation probes, recorded a `probe_budget_exhausted` deferral, and selected no route. The runtime reported `pool_exhausted`. A spent confirmation budget is not an empty pool, and neither the run's task-eligibility counts nor the reported 57 tool proofs establish that a replacement was launchable.

Separately, the default worker-attempt calculation calls `selector.routes()`, which the production ladder does not provide. The run therefore recorded four attempts as its ceiling despite a discovered catalog of more than 500 rows. Raising that ceiling alone does not fix a selection that returns no route.

## What Changes

- On an ordinary replacement selection after a worker failure, let the selector make one additional, explicitly authorized batch of up to eight exact-route confirmations. Consider only candidates skipped for the first pass's confirmation cap. Preserve all hard gates and the existing first-pass behavior.
- Charge the additional batch to a durable run-scoped budget before any send. Cancellation, restart, and `--resume` do not restore that budget. Report a cap-limited miss separately from an empty pool.
- Derive the default worker-attempt ceiling from the existing discovery snapshot before filtering. Keep the 4/8/12 thresholds and explicit override. That number grants no probe or dispatch authority.

## Capabilities

### Modified Capabilities

- `route-selection`: an ordinary worker reroute may spend one opt-in confirmation batch for cap-deferred candidates, and a cap-limited miss is reported as `probe_budget_exhausted` rather than `pool_exhausted`. The delta is in [specs/route-selection/spec.md](specs/route-selection/spec.md).

## Impact

This advances the free-first mission by giving already-qualified, authorized replacements a bounded chance to be confirmed. A confirmation is not tool proof or a worker permit. This change does not widen admission, change identity mapping or reviewer policy, or enable extra live probes by default. The change is slow-lane because it touches probe authority; implementation starts after OpenSpec approval. Installed-main acceptance for [#1460](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1460) requires separate authorization for live probing and delivery.

Governing constraints: [ADR-012: consent and budgets](../../../docs/adr/ADR-012-consented-budgeted-probes.md), [ADR-036: bounded recovery](../../../docs/adr/ADR-036-goal-to-receipt-orchestration.md), and [route selection](../../specs/route-selection/spec.md).

## Evidence boundary

- **KNOWN:** installed run `20261205T131837Z` (`b7944873`) recorded eight confirmation probes, a `probe_budget_exhausted` deferral, no selected route, and a `pool_exhausted` report; the default attempt calculation read a `selector.routes()` the production ladder does not provide, so the ceiling fell back to 4 despite a catalog of more than 500 rows.
- **INFERRED:** a bounded extra batch for cap-deferred candidates lets an authorized replacement be confirmed without widening admission; the attempt ceiling should follow the discovered inventory count.
- **NOT AVAILABLE:** a live installed-main reroute that enters continuation and produces a digest-verified receipt; that check needs separate live authorization and is tracked as post-merge tasks 4.1 and 4.2.

## Acceptance criteria

- The default attempt ceiling is 4 below 50 discovered rows, 8 from 50, and 12 from 500 or more; an explicit `--max-attempts-per-node` wins (test).
- With opt-in off, a positive cap spent with a cap-deferred candidate blocks with `probe_budget_exhausted`, sends no extra confirmation, and makes no worker dispatch (test).
- With `--allow-reroute-confirmations`, one durable per-run batch confirms a distinct cap-deferred route and yields exactly one permit-backed worker dispatch, with no repeated or cooled-route probes (test).
- A genuinely empty pool still reports `pool_exhausted`; planner, reviewer, escalation, and first-pass-success selections send no extra confirmation (test).
- On merged main, an installed reroute enters continuation and produces a digest-verified receipt (post-merge, separate authorization).

