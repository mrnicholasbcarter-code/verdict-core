# Rescreen hint expiry design (#1476)

## Context

`HealthCache._rescreen_requests` maps route id to the ISO time `request_rescreen` stored. Hints are read by `screen_models` through `rescreen_requests()` and removed by `complete_rescreen()` after the screen sends that route a turn. Function names are the stable anchor; line numbers are not.

## Goals / Non-Goals

Goals: bound the lifetime of a hint at 24 hours; clear the existing backlog without a migration or operator action; keep `complete_rescreen` behaviour.

Non-goals: change which routes get hinted, change eligibility, change the screen's selection or caps, and add a size cap or a separate cleanup job.

## Decisions

1. **Expire in `_load`, not in a separate pass.** `_load` runs for the constructor, `reload`, `save` (through `_merge_in_memory_over_disk`) and `merge_and_save`, so every writer sheds expired hints while it holds the lock and writes the result. No new lock hold, no new write.
2. **Also filter in `rescreen_requests()`.** A cache object kept open past a hint's 24th hour stops reporting it without a reload. The read uses the cache clock.
3. **"Clear once" is the expiry applied at first load.** An explicit migration needs a version marker, a one-shot code path and a way to run it. The expiry alone clears the backlog on the first save, is idempotent, and keeps the cache clean afterwards. On the real cache every hint was already older than 24 hours.
4. **Drop unreadable and far-future stamps.** A stamp that does not parse, or lies more than one hour ahead, would never age out. One hour of tolerance keeps ordinary clock skew between processes harmless.
5. **Injectable clock.** `HealthCache(clock=...)` defaults to UTC now. Tests pin time; production callers are unchanged.
6. **`request_rescreen` for a hinted route renews it.** It already overwrote the stamp; this is kept and tested.

## Risks / Trade-offs

- **[A reachable route's hint expires first]** The screen runs every six hours with caps, so a reachable route gets about four chances in 24 hours. A route the screen cannot reach in a day loses the hint and gets it again when a fallback or acceptance requeues it. Acceptable: this is the operator's decision of 2026-12-11.
- **[Clock skew]** A writer with a clock far ahead could expire another writer's hints early. A hint is a scheduling hint and is requeued by its sources, so the cost is one missed out-of-turn probe.
- **[Hint count not capped within 24 hours]** The every-free-route hint from a non-frontier subscription fallback can still queue many hints a day. The cap is 24 hours of arrivals, not 5,859 and growing. A size cap is a separate decision.

## Security / trust implications

No new input, network call or trust boundary. A hint never entered eligibility, health, proof or dispatch permission, and dropping one does not either.

## Routing / context / memory implications

None for routing or ranking. The change shortens how long a scheduling hint is kept in the health cache file and in memory.

## Migration / rollback

No migration. The first save after the new code drops hints older than 24 hours. Rollback: revert the change; the file shape is unchanged, and hints dropped meanwhile are requeued by their sources.

## ADR impact

No ADR needed. No admission, routing or architectural invariant changes. The rule "hints are scheduling hints only" is kept.
