# Agentic recovery streak (#1466)

## Why

A flaky free route is listed again after one good tool test. The acceptance check then catches it failing the next hour.

Evidence from #1466 (12-05 06:24 to 12-07 18:38):

- `particle-ai/particle-1:free` failed the hourly acceptance tool check in 4 of 30 runs.
- Its screen passes were 32 of 51 on OpenRouter (63%) and 31 of 43 on kilocode (72%).
- The OpenRouter screen sequence was `P T P P P T P T T`. The kilocode sequence was `T P T T P T P T T T T`. `P` is a pass and `T` is a timeout.

A route that passes 63% of the time is listed after nearly every pass, and the next failure follows soon after.

Two defects keep this going.

1. The gate treats one pass as full recovery. `agentic_capability()` returns `qualified` for any fresh pass, whatever failed before it.
2. A screen timeout sometimes leaves the old pass in place. The live OpenRouter entry still carries `agentic_ok: true` from the 06:38 pass although its 18:38 screen timed out. The kilocode twin lost its proof at 18:37. The cause is where in the three-turn probe the timeout lands (see `design.md`). The route that kept its proof stayed listed through a failure.

The acceptance check also writes only a rescreen hint when a listed route fails every attempt. The failure never reaches the health entry, so the gate cannot see it.

## What Changes

- Record a recovery streak on the health entry. A counted failure of the screen's tool test, or of acceptance's independent check, starts recovery with 0 passes. Each later pass of the screen's tool test adds one.
- A FREE or UNKNOWN route in recovery is not listed until it has 2 consecutive passes since the failure. The gate returns the new reason `agentic_recovering`. A route with no recorded failure still needs one pass, as today.
- Only the screen's three-turn tool test moves the streak. Gateway traffic, single-call chat probes and session evidence never count. Rate limits, auth, payment, not-found, gone, catalog-stale and identity-mismatch results neither count nor reset.
- A timeout during the tool test counts as a failure even when the existing rule keeps the older proof. The proof is kept. The route is still not listed.
- A failed acceptance independent check records an agentic failure for that exact route, in addition to the rescreen hint. It makes no provider call.
- The identify screen treats a recovering route as a candidate, so `skipped_fresh` and alias skips do not starve it. Caps, consent, negative state and cooldowns are unchanged. There is no new probe kind.
- `verdict eligibility --json` shows the recovering reason and the streak (passes so far, passes needed, failure time and source). Acceptance detail lists the failures it recorded.
- Entries written before this change keep their listing. See `design.md` for the rule.

## Capabilities

### Modified Capabilities

- `shared-qualification`: a counted agentic failure starts a recovery streak, only the screen's tool test advances it, acceptance records its failures, and old entries keep their listing.
- `route-selection`: a recovering FREE or UNKNOWN route is not eligible until two consecutive passes, with the reason `agentic_recovering` and a visible streak.
- `identify-screen-full-coverage`: the screen re-tests a recovering route instead of skipping it as fresh.

## Impact

- Code: `verdict/orchestration/health_cache.py`, `verdict/orchestration/eligibility.py`, `verdict/identify.py`, `verdict/acceptance.py`, `verdict/discovery_funnel.py`, `docs/CONFIGURATION.md`.
- Specs: `shared-qualification`, `route-selection` and `identify-screen-full-coverage` gain ADDED requirements.
- Open change `contested-proof-rescreen` says acceptance writes no health entry. This change narrows that. See `design.md` D6.
- A recovering route needs two screen runs after its failure, so at least one 6-hour screen interval. A route that passes about 63% of the time is listed less often.
- No new probe kind, consent flag, service or timer. The change reuses the screen's existing budget.

## Evidence boundary

The numbers above come from #1466 and from a read-only look at `~/.verdict/health-cache.json` and `screen-record.json`. This change adds no provider call, probe kind or consent. The two-pass count and the counted categories are a judgement from that sample. The live checks in `tasks.md` confirm them on installed main.

## Acceptance criteria

- After a counted failure, one passing screen tool test leaves a FREE or UNKNOWN route unlisted with reason `agentic_recovering`. A second consecutive pass lists it (test).
- A turn-1 screen timeout keeps the older proof and still starts recovery (test).
- Rate-limit, auth, payment, permission, not-found, gone, catalog-stale and model-mismatch results neither count nor reset the streak (test).
- Gateway traffic, single-call probes and session evidence never change the streak (test).
- A recovering route with a fresh pass, or with a fresh sibling pass, is probed by the screen. Negative state, backoff, caps and the no-tools skip still apply (test).
- A listed route that fails every acceptance independent-check attempt becomes recovering with source `acceptance_independent_check`. Its proof fields do not change, an account-level outcome records nothing, and a cache error does not fail the run (test).
- Entries saved before this change keep their listing, and old failed entries need two passes (test).
- On installed main, a recovering route shows its streak in `verdict eligibility --json` and is listed again after two screen passes (post-merge).
