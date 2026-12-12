# Design: plan order matches probe order

## Context

`_manual_candidates` sorts by capacity group, and the plan prints that order. `select_candidates` re-sorts by priority band and round-robins providers, and that is the real probe order. The two orders differ, so the numbering misleads.

## Goals / Non-Goals

- Goal: the printed order is the probe order, from one shared definition.
- Non-goal: change which routes are probed, the caps, or the consent groups.

## Decisions

- Extract `shape_candidates` (alias-family collapse, `order_candidates`, fairness cap) from `select_candidates` and call it from the plan. A single definition cannot drift.
- Keep capacity-group order for choosing which routes fit under the route cap, so a cap still drops costly routes first. The survivors are then re-ordered for printing.
- Capacity groups for consent keep their own order. They are a set of consent prompts, not a run order.
- In the manual planner, alias collapse and the fairness cap run after the route cap (`verdict/actions/model_refresh.py` slices to the cap first, then shapes). A collapsed duplicate frees a slot that is not backfilled, so the plan never lists, or asks consent for, more routes than the cap kept. The coordinator's `select_candidates` shapes before it slices, so agreement between plan and transport comes from the shared `shape_candidates` call and the already-limited IDs the manual executor receives, not from identical operation order.

## Risks / Trade-offs

- A plan can now list a metered route before a free one. That is the real order, and the consent groups still show free first.
- Order within a priority band depends on the rank hint. A changed hint between plan and run is covered by the existing plan digest and TTL.

## Security / trust implications

None. No new input, no new consent path. The set of probed routes and the consent gate are unchanged.

## Routing / context / memory implications

None. Routing, context and memory are untouched. Only the printed order of a manual refresh plan changes.

## Migration / rollback

No data migration. Roll back by reverting the commit; the plan returns to capacity-group order.

## ADR impact

None. No ADR changes.
