# Bounded confirmation for worker reroutes (#1461)

## Why

In installed run `20261205T131837Z` (`b7944873`), `verdict serve` denied the worker's assigned route with `provider_unhealthy`. The replacement selection used eight confirmation probes, recorded a `probe_budget_exhausted` deferral, and selected no route. The runtime reported `pool_exhausted`. A spent confirmation budget is not an empty pool, and neither the run's task-eligibility counts nor the reported 57 tool proofs establish that a replacement was launchable.

Separately, the default worker-attempt calculation calls `selector.routes()`, which the production ladder does not provide. The run therefore recorded four attempts as its ceiling despite a discovered catalog of more than 500 rows. Raising that ceiling alone does not fix a selection that returns no route.

## What changes

- On an ordinary replacement selection after a worker failure, let the selector make one additional, explicitly authorized batch of up to eight exact-route confirmations. Consider only candidates skipped for the first pass's confirmation cap. Preserve all hard gates and the existing first-pass behavior.
- Charge the additional batch to a durable run-scoped budget before any send. Cancellation, restart, and `--resume` do not restore that budget. Report a cap-limited miss separately from an empty pool.
- Derive the default worker-attempt ceiling from the existing discovery snapshot before filtering. Keep the 4/8/12 thresholds and explicit override. That number grants no probe or dispatch authority.

## Scope and impact

This advances the free-first mission by giving already-qualified, authorized replacements a bounded chance to be confirmed. A confirmation is not tool proof or a worker permit. This change does not widen admission, change identity mapping or reviewer policy, or enable extra live probes by default. The change is slow-lane because it touches probe authority; implementation starts after OpenSpec approval. Installed-main acceptance for [#1460](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1460) requires separate authorization for live probing and delivery.

Governing constraints: [ADR-012: consent and budgets](../../../docs/adr/ADR-012-consented-budgeted-probes.md), [ADR-036: bounded recovery](../../../docs/adr/ADR-036-goal-to-receipt-orchestration.md), and [route selection](../../specs/route-selection/spec.md).
