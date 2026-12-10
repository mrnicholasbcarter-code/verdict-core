# Agentic recovery streak (#1466)

## Why

A flaky free route is listed again after one good tool test. The acceptance check then catches it failing the next hour.

Evidence from #1466 (12-05 06:24 to 12-07 18:38):

- `particle-ai/particle-1:free` failed the hourly acceptance tool check in 4 of 30 runs.
- Its screen passes were 32 of 51 on OpenRouter (63%) and 31 of 43 on kilocode (72%).
- The OpenRouter screen sequence was `P T P P P T P T T`. The kilocode sequence was `T P T T P T P T T T T`. `P` is a pass and `T` is a timeout.

A route that passes 63% of the time is listed after nearly every pass, and the next failure follows soon after.

This serves the [ETHOS](../../../ETHOS.md) mission: accepted work per paid dollar. A free route that fails its tool test wastes a dispatch, and a retry or fallback to a paid route costs real quota. Listing fewer flaky free routes means fewer failed free dispatches. The cost is lower recall, so more work goes to the subscription tier. Design D9 names that trade-off.

Two defects keep this going.

1. The gate treats one pass as full recovery. `agentic_capability()` returns `qualified` for any fresh pass, whatever failed before it.
2. A screen timeout sometimes leaves the old pass in place. The live OpenRouter entry still carries `agentic_ok: true` from the 06:38 pass although its 18:38 screen timed out. The kilocode twin lost its proof at 18:37. The cause is where in the three-turn probe the timeout lands (see `design.md`). The route that kept its proof stayed listed through a failure.

The acceptance check also writes only a rescreen hint when a listed route fails every attempt. The failure never reaches the health entry, so the gate cannot see it.

## What Changes

- Record a recovery streak on the health entry. A counted failure of the agentic tool test starts recovery with 0 passes. Each later pass of that test adds one. The test is the three-turn probe, run by the identify screen or by the prove-at-rest agentic phase (both go through `_record_agentic`).
- Every agentic-probe failure counts and resets the streak, except an explicit ignore list of causes that are not the model's tool behaviour: rate limits, auth, payment and other billing or account results, not-found, gone, catalog-stale, identity or model mismatch. An unknown category counts (fail closed).
- A FREE or UNKNOWN route in recovery is not listed until it has 2 consecutive passes since the failure. The gate returns the new reason `agentic_recovering`. A route with no recorded failure still needs one pass, as today.
- A pass counts only if its probe started after the latest recorded failure. A tie goes to the failure.
- Gateway traffic, single-call chat probes and session evidence never move the streak.
- A timeout during the tool test counts as a failure even when the existing rule keeps the older proof. The proof is kept. The route is still not listed.
- A failed acceptance independent check records an agentic failure for that exact route, in addition to the rescreen hint. It records only model-behaviour failures on every attempt (a timeout, the tool not called, wrong tool output), and it records nothing when more than 2 of its 8 sampled routes fail in one run (a gateway guard). It makes no provider call.
- The identify screen treats a recovering route as a candidate, so `skipped_fresh` and alias skips do not starve it. Caps, consent, negative state and cooldowns are unchanged. There is no new probe kind.
- One helper decides whether recovery acts: only FREE and UNKNOWN routes are affected. A SUBSCRIPTION or METERED route is never re-screened, never shown as recovering, never refused and never spends quota because of this change.
- Every reader of agentic proof shows a recovering FREE or UNKNOWN route as not proven and not eligible, with the recovering reason, through that helper: eligibility, the discovery funnel, the verified-model list, the identify pools, the identify report, the prove-at-rest stats and warm pool, and the harness compat view.
- `verdict eligibility --json` shows the streak (passes so far, passes needed, failure time and source). Acceptance detail lists the failures it recorded, a `caught_by_acceptance` count and a `held_by_acceptance` count.
- The health cache keeps keys it does not know on a round trip, so an older writer no longer drops the new fields.
- Entries written before this change are classified once, at load, from their stored category. See `design.md` D8.

## Capabilities

### Modified Capabilities

- `shared-qualification`: a counted agentic failure starts a recovery streak, the agentic tool test advances it, acceptance records its failures, old entries are classified once, and unknown cache keys survive a round trip.
- `route-selection`: a recovering FREE or UNKNOWN route is not eligible until two consecutive passes, with the reason `agentic_recovering` and a visible streak. SUBSCRIPTION and METERED routes are not affected.
- `identify-screen-full-coverage`: the screen re-tests a recovering route instead of skipping it as fresh.
- `identify-maintenance`: the passive report and the route pools show a recovering route as not proven.
- `omniroute-evidence-safety`: acceptance records a failure only after a real, uncached model reply.
- `contested-proof-rescreen`: acceptance still queues the rescreen hint and now also records the failure, within the same exclusions. This is a MODIFIED delta that applies after that change is archived, which is a blocking task (design D6).

### New Capabilities

- `acceptance-independent-check`: the acceptance detail reports the failures it recorded, `caught_by_acceptance` and `held_by_acceptance`. No archived spec owns acceptance, and the capability of the open change `acceptance-listed-route-retry` is not archived, so adding to it could collide when it archives. A new capability avoids that.

## Impact

- Code: `verdict/orchestration/health_cache.py`, `verdict/orchestration/eligibility.py`, `verdict/identify.py`, `verdict/identify_pools.py`, `verdict/acceptance.py`, `verdict/acceptance_toolcheck.py`, `verdict/discovery_funnel.py`, `verdict/orchestration/verified_models.py`, `verdict/prove_at_rest.py`, `verdict/harness_prime_compat.py`, `docs/CONFIGURATION.md`.
- A recovering route needs two probe runs after its failure. The screen runs every 6 hours, so the expected time to relist is about 12 hours when the screen sees the failure, and longer under rate-limit stops or the 3000 s wall budget (design D5).
- Estimated effect on the listing. I replayed the screen record (`~/.verdict/screen-record.json`, 12-01 to 12-08) over the live health cache with the ignore list and the two-pass rule. Of 39 routes whose proof is fresh, 9 would be recovering, 6 of them free. Of 14 fresh free routes that is 6. The free list would drop by about 6, from the 15-19 that acceptance listed on 12-07 to about 9-13. This is an estimate from one week of screen history and ignores acceptance failures. It is not a measurement. The post-merge tasks measure it.
- Acceptance's "0 FREE tool-capable routes eligible" failure stays out of reach. About 8 or more free routes remain listed in the replay, and a route that never failed is not affected.
- Old entries (live cache, 12-08, joined with `verdict eligibility --json` for capacity): 164 routes have `agentic_ok` true and stay listed. 400 carry a recorded agentic failure, and 127 of them get the flag at load (`ok` 41, `http_error` 39, `timeout` 22, `upstream` 17, `agentic_fail` 7, `malformed_response` 1). The change affects 36 of those: FREE 23 and UNKNOWN 13. The flag is stored but inert on 17 (SUBSCRIPTION 14, METERED 3) and on 74 entries with no verdict in today's eligibility scope. The other 273 failed entries have an ignored category (mostly `catalog_stale` and `payment_required`) and are not flagged. 76 of the 400 were last written by a single-call probe, so their category may not come from the tool test. Design D8 covers that.
- Open change `contested-proof-rescreen` was built and merged in #1262. Only its post-merge task 4.5 is open. This change MODIFIES its "acceptance writes nothing" requirement, so that change is archived first. This is a blocking task. See D6.
- No new probe kind, consent flag, service or timer. The change reuses the screen's existing budget.

## Evidence boundary

The numbers above come from #1466 and from a read-only look at `~/.verdict/health-cache.json` and `screen-record.json`. This change adds no provider call, probe kind or consent. The two-pass count and the ignore list are a judgement from that sample. The live checks in `tasks.md` confirm them on installed main.

The choice that acceptance failures count toward recovery is the operator's, confirmed on 2026-12-08. It is a named trade-off, because it makes acceptance's precision partly self-fulfilling (design D9). `caught_by_acceptance` shows how many listed routes acceptance failed that the prober had passed, inside its 8-route sample. `held_by_acceptance` shows how many routes are out of the listing only because of an acceptance failure. Neither is the prober's miss rate.

## Acceptance criteria

- After a counted failure, one passing probe leaves a FREE or UNKNOWN route unlisted with reason `agentic_recovering`. A second consecutive pass lists it (test).
- A turn-1 timeout keeps the older proof and still starts recovery (test).
- An answered tool failure (`agentic_fail`) starts recovery (test).
- Rate-limit, auth, payment, permission, not-found, gone, catalog-stale and model-mismatch results neither count nor reset the streak (test).
- A pass whose probe started before or at the latest failure does not count (test).
- Gateway traffic, single-call probes and session evidence never change the streak, and a billing revocation or single-call pass does not clear or set it (test).
- A recovering route with a fresh pass, or with a fresh sibling pass, is probed by the screen. Negative state, backoff, caps and the no-tools skip still apply (test).
- A listed route that fails every acceptance attempt on a real model reply (a timeout, the tool not called, wrong tool output) becomes recovering with source `acceptance_independent_check`. Its proof fields do not change. A cache hit, an HTTP 400, 404 or 422, a 5xx or a connection error records nothing, and more than 2 failures among the 8 sampled routes record nothing (test).
- A SUBSCRIPTION route and a METERED route with a stored recovery flag are not re-screened, not shown as recovering and not refused (test).
- A session failure on a route with no entry does not start recovery (test).
- Entries saved before this change keep their listing, and old failed entries are classified once from their stored category (test).
- Every reader of agentic proof shows a recovering route as not proven (test).
- On installed main, a recovering route shows its streak in `verdict eligibility --json` and is listed again after two probe passes (post-merge).
