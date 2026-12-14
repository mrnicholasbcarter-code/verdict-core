# Funnel FREE from facts design (#1496)

## Context

`build_funnel` in `verdict/discovery_funnel.py` builds `hc_free` from health-cache entries whose `capacity_evidence` rule (the part before the first `:`) is in `_FREE_EVIDENCE_VALUES`. `hc_free` is the FREE set when the identify report has no task-pool data, and in the tool_ok stage it supplies a FREE class for any route the identify report does not classify. Function names are the stable anchor; line numbers are not.

## Goals / Non-Goals

Goals: no reader in the funnel treats the retired `free_suffix` reason as FREE; correct the comments that describe it as live; record the decision on the `:free` fallback in `verdict/workers.py`.

Non-goals: rewrite stored health-cache evidence at load, change the classifier, change `OmniRouteWorkerClient`, or add other FREE reasons to the set.

## Decisions

1. **Remove the value from the set (issue option 1).** It is the only reader that maps the string to FREE, so removing it there is enough and touches no shared health-cache code. Rewriting stored evidence at load (option 2) would change a file every writer shares, for no other reader.
2. **Keep `verdict/workers.py` as it is.** Its `:free` fallback picks candidates by name, but the client has no production caller. Routing it through the classifier changes who is eligible, which is slow lane; it needs a design before the client is wired into dispatch.
3. **A route with only `free_suffix` evidence becomes unknown, not paid.** The funnel never makes a route paid from a name, so the change can only lower FREE counts and remove FREE holds.

## Risks / Trade-offs

- **[A recovering route is no longer held]** A route with only `free_suffix` evidence that is recovering and not classified by the identify report is now counted as `recovery_unclassified` and passes the funnel's tool_ok stage, as every unclassified route already does. This is the report only; routing is unaffected.
- **[Lower FREE count]** The funnel's FREE count can drop by the stored `free_suffix` entries (10 on the operator's cache per #1496) until they are probed again. That is the intended correction.
- **[`gateway_free_tier` is not in the set]** The classifier emits it as FREE, so the funnel under-counts those routes when it falls back to the health cache. That is a separate, pre-existing gap and is left for a follow-up.

## Security / trust implications

No new input, network call or trust boundary. The funnel stays read-only and makes no writes.

## Routing / context / memory implications

None. The funnel is a report; no routing, admission, eligibility or context path reads `_FREE_EVIDENCE_VALUES`.

## Migration / rollback

No migration. Stored `free_suffix` entries are left in the cache and simply no longer count as FREE until the route is probed again. Rollback: revert the change.

## ADR impact

No ADR needed. The change makes the funnel conform to the existing invariant "a name never decides a route's cost class" (ADR-049) rather than changing it.
