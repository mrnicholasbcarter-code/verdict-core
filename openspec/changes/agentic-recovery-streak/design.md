# Agentic recovery streak design (#1466)

## Context

Line numbers are at `60d4eab7`. They go stale. Function names are the stable anchor.

### How a route gets listed

- `verdict/acceptance.py:505 free_eligible()` lists a route when `capacity_class == "free"`, it reached `TASK_ELIGIBLE` or `SELECTED`, and `supports_tools is True`.
- The agentic gate in `verdict/orchestration/eligibility.py` (comment block at 1126, reasons through 1210) applies to FREE and UNKNOWN routes. It calls `agentic_capability()` (`verdict/orchestration/health_cache.py:490`).
- `agentic_capability()` returns `qualified` when the passing flag is set and the proof age is within its TTL. A probe proof lives 24 hours (`AGENTIC_PROBE_TTL_SECONDS`, health_cache.py:119). Session evidence lives 7 days (`VERDICT_AGENTIC_CAPABILITY_TTL_S`). Session evidence is used whenever `session_agentic_at` is set.
- When `qualified` is false the gate returns one reason: `no_agentic_probe`, `agentic_probe_stale`, or `session_capability_expired_or_revoked`. A FREE route with no entry, or with a failed probe older than 24 hours, may still pass through the discovery registry fallback `verdict/discovery/registry.py:223 tool_ok_proof`.
- The liveness stage (`_health_status`, eligibility.py:778) runs before the agentic gate (eligibility.py:942-944). A route in liveness backoff never reaches the agentic reason. `agentic_recovering` therefore shows as a reason only once the route is healthy.
- `eligibility.py:917` copies the `agentic_capability()` dict onto each assessment. `contracts.py:458` emits it in `verdict eligibility --json`. New keys on that dict reach the JSON with no new plumbing.

### Who writes agentic proof

- The identify screen. `verdict/prove_at_rest.py:1806 screen_route()` takes `observed = self.clock()` at its start, runs the probe, and `_record_agentic()` (1897) calls `HealthCache.record()` (health_cache.py:1569) with that start time as `observed_at`.
- The prove-at-rest agentic phase. It calls the same `_record_agentic()` (about 1560). It does not pass `observed_at`, so `record()` stamps the finish time. It re-probes a route only after 24 hours (`_needs_agentic`).
- Both run the same three-turn probe (`AGENTIC_TURNS = 3`, prove_at_rest.py:298): read a file, edit a file, then a third turn. `score_agentic_probe` needs all three exchanges ok and the expected file content.
- Session evidence. `HealthCache.record_agentic_evidence()` (1525) is called from prove_at_rest.py (about 3009) and from `verdict/orchestration/review.py` (about 918) on a real review pass. It sets `agentic_ok` and `session_agentic_ok` together.
- Nothing else writes agentic proof. Gateway traffic (`record_passive_traffic`, 1830) and `record_liveness()` (1768) carry the agentic fields over unchanged. A single-call probe passing on a route that already has `agentic_ok` carries the old proof forward (health_cache.py:1604).

### Acceptance's independent check

`verdict/acceptance_toolcheck.py:254 measure()` runs a different, two-turn test: read `notes.txt`, then write the uppercased text to `out.txt`. Its docstring says it deliberately does not reuse the prober. It returns `pass`, `fail` or `account`. Statuses 401, 402, 403 and 429 are `account`. The `fail` result carries a detail string such as `turn1: omniroute_cache_hit`. `failed_all_listed` holds listed routes whose outcome was `fail` after the retry from `acceptance-listed-route-retry`.

`verdict/acceptance.py:646-656` takes `failed_all_listed` and calls `HealthCache.request_rescreen()` (health_cache.py:1504). It writes nothing else. `tests/test_acceptance_red_fixes.py:551` pins that: it asserts `cache.entry(route) is None`.

### What the screen skips

`verdict/identify.py screen_models()` reads `requested = cache.rescreen_requests()` (434). In `decide()`:

- Alias skip (629): a route whose family was already handled is skipped, unless the route is in `requested`.
- `skipped_negative`: the route's lookup state is negative.
- `skipped_fresh` (641-653): `route_id not in requested`, and `agentic_capability(...)["qualified"]` is true for the route or any sibling in its family, and the admission passport is fresh (`_passport_stale_for_screen`, 354).
- `skipped_no_tools` (826-834): the catalog row does not declare tools, unless the route is in `requested`.
- `HealthCache.complete_rescreen()` (1516) consumes the hint after the first turn is sent.

The installed unit runs `verdict identify --screen --allow-live-probe --capacity free,subscription ...` every six hours (`identify-screen-full-coverage`). The capacity filter drops UNKNOWN routes before `decide()` runs, so UNKNOWN routes are never screened today. Each run probes a route once. Two limits cut runs short: a provider rate-limit stop, which has ended every screen run since 12-05 for at least one provider (OpenRouter twice in 23 runs), and the 3000 s wall budget.

### Why a screen timeout clears the proof on one route and not the other

This is the second defect in #1466. I checked it in code and by running it.

`_record_agentic()` builds the `ProbeResult` with `chat_ok=exchanges[0].ok` (prove_at_rest.py:1937), `tool_ok=passed`, `agentic_ok=passed` and `category=category_for(last exchange)`. In `HealthCache.record()` the old pass is kept (`preserve_agentic`, health_cache.py:1612) only when all of these hold:

- the previous entry has `agentic_ok` and an older `agentic_checked_at`;
- `not result.chat_ok and not result.tool_ok`;
- the category is timeout, upstream, rate-limited, authentication, payment or permission.

`chat_ok` is the first turn. So:

- Timeout on turn 1: no answer at all. The old pass and its timestamp are kept. Only `last_failure_at` moves.
- Timeout on turn 2 or 3: turn 1 answered. Nothing is preserved. `agentic_ok` becomes false and `agentic_checked_at` becomes the failure time. The proof is gone.

Run against a temp cache, with a pass at 06:38 and a timeout at 18:38:

| Timeout on | `agentic_ok` after | `agentic_checked_at` after |
| --- | --- | --- |
| turn 1 (`chat_ok=False`) | `True` | 06:38 (kept) |
| turn 2 or 3 (`chat_ok=True`) | `False` | 18:38 (failure time) |

The live `~/.verdict/health-cache.json` matches. `openrouter/particle-ai/particle-1:free` has `agentic_ok: true`, `agentic_checked_at` 06:38:37Z and `last_failure_at` 18:38:14Z. The kilocode twin has `agentic_ok: false`, `agentic_checked_at` and `last_failure_at` both 18:37:28Z. The OpenRouter screen timed out before turn 1 answered. The kilocode screen timed out after it. The screen record logs both as `timeout`. The twin's later `checked_at` values come from `omniroute_traffic` liveness and do not touch the proof.

The kept proof is deliberate: `shared-qualification` says "Availability failure preserves only prior exact-route capability". This change keeps that rule and lets the streak carry the failure.

An answered tool failure is a third case. The prober stores category `agentic_fail` (not `ok`) when the model answers but does not call the tool. That also revokes the proof today.

### Session evidence against the probe proof

`agentic_capability()` prefers session evidence once `session_agentic_at` is set. I ran a session failure followed by probe passes. The route stayed unqualified with source `session_evidence` two, nine and ten days later. A probe pass writes `agentic_ok` but not `session_agentic_ok`. No live entry has session evidence today. I leave this alone (D7) and list it as a risk.

### Live numbers for migration

`~/.verdict/health-cache.json` has 164 routes with `agentic_ok` true and 400 with a recorded agentic failure (`agentic_checked_at` set, `agentic_ok` false). By stored category:

- counted (127): `ok` 41, `http_error` 39, `timeout` 22, `upstream` 17, `agentic_fail` 7, `malformed_response` 1;
- ignored (273): `catalog_stale` 168, `payment_required` 65, `not_found` 13, `permission` 8, `authentication` 8, `model_mismatch` 7, `gone` 4.

324 of the 400 were last written by the agentic probe and 76 by a single-call probe.

## Goals / Non-Goals

Goals:

- A FREE or UNKNOWN route that has failed is not listed until it passes the agentic tool test twice in a row.
- A recorded failure is visible to the gate even when the old proof is kept.
- The screen re-tests a recovering route, inside its existing budget.
- Every reader shows a waiting route as not proven, with the reason.
- Operators can see why a route is waiting, and acceptance cannot hide a weak prober.

Non-goals:

- No success-rate windows. No counting of gateway traffic.
- No new probe kind, consent flag, service or timer.
- SUBSCRIPTION and METERED routes are not affected anywhere (controller's call). The recovery flag is stored data and may sit on any entry. Only FREE and UNKNOWN routes act on it, through one helper (D4). A SUBSCRIPTION or METERED route is never re-screened, never shown as recovering, never refused and never spends quota because of this change.
- No change to liveness TTLs, cooldown or backoff.
- No change to how session evidence is scored or expires.
- No fix for the session-failure dead end.
- The 5,889 never-cleared rescreen hints in the health cache are a separate issue.

## Decisions

### D1. The recovery state lives in `agentic_capability()`

Add four optional fields to `HealthEntry`: `agentic_recovering: bool | None`, `agentic_pass_streak: int`, `agentic_failure_at: datetime | None` and `agentic_failure_source: str | None`. Add the constant `AGENTIC_RECOVERY_PASSES = 2`. `False` serialises as an explicit `false`. `None` exists only at the file boundary (controller's call): `from_dict` reads an absent key as legacy and runs the D8 rule once. In memory the field is a `bool` that defaults to `False`, so an entry a writer builds is explicitly not recovering until a counted failure sets it. A session failure on a route with no entry therefore builds a not-recovering entry, and a save and reload leaves it that way.

`agentic_capability(entry, now, capacity_class)` takes the route's capacity class as a required argument (controller's call). It calls `agentic_recovery_applies(entry, capacity_class)`. When that is true it sets `qualified` false and adds `recovering: true`, `pass_streak`, `passes_needed`, `failure_at` and `failure_source`. When it is false the dict keeps today's keys exactly, with no `recovering` key. So a recovering SUBSCRIPTION or METERED entry returns the same `qualified` and the same output as before this change. Every caller passes a capacity: the gate, `eligibility.py:917` (the assessment copy), the screen, `identify_pools`, `discovery_funnel`, the prove-at-rest stats and warm pool, `verified_models` and `harness_prime_compat`.

Rejected: check the streak only inside the gate. Other readers of `qualified` would then disagree with the gate (D4 lists them). One function keeps them consistent.

### D2. What counts as a failure (controller's call, replaces the first draft)

Every agentic-probe failure counts and resets the streak. The first draft listed counted categories. That list missed `agentic_fail` and `http_error`, so an answered tool failure would not have started recovery. The rule is now inverted, so an unknown or future category counts.

Counted: `agentic_fail`, `ok` (an answered failure), `timeout` (turn 1 included), `upstream`, `http_error`, `malformed_response`, and any category not on the ignore list.

Ignored, neither counted nor resetting, because they are not the model's tool behaviour: `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale` and `model_mismatch`. The existing cooldowns and TTLs handle them. A billing revocation (`billing_402_metered`) also falls here.

Pass: an agentic probe result with `agentic_ok` true, from the screen or the prove-at-rest agentic phase. Both count: the operator's line was the tool test against gateway traffic, not the screen against the prover. Gateway traffic and single-call probes never count.

Rejected: a counted-category allow-list. It fails open on any category it does not name.

Rejected: count passes from acceptance's two-turn check. It is a different test that never writes proof. Acceptance contributes failures only (D6).

### D3. State transitions in `HealthCache.record()` (controller's call)

Only an agentic-probe result, or `record_agentic_failure` (D6), may change the four fields. Liveness, passive traffic, passive failure, a single-call result, a billing revocation and `record_agentic_evidence()` carry them over unchanged. They never clear them and never set them.

| Event | Not recovering | Recovering, streak `n` |
| --- | --- | --- |
| Counted failure | recovering, streak 0, `failure_at` = probe start, source `agentic_probe` | streak 0, `failure_at = max(stored, new)`, source of the later failure |
| Pass that started after `failure_at` | stays not recovering | `n + 1`. At 2: set `agentic_recovering` false, set the streak to 0 and clear `failure_at` and `failure_source`. |
| Pass that started at or before `failure_at` | no change | no change (tie goes to the failure) |
| Ignored failure | no change | no change |

A counted failure sets the recovery fields even when `preserve_agentic` keeps the old `agentic_ok` and timestamp. The proof is kept and the route is still unlisted.

`failure_at` only moves forward: a new failure sets it to `max(stored, new)`. Controller's call: the source of the latest failure wins, so an acceptance failure followed by a later probe failure becomes `agentic_probe`, and the reverse becomes `acceptance_independent_check`. On equal times the stored source is kept. Ties go to the failure everywhere, including the stale-failure rule in D6.

The probe start time is the ordering key (controller's call). On the screen path it is `observed_at`, which `screen_route` already takes at the start of the probe (prove_at_rest.py:1813). On the prove-at-rest path `observed_at` is not passed and the finish time is stamped. The builder passes the start time there too. Without it a slow probe that began before a failure could finish after it and count.

The streak spans runs with no time bound. Pass 2 is a fresh pass, so the 24-hour TTL still applies to the last pass.

### D4. One helper, the gate reason and every reader (controller's call)

Recovery is stored data. One helper in `health_cache.py` decides whether it acts: `agentic_recovery_applies(entry, capacity_class)` is true only when the entry is recovering and the route's capacity class is FREE or UNKNOWN (the agentic gate's own scope). `agentic_capability()` calls it (D1), so `qualified`, the eligibility output and the readers that use `agentic_capability()` follow it. A reader that does not call `agentic_capability()` calls the helper itself. No consumer tests `recovering` directly. A SUBSCRIPTION or METERED route never changes because of recovery, even when the flag is stored on its entry.

In `eligibility.py`, the first statement in the not-qualified branch is `if proof.get("recovering"): return "agentic_recovering"`. It runs before the fresh-failure check and the registry fallback, so the registry cannot list a recovering route. `explain.py` keeps `_MISSING_PROOF_REASONS` as it is, because a recovering route is not missing proof.

Other readers must show a recovering FREE or UNKNOWN route as not proven and not eligible, with the recovering reason (controller's call, F9). Each reader uses the helper:

- `verdict/orchestration/verified_models.py` (about 1579-1585);
- `verdict/identify_pools.py` `_proof_routes` (about 67-90) and the pools that feed the identify report (spec `identify-maintenance`);
- `verdict/discovery_funnel.py` (about 349): drop reason `agentic_recovering`;
- `verdict/prove_at_rest.py` stats (about 3178) and the warm-pool order (about 711);
- `verdict/harness_prime_compat.py` (about 326).

Each reader needs a capacity. `eligibility.py`, `verified_models.py` (`_capacity_for_row`), the `identify` evidence (`route_capacities`) and the funnel already hold one. The builder adds it where a reader lacks it. The builder confirms each reader with a test, and fixes any that read `agentic_ok` directly. Tests cover one FREE, one UNKNOWN, one SUBSCRIPTION and one METERED route per reader that has a capacity.

Rejected: reuse `no_agentic_probe`. Operators could not tell a waiting route from an untested one.

### D5. Screen candidates and time to relist

In `identify.py decide()`, the recovering test reads the route's own entry (`cache.entry(route_id)`) and its capacity from `evidence.route_capacities`, through the D4 helper. A sibling's `agentic_capability()` call is made with the sibling's own capacity. It does not read a precomputed candidate set. A recovering FREE route is treated like a route in `requested` in the alias skip and in `skipped_fresh`, and a sibling's proof does not count for it.

Unchanged for a recovering route: `skipped_negative`, provider backoff, stopped providers, cooldowns, route, provider and pool caps, the shared lease, `skipped_no_tools` and consent. A route that no longer declares tools cannot be made usable by a probe.

SUBSCRIPTION routes (controller's call): the installed unit screens them (`--capacity free,subscription`). The helper is false for them, so a subscription alias is skipped as today and spends no extra quota, even when a counted failure left the flag on its entry.

A SUBSCRIPTION route whose only fresh sibling is a recovering FREE alias loses that cover (controller's call). The sibling's `qualified` is now false, so `skipped_fresh` no longer applies through it, and the SUBSCRIPTION route may be probed. This is correct: the FREE alias's tool test has failed, and the cover the subscription route took from it was the same backend model's pass. Its own proof, or a probe of its own, now decides. It is a probe on a route the screen already screens (`--capacity free,subscription`), within the existing caps.

UNKNOWN routes (controller's call): the screen's `--capacity free,subscription` filter drops them before `decide()`. A recovering UNKNOWN route is not re-screened. It stays out exactly as a failed UNKNOWN route stays out today. Fixing that is outside this change. It gets a risk entry.

Time to relist: each screen run gives one probe, so two passes need two runs, about 12 hours when the screen sees the failure. A provider rate-limit stop or the 3000 s wall can skip a recovering route, so it can take longer. The screen report counts recovering routes that were not reached (`recovering_not_reached`), so an operator can see starvation. A test covers a stopped provider.

Controller's call: a recovering route gets no ordering priority. Controller's call: leave the prove-at-rest 24-hour agentic interval alone.

Rejected: a dedicated recovery probe. No new probe kind or consent.

### D6. Acceptance records the failure (controller's call)

Add `HealthCache.record_agentic_failure(routes, *, at, source)`. It sets recovering, streak 0, `failure_at = at`, `failure_source = source` on each route. It does not touch `agentic_ok`, `agentic_checked_at`, session fields, `last_failure_at` or health state. It ignores a stale `at`: one that is strictly older than `max(agentic_failure_at, agentic_checked_at)`. Ties go to the failure, so an equal time is recorded. It saves through `merge_and_save`, like `record_agentic_evidence`, so a concurrent writer is not overwritten.

If the route has no entry, it creates a minimal one. That entry has category `ok`, state unprobed and a `checked_at` of the epoch, which is older than any probe, so it cannot supersede an in-flight probe (prove_at_rest.py:1863-1870). The epoch can become `last_failure_at` on the next healthy `record()` (health_cache.py:1589-1593, 1738). That is harmless: the permit check compares the qualified time against `last_failure_at` and the epoch is older than any proof (about 2223-2228).

What acceptance records:

- Only model-behaviour failures on every attempt: a timeout, the tool not called, wrong tool output.
- Never a cache hit or fallback reply (`omniroute_cache_hit` and the other markers in `omniroute-evidence-safety`), never an HTTP 400 or 422 (a request or route error), never a 404, never a 5xx or a connection error (a gateway error), and never an `account` outcome. The builder gives `ToolCheck` a failure class and a table of statuses: `model` (a timeout, the tool not called, wrong tool output), `cache` (an untrusted reply), `request` (400, 404, 422 and other 4xx that are not account-level) and `gateway` (5xx and connection errors). Only `model` is recorded. Acceptance does not parse detail strings.
- The failure time is the start of the final failing attempt. Acceptance reads the clock before the attempt.

Mass-failure guard: the run samples at most 8 listed routes (`LISTED_SAMPLE = 8`, acceptance_toolcheck.py:34). If more than 2 of the measured sampled routes fail in one run, acceptance records none and reports `quality["recording_suppressed"] = "gateway_suspect"`. The numerator counts every `fail` outcome, whatever its class, so a partial gateway outage suppresses recording even when each failure is a gateway error. The denominator is the measured routes, so `account` outcomes are excluded. With 8 routes, 25% is 2, so the rule is always "more than 2". One bad gateway minute must not push a whole listing into recovery. The rescreen hint is still queued.

The record call has its own `try`, separate from the rescreen request. On success `quality["agentic_failure_recorded"]` lists the routes. A cache error sets `quality["agentic_failure_recorded_error"]` and never fails the run.

This narrows `contested-proof-rescreen`, which says acceptance writes no health entry. That change was built and merged in #1262. Only its post-merge task 4.5 is open. Controller's call: it archives first, because 4.5 is an independent live check. This change then adds a MODIFIED delta for its requirement "Acceptance queues rescreen hints for failing listed routes". The archive order is a blocking task: `contested-proof-rescreen` is archived before this change. I simulated the reverse order in a scratch copy. OpenSpec aborts with "MODIFIED and RENAMED operations require an existing spec" and changes no file. Strict validate prints an info line for that reason. It is expected until the other change archives. `tests/test_acceptance_red_fixes.py:551` is updated by the builder.

The `omniroute-evidence-safety` requirement "A cached or emergency-fallback probe reply SHALL NOT count as proof" gets a MODIFIED delta. Its acceptance scenario ends the check as a `fail` with detail `omniroute_cache_hit`. That `fail` must not be recorded as an agentic failure, because the reply was not the model's.

Rejected: write `agentic_ok = False` with `agentic_checked_at`. Acceptance's test differs from the probe, and the write would arm the 24-hour fresh-failure block as if the prober had failed.

### D7. Session evidence stays as it is

A session failure does not start recovery. A session pass does not count and does not clear recovery. `record_agentic_evidence()` never writes the four fields. Recovery is applied after `agentic_capability()` picks its source, so a session pass cannot bypass a recovering route.

Why leave it: session evidence is a real-work signal on other tasks, and `eligibility.py` already scores it (`recent_false_claim`, `session_evidence_insufficient`). A session failure already revokes the route. Counting it would add a second flaky signal to a streak that measures the probe.

Rejected: let a session pass clear recovery. `review.py` mints a session pass on a real review pass. One lucky session would undo the streak that #1466 asks for.

### D8. Classify old entries once, at load (controller's call, replaces the first draft)

An entry read from a file with no `agentic_recovering` key is classified once, when it is loaded, from its stored `category`. The rule stores the flag on any entry, whatever its capacity. It acts only on FREE and UNKNOWN routes (D4):

| Existing entry | Result |
| --- | --- |
| `agentic_ok` true | not recovering. Stays listed. |
| `agentic_ok` false, `agentic_checked_at` set, category counted (D2) | recovering, 0 passes, `failure_at = agentic_checked_at`, source `legacy_agentic_failure` |
| `agentic_ok` false, `agentic_checked_at` set, category ignored | not recovering. One pass lists it, as today. |
| no `agentic_checked_at` | not recovering. The first pass qualifies. |

The result is stored explicitly on the next save. After that no other writer changes it (D3), so a later single-call pass, a billing revocation or session evidence cannot clear or set it. The first draft derived the state on every read and could flip it when a later write changed the stored category.

Live effect (12-08). I joined the cache with `verdict eligibility --json` (`capacity_class`). Of 164 routes with `agentic_ok` true, none changes. Of 400 failed routes, 127 get the flag at load and 273 do not. The 273 are mostly `catalog_stale` and `payment_required`, which are not model failures. By capacity, the 127 are: FREE 23 and UNKNOWN 13, which is 36 routes the change affects; SUBSCRIPTION 14 and METERED 3, which are stored but inert; and 74 entries that have no verdict in today's eligibility scope. Those 74 are inert too, unless a verdict later classifies them FREE or UNKNOWN. All 400 were already unlisted by the fresh-failure block or the 24-hour TTL, so no listing changes at install.

The 76 failed entries last written by a single-call probe have a category that may not come from the tool test. Controller's call: classify them by category as well, because the stored data cannot tell them apart and failing closed matches D2.

Unknown-key forward compatibility (controller's call): `HealthEntry` keeps keys it does not know on a round trip (`from_dict` stores them, `to_dict` writes them back). `HealthEntry` is frozen, and a frozen dataclass hashes its fields, so a plain dict or a `MappingProxyType` would make the entry unhashable. Controller's call: store the kept keys as a tuple of key and value pairs, which hashes and compares by value, and `replace()` carries it. (`field(hash=False)` would also work, but it would leave the keys out of the entry's identity.) The key survives every writer that rebuilds an entry, not only load and save: `record`, `record_liveness`, `record_passive_traffic`, `record_passive_failure`, `record_agentic_evidence`, `record_agentic_failure` and `merge_and_save`. Today an older writer would drop the four new fields on its next save.

The acceptance detail requirements live in a new capability, `acceptance-independent-check` (controller's call). Evidence: `grep` finds no archived spec that owns acceptance, and the only spec for the retry (`acceptance-listed-route-retry`) belongs to an unarchived change with open post-merge tasks, so a delta against it could collide when that change archives. `route-selection` keeps only the eligibility-output requirements.

### D9. Acceptance bias is a named trade-off (operator confirmed 2026-12-08)

The operator chose that acceptance failures count toward recovery, and confirmed it on 2026-12-08 with the guard and the two counts below. That makes acceptance's precision partly self-fulfilling: a route that fails the check leaves the listing, so the next hour's precision improves without the prober getting better. Controller's call, to keep the measure honest:

- Precision stays computed on the listing as sampled, before any write.
- `caught_by_acceptance` is the number of listed routes, in this run's sample, that acceptance failed while their probe proof was still qualified and not recovering at sampling time. It shows how often acceptance finds a miss the prober made, inside the 8-route sample. It does not show the prober's miss rate: acceptance samples at most 8 routes per run, and a route that is already held is not sampled again.
- `held_by_acceptance` is computed from the health cache: the recovering FREE and UNKNOWN routes whose `agentic_failure_source` is `acceptance_independent_check` and that have no later probe failure. The latest failure's source wins (D3), so a later probe failure moves the route to `agentic_probe` and out of this count. These are routes held by acceptance's failure. They may have a probe pass newer than the failure and be one pass short, so the prober alone would list them only if it counted one pass. It shows how much of the listing's recall acceptance is removing. A trend of both is kept next to the existing acceptance trend. The prober-only view of precision counts held routes as listed failures.
- Read together, a rising `caught_by_acceptance` with a steady `held_by_acceptance` means the prober is missing routes. A rising `held_by_acceptance` alone means acceptance is hiding them.

Rejected: leave acceptance failures out of recovery. That discards the one signal that catches a route the prober passed and the model then failed.

## Risks / Trade-offs

- A recovering route that is never screened stays blocked. There is no timeout on recovery. A stopped provider, a rate-limit stop or the wall budget can delay it. `recovering_not_reached` makes that visible.
- A recovering UNKNOWN route is never re-screened, so it stays out. That equals today's behaviour for a failed UNKNOWN route.
- Capacity scope: a SUBSCRIPTION or METERED entry can carry the flag, and it has no effect on it. If a later reader forgets the helper, it would act on the flag. A test per reader guards that.
- Fewer routes are listed, and recall falls. The proposal estimates about 6 fewer free routes. Lower recall means more work goes to the subscription tier. This weighs against ETHOS' accepted work per paid dollar, and is weighed against the wasted free dispatches the change avoids.
- Two passes cost at least one six-hour screen interval, about 12 hours in practice.
- Every cache writer must run the new code. A writer on the old code drops the fields on its next save (the unknown-key rule only helps once it ships), and a dropped key makes the entry read as legacy on the next load, which classifies it again. `~/.local/bin/verdict` runs `/home/nick/dev/verdict-core/.venv/bin/python`, the operator's development checkout. It is not a checkout of main: today it sits on branch `operator/workflow-docs`. The services run installed main (`~/.local/share/verdict/installed-main`). The operator's checkout must be on main or contain the merge. A post-merge task checks both by source revision.
- A downgrade loses recovery and lists a route on one pass again.
- A session failure is a dead end that no probe can repair. This is old behaviour and needs its own issue.
- Acceptance's two-turn check can fail for reasons that are not the model's. D6 filters cache, gateway and account results and caps a mass failure. A residual model-side flake still counts. That is intended.
- The `contested-proof-rescreen` and `omniroute-evidence-safety` MODIFIED deltas depend on archive order (D6).

## Security / trust implications

The change only narrows what is listed. It adds no probe, credential, consent or network call. Acceptance writes a local health-cache record from a result it already has, and only after a real uncached reply. An unlisted route cannot be reached through the registry fallback, and session evidence cannot lift recovery. A route's own answers cannot raise its streak by any path except the agentic tool test, which already needs the exact served route and a verified file effect.

## Routing / context / memory implications

Selection stays in `EligibilityLadder`: the new reason is one more gate result. Warm-pool order, the discovery funnel and the other readers in D4 follow `qualified`. The screen spends its existing budget and ordering. There is no change to context packing, memory or reviewer routing.

## Migration / rollback

1. Land the code and tests. Old entries are classified once at load (D8). No data rewrite.
2. Update every cache writer: reinstall installed main and update the main checkout whose `.venv` backs `~/.local/bin/verdict`.
3. The first screen after install writes explicit state on each route it probes.
4. Check on installed main (the post-merge tasks).

Rollback is a revert. After the unknown-key rule ships, a rollback to a version with it keeps the fields. A version without it drops them.

## ADR impact

Applies [ADR-014](../../../docs/adr/ADR-014-tool-and-structured-output-qualification.md) (tool qualification needs a verified effect) and [ADR-012](../../../docs/adr/ADR-012-consented-budgeted-probes.md) (probes stay consented and budgeted: no new probe). No new ADR is required. The governing route-selection contract is unchanged except for the added reason.

## Approval

The operator approved this design on 2026-12-08 (PR #1469), including D6 and D9: acceptance failures count toward recovery, with the mass-failure guard and the `caught_by_acceptance` and `held_by_acceptance` counts.
