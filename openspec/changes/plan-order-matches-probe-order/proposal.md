# Manual refresh plan lists routes in probe order (#1481)

## Why

A manual refresh printed its numbered plan grouped by capacity class (free first), but the coordinator probes in its own candidate order: priority band, then providers in turn by rank hint and route id. With `ap/metered` and `zz/unknown` the plan printed `zz/unknown` first and the transport saw `ap/metered` first. The numbering read as a run order that execution did not follow, and the consent text says prepaid groups come first.

Nothing extra was charged. The same routes were probed and the same caps applied. The defect was a misleading order shown to the operator.

Operator decision, 2026-12-11: print the plan in the order it will actually run. What gets probed does not change.

Evidence boundary:

- KNOWN: the issue's two-route reproduction, and the code paths in `_manual_candidates` and `select_candidates`.
- INFERRED: that operators read the numbering as a run order.
- NOT AVAILABLE: any live gateway run. The tests use an injected transport.

## What Changes

- The plan's numbered route list follows the coordinator's candidate order. One function, `order_candidates`, defines that order, and both the plan and `select_candidates` call it.
- Which routes survive the route cap is unchanged: capacity-group order, so a cap never drops a prepaid route for one that may cost money.
- Capacity groups, per-group consent, defaults and spend disclosure are unchanged.

## Capabilities

### Modified Capabilities

- `bounded-model-refresh`: the plan's route list is in probe order.

## Impact

Fast lane. The printed order changes. No eligibility, spend or account-risk rule changes, and the set of probed routes, the caps and the consent gates are untouched. Touches `verdict/actions/model_refresh.py` and `verdict/orchestration/verified_refresh.py`.

## Acceptance criteria

- With `ap/metered` and `zz/unknown`, the plan numbers `ap/metered` first and the transport sees it first.
- A test fails if the printed order and the probe order differ at concurrency 1.
- The route cap drops the same routes as before.
