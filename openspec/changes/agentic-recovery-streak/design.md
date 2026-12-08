# Agentic recovery streak design (#1466)

## Context

Line numbers are at `60d4eab7`. They go stale. Function names are the stable anchor.

### How a route gets listed

- `verdict/acceptance.py:505 free_eligible()` lists a route when `capacity_class == "free"`, it reached `TASK_ELIGIBLE` or `SELECTED`, and `supports_tools is True`.
- The agentic gate in `verdict/orchestration/eligibility.py` (comment block at 1126, reasons through 1210) applies to FREE and UNKNOWN routes. It calls `agentic_capability()` (`verdict/orchestration/health_cache.py:490`).
- `agentic_capability()` returns `qualified` when the passing flag is set and the proof age is within its TTL. A probe proof lives 24 hours (`AGENTIC_PROBE_TTL_SECONDS`, health_cache.py:119). Session evidence lives 7 days (`VERDICT_AGENTIC_CAPABILITY_TTL_S`). Session evidence is used whenever `session_agentic_at` is set, whatever its age.
- When `qualified` is false the gate returns one reason: `no_agentic_probe` (no proof, or a fresh probe failure), `agentic_probe_stale`, or `session_capability_expired_or_revoked`. A FREE route with no entry, or with a failed probe that is more than 24 hours old, may still pass through the discovery registry fallback `verdict/discovery/registry.py:223 tool_ok_proof`.
- `eligibility.py:917` copies the `agentic_capability()` dict onto each assessment. `contracts.py:458` emits it in `verdict eligibility --json`. New keys on that dict reach the JSON with no new plumbing.

### Who writes agentic proof

- The screen. `verdict/prove_at_rest.py:1806 screen_route()` runs the probe and `_record_agentic()` (1897) calls `HealthCache.record()` (health_cache.py:1569). The probe has three turns (`AGENTIC_TURNS = 3`, prove_at_rest.py:298): read a file, edit a file, then a third turn. `score_agentic_probe` needs all three exchanges ok and the expected file content. The prove-at-rest agentic phase uses the same function, but only re-probes a route after 24 hours (`_needs_agentic`).
- Session evidence. `HealthCache.record_agentic_evidence()` (1525) is called from prove_at_rest.py (about 3009) and from `verdict/orchestration/review.py` (about 918) on a real review pass. It sets `agentic_ok` and `session_agentic_ok` together.
- Nothing else writes agentic proof. Gateway traffic (`record_passive_traffic`, 1830) and `record_liveness()` (1768) carry the agentic fields over unchanged and never grant proof.

### Acceptance's independent check

`verdict/acceptance_toolcheck.py:254 measure()` runs a different, two-turn test: read `notes.txt`, then write the uppercased text to `out.txt`. Its docstring says it deliberately does not reuse the prober. It returns `pass`, `fail` or `account`. Statuses 401, 402, 403 and 429 are `account`, not `fail`. `failed_all_listed` (line 377) holds listed routes whose outcome was `fail` after the retry from `acceptance-listed-route-retry`.

`verdict/acceptance.py:646-656` takes `failed_all_listed` and calls `HealthCache.request_rescreen()` (health_cache.py:1504). It writes nothing else. A test pins that: `tests/test_acceptance_red_fixes.py` asserts `cache.entry(route) is None`.

### What the screen skips

`verdict/identify.py screen_models()` reads `requested = cache.rescreen_requests()` (434). In `decide()`:

- Alias skip (629): a route whose family was already handled is skipped, unless the route is in `requested`.
- `skipped_negative`: the route's lookup state is negative.
- `skipped_fresh` (636-650): `route_id not in requested`, and `agentic_capability(...)["qualified"]` is true for the route or any sibling in its family, and the admission passport is fresh (`_passport_stale_for_screen`, 354).
- `skipped_no_tools` (826-834): the catalog row does not declare tools, unless the route is in `requested`.
- `HealthCache.complete_rescreen()` (1516) consumes the hint after the first turn is sent.

The installed unit runs `verdict identify --screen --allow-live-probe --capacity free,subscription ...` every six hours (`identify-screen-full-coverage`). One probe per route per run means one pass per run.

### Why a screen timeout clears the proof on one route and not the other

This is the second defect in #1466. I checked it in code and by running it.

`_record_agentic()` builds the `ProbeResult` with `chat_ok=exchanges[0].ok` (prove_at_rest.py:1937), `tool_ok=passed`, `agentic_ok=passed` and `category=category_for(last exchange)`. In `HealthCache.record()` the old pass is kept (`preserve_agentic`, health_cache.py:1612) only when all of these hold:

- the previous entry has `agentic_ok` and an older `agentic_checked_at`;
- `not result.chat_ok and not result.tool_ok`;
- the category is timeout, upstream, rate-limited, authentication, payment or permission.

`chat_ok` is the first turn. So:

- Timeout on turn 1: no answer at all. `chat_ok` is false, the old pass and its timestamp are kept. Only `last_failure_at` moves.
- Timeout on turn 2 or 3: turn 1 answered. `chat_ok` is true, nothing is preserved. `agentic_ok` becomes false and `agentic_checked_at` becomes the failure time. The proof is gone.

Run against a temp cache, with a pass at 06:38 and a timeout at 18:38:

| Timeout on | `agentic_ok` after | `agentic_checked_at` after |
| --- | --- | --- |
| turn 1 (`chat_ok=False`) | `True` | 06:38 (kept) |
| turn 2 or 3 (`chat_ok=True`) | `False` | 18:38 (failure time) |

The live `~/.verdict/health-cache.json` matches this. `openrouter/particle-ai/particle-1:free` has `agentic_ok: true`, `agentic_checked_at` 06:38:37Z and `last_failure_at` 18:38:14Z. The kilocode twin has `agentic_ok: false`, `agentic_checked_at` and `last_failure_at` both 18:37:28Z. The OpenRouter screen timed out before turn 1 answered. The kilocode screen timed out after turn 1 answered. The screen record logs both as `timeout`, so the log cannot tell them apart. The twin's `checked_at` values (20:34 and 21:01) come from `omniroute_traffic` liveness. They do not touch the proof.

The kept proof is deliberate. `shared-qualification` says "Availability failure preserves only prior exact-route capability". This change keeps that rule. It makes the streak, not the proof, carry the failure.

### Session evidence against the probe proof

`agentic_capability()` prefers session evidence once `session_agentic_at` is set. I ran a session failure followed by probe passes. The route stayed unqualified with source `session_evidence` two, nine and ten days later. A probe pass writes `agentic_ok` but not `session_agentic_ok`, so a session failure is not repaired by any probe. A session pass that has aged past 7 days is also not repaired by a fresh probe pass. No live entry has session evidence today (0 of 2,401). I leave this alone (D7) and list it as a risk.

### Live numbers for migration

`~/.verdict/health-cache.json` holds 2,401 routes. 165 have `agentic_ok: true`. 399 have a recorded agentic failure (`agentic_checked_at` set, `agentic_ok: false`), 69 of them within 24 hours. None has session evidence.

## Goals / Non-Goals

Goals:

- A FREE or UNKNOWN route that has failed is not listed until it passes the screen's tool test twice in a row.
- A recorded failure is visible to the gate even when the old proof is kept.
- The screen actually re-tests a recovering route, inside its existing budget.
- Operators can see why a route is waiting.

Non-goals:

- No new probe kind, consent flag, service or timer.
- No change to SUBSCRIPTION or METERED routes. The gate already applies only to FREE and UNKNOWN.
- No change to cooldown, backoff or health TTL policy.
- No change to how session evidence is scored or expires.
- No fix for the session-failure dead end described above.

## Decisions

### D1. The recovery state lives in `agentic_capability()`

Add four optional fields to `HealthEntry`: `agentic_recovering: bool | None`, `agentic_pass_streak: int`, `agentic_failure_at: datetime | None` and `agentic_failure_source: str | None`. Add the constant `AGENTIC_RECOVERY_PASSES = 2`.

`agentic_capability()` sets `qualified` to false when the entry is recovering. When recovering it also adds `recovering: true`, `pass_streak`, `passes_needed`, `failure_at` and `failure_source`. When not recovering the dict keeps today's shape.

Rejected: check the streak only inside the gate. The other readers of `qualified` would then disagree with the gate. Those readers are the screen's `skipped_fresh`, the `fresh_tool_proof` report field (identify.py:325), warm-pool ordering, the discovery funnel and the stats in prove_at_rest.py. Putting it in one function keeps them consistent. It also means a recovering route is not `skipped_fresh` by its own proof.

### D2. What counts

Pass: a probe result with `probe_class == "agentic"` and `agentic_ok` true, from `record()`. That is the screen or prove-at-rest agentic probe.

Counted failure: an agentic result with `agentic_ok` false and category `ok` (the model answered but did not do the task), `timeout` or `upstream`. This includes a turn-1 timeout.

Not counted, no reset: `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale`, `model_mismatch`, and any other category. Existing cooldowns handle them.

Rejected: count every `agentic_ok` false. A 429 or an auth error says nothing about tool use, and the existing cooldowns already act on it.

Controller's call: an unnamed category (`http_error` from a 400 or 422) is not counted. A bad-request answer might be a tool failure. I chose the narrow list because #1466 shows only timeouts and tool failures, and a wrong reset only delays a listing.

Rejected: count passes from acceptance's two-turn check. It is a different test. It never writes proof, so a pass there would raise the streak with no proof behind it. Acceptance contributes failures only (D6).

### D3. State transitions in `HealthCache.record()`

The streak changes only for an agentic result strictly newer than `previous.agentic_checked_at`. Liveness, passive traffic and single-call probes carry the four fields over unchanged. So does `record_agentic_evidence()`, which already uses `replace()`.

| Event | Not recovering | Recovering, streak `n` |
| --- | --- | --- |
| Pass | stays not recovering (state set to `False`) | `n + 1`. At 2, clear all four fields and set `agentic_recovering` to `False`. |
| Counted failure | recovering, streak 0, `failure_at` = result time, source `agentic_probe` | recovering, streak 0, `failure_at` = result time |
| Not-counted failure | unchanged | unchanged |

A counted failure sets the recovery fields even when `preserve_agentic` keeps the old `agentic_ok` and timestamp. The proof is kept and the route is still unlisted.

The streak spans screen runs with no time bound. Pass 2 is a fresh pass, so the 24-hour TTL still applies to the last pass.

### D4. Gate reason `agentic_recovering`

In `eligibility.py`, the first statement inside `if not proof["qualified"]` is `if proof.get("recovering"): return "agentic_recovering"`. It runs before the fresh-failure check and the registry fallback. So the registry cannot list a recovering route, and the reason is not reported as `no_agentic_probe` or `agentic_probe_stale`.

`explain.py` keeps `_MISSING_PROOF_REASONS` as it is. A recovering route is not missing proof, and the "run the screen" hint should not fire for it. The discovery funnel (`discovery_funnel.py`) adds `agentic_recovering` as a drop reason next to `tool_call_failed_or_absent` and `stale_proof`.

Rejected: reuse `no_agentic_probe`. Operators could not tell a waiting route from an untested one.

### D5. Screen candidates

In `identify.py`, add `recovering = {r for r in <candidates> if cache recovery state}`. A route in `recovering` is treated like a route in `requested` in two places: the alias skip and `skipped_fresh`. The `skipped_fresh` test also ignores sibling proof for a recovering route. The route cannot be `skipped_fresh` by an alias that passed.

Unchanged for recovering routes: `skipped_negative`, provider backoff, stopped providers, cooldowns, route and provider and pool caps, the shared lease and `skipped_no_tools`. A route that no longer declares tools cannot be made usable by a probe.

Controller's call: a recovering route gets no ordering priority. `requested` no longer moves a route ahead either. Installed caps are high (`--max-per-provider 512`, `--max-routes 4096`), so starvation is unlikely. If the spec's 40-route cap is the real limit, add a priority later.

Controller's call: leave the prove-at-rest `_needs_agentic` 24-hour interval alone. The screen runs every 6 hours, so two passes need at least one screen interval. Adding recovering routes to the prover phase would spend a second budget for the same result.

Rejected: a dedicated recovery probe. Decided against it: no new probe kind or consent.

### D6. Acceptance records the failure

Add `HealthCache.record_agentic_failure(routes, *, at, source)`. It sets recovering, streak 0, `failure_at = at`, `failure_source = source` on each route. It does not touch `agentic_ok`, `agentic_checked_at`, the session fields or health state. The failure is ignored when `at` is not newer than the entry's `agentic_failure_at` or its `agentic_checked_at`. If the route has no entry, it creates a minimal one the way `record_agentic_evidence()` does. That entry must read as unprobed, not healthy.

`acceptance.py` calls it for `failed_all_listed` with source `acceptance_independent_check`, in the same `try` as `request_rescreen`. A cache error sets `quality["agentic_failure_recorded_error"]` and never fails the run. On success it sets `quality["agentic_failure_recorded"]` to the sorted routes. The `account` outcome never reaches it. No provider call is added.

This narrows `contested-proof-rescreen`, which says acceptance leaves the health entry unchanged and pins it in `test_acceptance_failing_all_listed_produces_rescreen_hint`. That change is still open (its post-merge task 4.5 is unticked). The builder updates that test and, if the change is still unarchived, its scenario.

Rejected: write `agentic_ok = False` with `agentic_checked_at`. Acceptance's test differs from the probe. Writing probe-proof fields would also arm the 24-hour fresh-failure block as if the prober had failed. The streak fields say exactly what happened.

### D7. Session evidence stays as it is

A session failure does not start recovery. A session pass does not count and does not clear recovery. `record_agentic_evidence()` never writes the four fields. Because `agentic_capability()` applies recovery after choosing the source (D1), a session pass cannot bypass a recovering probe route.

Why leave it: session evidence is a real-work signal on other tasks, and `eligibility.py` already scores it (`recent_false_claim`, `session_evidence_insufficient`). A session failure already revokes the route. Counting it would put one more flaky signal into a streak meant to measure the screen's test.

Rejected: let a session pass clear recovery. `review.py` mints a session pass on a real review pass. One lucky session would then undo the streak that #1466 asks for.

### D8. Migration of existing entries

No schema bump. `from_dict` reads each field with `.get` and defaults. `agentic_recovering` is tri-state: `None` means the entry predates this change.

| Existing entry | Result |
| --- | --- |
| `agentic_ok` true, field absent | not recovering. Stays listed. |
| `agentic_ok` false, `agentic_checked_at` set, field absent | recovering, 0 passes, `failure_at = agentic_checked_at`. Already unqualified, so no listing changes. The next pass makes the streak 1. |
| no `agentic_checked_at`, field absent | not recovering. The first pass qualifies. |

The derived state is computed on read and written on the next `record()`. Every agentic result written after this change sets `agentic_recovering` to `True` or `False`, so the derived rule applies only to old entries. This stops a new rate-limited probe from being read as a counted failure.

Live effect: the 165 qualified routes keep their listing. The 399 failed routes were already unlisted. Those need two passes instead of one.

## Risks / Trade-offs

- A recovering route that is never screened stays blocked. There is no timeout on recovery. The screen is the only way out, and D5 makes it a candidate. A provider under backoff or a stopped provider stops it. That matches today's behaviour for any unproven route.
- Fewer routes are listed. A route that passes about 63% of the time needs two consecutive passes. At that rate it clears recovery on a given screen pair about 40% of the time, then fails again soon after and returns to recovery. Precision should rise. Recall will fall for flaky routes. `acceptance` reports recall as a trend only.
- Two passes cost at least one six-hour screen interval.
- A downgrade to a version without these fields drops them on the next write. Recovery is lost and the route is listed on one pass again.
- A session failure is a dead end that no probe can repair. This is old behaviour. It is not made worse. It needs its own issue.
- Acceptance's two-turn check can fail for reasons that are not the route's (a flaky gateway). Only the `fail` outcome counts. `account` does not.
- `contested-proof-rescreen` pins "health entry unchanged". D6 breaks that on purpose.

## Security / trust implications

The change only narrows what is listed. It adds no probe, credential, consent or network call. Acceptance writes a local health-cache record from a result it already has. An unlisted route cannot be reached through the registry fallback, and session evidence cannot lift recovery. A route's own answers cannot raise its streak by any path except the screen's tool test, which already needs the exact served route and a verified file effect.

## Routing / context / memory implications

Selection stays in `EligibilityLadder`: the new reason is one more gate result. Warm-pool order, the discovery funnel and `skipped_fresh` read `qualified`, so they follow it. The screen spends its existing budget and ordering. There is no change to context packing, memory or reviewer routing.

## ADR impact

Applies [ADR-014](../../../docs/adr/ADR-014-tool-and-structured-output-qualification.md) (tool qualification needs a verified effect) and [ADR-012](../../../docs/adr/ADR-012-consented-budgeted-probes.md) (probes stay consented and budgeted: no new probe). No new ADR is required. The governing route-selection contract is unchanged except for the added reason.

## Migration / rollback

1. Land the code and tests. Old entries read as in D8. No data rewrite.
2. The first screen after install writes explicit state on each route it probes.
3. Check on installed main (the post-merge tasks): a recovering route shows in `verdict eligibility --json`, acceptance precision rises over a full day of hourly runs, and `verdict doctor --json` stays ok.

Rollback is a revert. The extra fields are ignored by older readers.
