# Preventing provider rate limits during route screening

**Date:** 2026-12-05
**Topic:** How to probe many models fast without triggering cool-downs.
**Decision it informs:** Raise screen caps, rotate fairly, pace provider chunks.

## Summary

Verdict's own 429 storm is mostly self-inflicted: the screen orders candidates strongest-rating-first and each run starts at the same top routes, so it hammers a handful of already-throttled connections while thousands of routes never get a turn. OmniRoute already implements the whole cooldown/failover/retry apparatus (classified 429s, `Retry-After` hints, per-connection `rateLimitedUntil`, circuit breakers, cross-connection rotation with up to 3 attempts). Verdict therefore should not retry or pace routes that OmniRoute is already pacing; it should (a) read OmniRoute's cooldown state instead of re-probing into it, (b) order probes least-recently-probed first so a run advances through the inventory rather than replaying the head, and (c) enforce a client-side per-provider concurrency cap plus a short (10–15 s) pause between provider chunks. A naive per-route token bucket is the wrong layer; the connection is the throttled unit.

## Findings

### F1 — The screen replays the same routes every run [high]

`screen_record.split_by_record` orders candidates by group then provider pass-rate then the caller's rating order; it never considers how recently a route was probed. `identify.py`'s `scheduled()` interleaves only a fixed third-group share. With the scheduled caps of 40 routes / 16 per provider per 6 h, and a 600 s wall budget in practice reaching ~59 routes, the same well-rated head is retried every run while the rest never gets a probe. **Evidence:** `verdict/screen_record.py:296-309`, `verdict/identify.py:706-735`, `verdict/identify.py:540` (`deadline = monotonic() + DEFAULT_MAX_WALL_SECONDS`).

### F2 — The skip-fresh check ignored passport expiry [high, fixed]

`skipped_fresh` used only the 24 h health-cache agentic TTL; `choose`/dispatch read a 6 h passport with a 10-min permit window. For 18 of 24 h the screen skipped a route the selector considered expired, so its passport was never refreshed. **Evidence:** `verdict/identify.py:621-624` (now also calls `_passport_stale_for_screen`), `verdict/model_passports.py:43` (`PASSPORT_TTL_SECONDS = EVIDENCE_FRESH_SECONDS`), `verdict/orchestration/health_cache.py:92` (`DEFAULT_EVIDENCE_FRESH_SECONDS = 6*60*60` ACROSS a 24 h agentic TTL), `verdict/admit_prove_confirm.py:114-127`.

### F3 — OmniRoute already owns cooldown, retry and failover [high]

OmniRoute classifies 429s (`classify429FromError`), parses upstream retry hints (`resolveUseUpstream429BreakerHints`), persists a per-connection `rateLimitedUntil` set by the upstream 429 handler, rotates across connections with a default of up to three provider attempts, and runs circuit states `closed`/`open`/`half_open` with a bounded half-open probe. A synthetic 429 cooldown defaults to 1 s for concurrency limits and 15 min for quota auto-ping failures. **Evidence:** `~/dev/OmniRoute/open-sse/services/accountFallback.ts:44-54,86-113,522-532`, `~/dev/OmniRoute/open-sse/services/accountFallback/concurrencyLimit429.ts:16`, `~/dev/OmniRoute/src/lib/usage/providerLimits.ts:371-401`, `~/dev/OmniRoute/docs/OMNIROUTE_PROVIDER_FAILOVER.md` ("up to three provider attempts, retries rate limits and timeouts… Circuit states are closed, open, and half_open").

### F4 — The connection, not the route, is the throttled unit [medium]

OmniRoute's cooldown key is per-connection (`connection.rateLimitedUntil`), typically one OAuth account with several models. Four Codex accounts share one provider prefix and therefore one provider-level stop signal in Verdict's screen. Probing many routes of one provider back-to-back exhausts that account's window regardless of how the routes are ordered. **Evidence:** `~/dev/OmniRoute/src/lib/usage/providerLimits.ts:371-386` (cooldown read from `connection.rateLimitedUntil`), `verdict/identify.py:700-701` (`stopped_providers.add(provider)` on `rate_limited`).

### F5 — Least-recently-probed rotation plus a per-provider chunk pause is the standard fix [medium]

When a large candidate set shares many throttled accounts, the usual approach is: order by least-recently-attempted (so a run covers new ground), cap in-flight requests per provider, and insert a short delay between batches to stay under per-minute windows; rely on the provider's `Retry-After` for the long tail rather than tightening the client bucket. **Evidence:** general rate-limit engineering practice; corroborated by OmniRoute's own design (F3) which rotates connections and honors retry hints instead of a global per-route pacer. Confidence medium because the concrete per-provider limits are provider-specific and not published uniformly.

### F6 — Provider-published limits are the ceiling, not the target [medium]

OpenAI (ChatGPT subscription via OAuth), Anthropic (Claude Code subscription), Google (Gemini/Antigravity) and NVIDIA NIM each publish different RPM/RPD/concurrency ceilings and change them without notice; a probe loop should stay well under the published RPM and back off on the first 429 rather than sizing to the ceiling. NVIDIA NIM's free tier and Google's free tier are the most aggressive 429 sources observed in this session. Confidence medium: the exact current numbers were not confirmed against live provider documentation in this pass (the web-research agent was rate-limited), so this finding states the shape, not a table of numbers.

## Recommendations

1. **Read OmniRoute's cooldown before probing.** Before a probe, prefer routes whose connection is not in `rateLimitedUntil`. OmniRoute already exposes this state; duplicating a per-route bucket in Verdict fights it. *(load-bearing)*
2. **Least-recently-probed first.** Add last-probed time (already stored in `ScreenRecord`) as the primary sort inside each group, so successive runs walk the inventory instead of replaying the head. *(load-bearing)*
3. **Cap concurrency per provider and pause between chunks.** Probe each provider in chunks of N routes, then sleep 10–15 s before the next chunk and before switching providers; keep N below the provider's published RPM ÷ 60 × chunk-seconds. *(load-bearing)*
4. **Keep the raised caps but let the wall budget, not a small `--max-routes`, bound a run.** A run should stop on time, not on count, and report what it did not reach as `skipped_deadline` for the next run. *(supporting)*
5. **Do not add a second global retry loop.** OmniRoute already retries transient 429s with failover; Verdict's job is selection and evidence, not transport retry. *(supporting)*

## Sources

- `~/dev/OmniRoute/open-sse/services/accountFallback.ts` (429 classification, cooldowns, circuit hints) — primary.
- `~/dev/OmniRoute/open-sse/services/accountFallback/concurrencyLimit429.ts` (`CONCURRENCY_LIMIT_COOLDOWN_MS`) — primary.
- `~/dev/OmniRoute/src/lib/usage/providerLimits.ts` (per-connection `rateLimitedUntil`) — primary.
- `~/dev/OmniRoute/docs/OMNIROUTE_PROVIDER_FAILOVER.md` (failover/circuit policy) — primary.
- `verdict/screen_record.py`, `verdict/identify.py`, `verdict/model_passports.py`, `verdict/admit_prove_confirm.py` (Verdict's current logic) — primary.
- Live screen runs `2026-12-05` (52 then 59 routes checked, `wall_cap`, codex `rate_limited→skipped_provider_stopped`) — primary observation.

## Open gaps

- Concrete per-provider RPM/RPD/concurrency numbers were not confirmed against live provider docs (the web-research agent 429'd). The implementation should treat them as unknown and rely on OmniRoute's cooldown feedback rather than a hardcoded table.
- Whether OmniRoute exposes `rateLimitedUntil` through an API Verdict already calls was not fully traced; the implementation should check `/api/providers` or the connections payload before adding a new surface.
