# The discovery funnel counts FREE only from facts (#1496)

## Why

The discovery funnel still counts a route as FREE when its stored health-cache reason is `free_suffix`. That reason is a name rule: the classifier stopped writing it in #1172 ("capacity from facts not names"), and AGENTS.md says a name never decides a route's cost class. Old entries keep the string until the route is probed again, so the funnel's `free_by_fact` count and `free_by_rule` still include routes whose class came from a name. Where the identify report has no class for a route, the same set also supplies FREE to the funnel's agentic gate in the tool_ok stage, so the name chooses the class there too.

## What Changes

- `_FREE_EVIDENCE_VALUES` in `verdict/discovery_funnel.py` no longer lists `free_suffix`. A route whose only FREE signal is that stored reason is not counted in `free_by_fact` or `free_by_rule`, and the tool_ok stage treats it as unclassified, like any route the identify report does not list.
- The comments that described a live `free_suffix` rule are corrected in `verdict/discovery_funnel.py` and `verdict/openrouter_free_set.py`.
- `verdict/workers.py` is unchanged. Its `:free` fallback in `OmniRouteWorkerClient._select_models` picks candidates by name, which the invariant does not allow for routing. It is kept for now because the client has no production caller (only its export in `verdict/__init__.py` and `tests/test_workers.py`). Before it is wired into dispatch it must ask the capacity classifier instead; that decides who is eligible, so it is slow lane and needs a design first.

## Capabilities

### New Capabilities
- `discovery-funnel`: FREE counting from fact-based evidence. The capability is defined by the active change `discovery-funnel-report`, which has not been archived; this change adds one requirement and modifies none of its requirements.

### Modified Capabilities
None.

## Impact

- `verdict/discovery_funnel.py`, `verdict/openrouter_free_set.py` (comment only) and `tests/test_discovery_funnel.py`.
- Report only. `build_funnel` and `run_funnel` are called only by the `verdict discovery funnel` report; no routing, admission or eligibility path reads `_FREE_EVIDENCE_VALUES`. No API, CLI, schema or install change.
- Behaviour change a reader will see: the funnel's FREE count can drop by the number of stored `free_suffix` entries until those routes are probed again, and a recovering route with only that evidence and no identify class is counted as `recovery_unclassified` instead of being held as FREE.

## Evidence boundary

KNOWN: `classify_route_capacity` in `verdict/capacity.py` no longer returns `free_suffix`. A `git grep` of `verdict/` finds `_FREE_EVIDENCE_VALUES` used only in `build_funnel`, and no other reader of `capacity_evidence` maps `free_suffix` to FREE. The new tests fail on origin/main and pass on this branch.

INFERRED: from #1496, 10 of 2,432 entries on the operator's health cache carried `free_suffix` on 2026-12-12, so the live FREE count drops by at most 10.

NOT AVAILABLE: the funnel output on the operator's real `~/.verdict` after merge. That is task 2.4.

## Acceptance criteria

1. A stored `free_suffix` entry with no class from the identify report is not counted FREE, and `free_by_rule` has no `free_suffix` key.
2. The same route with fact-based evidence (`plan_free`) is still counted FREE.
3. A recovering route with only `free_suffix` evidence and no identify class is counted as `recovery_unclassified`, not held as FREE.
4. `tests/test_serve_capacity_order.py::test_route_name_never_makes_a_route_free` and `::test_route_name_never_makes_a_route_paid` still pass.
