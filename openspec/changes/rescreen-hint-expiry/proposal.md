# Rescreen hints expire after 24 hours (#1476)

## Why

`~/.verdict/health-cache.json` held 5,859 rescreen hints on 2026-12-11, about 13% of the file. Every writer that goes through `merge_and_save` loads and saves them under the lock. 5,019 of the hinted routes have no health entry. The oldest hint is from 2026-11-05.

Hints come from three places: acceptance (failing listed routes, at most 8 per run), a decision that fell back to subscription (its free routes), and every subscription fallback that is not `frontier_worthy` (every FREE assessment). `complete_rescreen()` is the only thing that removes one, and the screen calls it only after it sends that route a turn. A free route the screen never probes (no tool support, a stale catalog, outside the capacity filter, gone from the inventory) keeps its hint for good.

A hint is a scheduling hint only. It is never health, proof or dispatch permission. Holding one for a route the screen cannot reach carries no information and costs every cache write.

Operator decision, 2026-12-11 (binding): expire hints after 24 hours, which is the screen's own cycle, and clear the existing backlog once. The screen still consumes a hint when it sends that route a turn.

## What Changes

- `HealthCache` drops a rescreen hint 24 hours after it was queued (`RESCREEN_HINT_TTL`). The age is taken from the timestamp `request_rescreen` already stores.
- The drop happens when the cache loads. Every reader and every writer (`save`, `merge_and_save`, `reload`) loads under the same code path, so `rescreen_requests()` never returns an expired hint and the next save leaves it out of the file.
- `rescreen_requests()` also filters at read time against the cache's clock, so a long-lived cache object stops reporting a hint once it ages out.
- A hint whose stamp cannot be read, or lies more than one hour in the future, is dropped too. A future stamp would otherwise never expire.
- `complete_rescreen()` is unchanged. `request_rescreen()` for a route that is already hinted renews its clock.
- **The one-time backlog clear is the expiry itself.** There is no migration step and no operator action. The first cache save after the new code is installed removes every hint older than 24 hours, which is the whole existing backlog (measured on 2026-12-12: 5,852 hints, none under 24 hours old, the youngest 247 hours old). Afterwards the same rule keeps it empty, so the clear is idempotent. A hint younger than 24 hours at that moment is kept, which is correct: the screen may still reach it.
- `HealthCache.__init__` takes an optional `clock` (default: UTC now) so tests can pin time.

## Capabilities

### New Capabilities
- `contested-proof-rescreen`: rescreen hint lifetime. The capability is defined by the active change of that name, which has not been archived; this change adds one requirement and modifies none of its requirements.

### Modified Capabilities
None.

## Impact

- `verdict/orchestration/health_cache.py` and `tests/test_health_cache.py`.
- No eligibility change. A hint never entered eligibility, health or dispatch permission and still does not. No API, CLI, schema or install change. The cache JSON keeps the same shape; the `rescreen_requests` key is simply absent when no hint is live (as it already was when empty).
- Behaviour change a reader will see: a route that acceptance or a fallback hinted is screened out of turn only if the screen reaches it within 24 hours. The screen runs every six hours, so a reachable route gets about four chances.

## Overlap with active changes

- `contested-proof-rescreen` and `agentic-recovery-streak` both touch the requirement "Acceptance queues rescreen hints for failing listed routes". This change does not modify that requirement. Its scenarios still hold: right after acceptance queues a hint, `rescreen_requests()` contains the route.

## Evidence boundary

KNOWN: `request_rescreen` stamps each hint; `complete_rescreen` is the only remover; `_load` runs under the lock for every `save` and `merge_and_save`, so a load-time filter reaches every writer. On the operator's cache on 2026-12-12, 5,852 hints, 0 younger than 24 hours.

INFERRED: the screen reaches a reachable hinted route inside 24 hours (it runs every six hours), so expiry loses no hint that would have been consumed.

NOT AVAILABLE: the post-merge size of the real cache file after the installed code runs. That is task 2.4.

## Acceptance criteria

1. A hint older than 24 hours is absent from `rescreen_requests()` and from the file after any save; a hint younger than 24 hours survives both.
2. `complete_rescreen` still removes a hint.
3. A cache holding hundreds of old hints is cleared by its first save, and a second save changes nothing.
4. No health entry, proof record, eligibility result or dispatch permission changes.
