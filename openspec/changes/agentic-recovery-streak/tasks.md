# Tasks

Write each test first and see it fail, then write the code. Order inside a group: red tests, then code.

## 1. Recovery state on the health entry

- [ ] 1.1 Add red tests in `tests/test_health_cache.py`:
  - a turn-1 timeout (`chat_ok=False`) after a pass keeps `agentic_ok` and `agentic_checked_at` and sets recovering with streak 0 and failure time = probe start;
  - a later-turn timeout revokes the proof and sets recovering;
  - an answered tool failure (`agentic_fail`), `http_error`, `malformed_response` and an unknown category each start recovery;
  - `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale`, `model_mismatch` and a billing revocation neither start nor reset it, and an ignored category on a healthy route does not start it;
  - two passes that started after the failure end recovery and clear the streak, failure time and source;
  - a pass that started before or at the failure time does not count (ties go to the failure), including a probe that started at 10:00, finished at 10:05, with a failure recorded at 10:03;
  - a counted failure after one pass resets the streak to 0;
  - liveness, passive traffic, passive failure, a single-call pass, a billing revocation and `record_agentic_evidence()` leave the fields unchanged and never clear or set them;
  - the fields survive save, reload and `merge_and_save`;
  - an unknown key on a stored entry survives a load and a save.
- [ ] 1.2 Add red tests in `tests/test_health_cache.py` for entries without the new fields, using the real stored categories: `agentic_ok` true is not recovering; `agentic_ok` false with `agentic_checked_at` and category `timeout` is recovering with streak 0, `failure_at = agentic_checked_at` and source `legacy_agentic_failure`; the same with `catalog_stale` is not recovering; no `agentic_checked_at` is not recovering; a later single-call result with another category does not change a classified entry after save and reload. Assert `agentic_capability()` for a not-recovering entry has exactly today's keys.
- [ ] 1.3 In `verdict/orchestration/health_cache.py`, add `AGENTIC_RECOVERY_PASSES = 2`, the ignore list as one constant, and the four `HealthEntry` fields with `to_dict` and `from_dict`. Serialise `False` explicitly and treat an absent key as legacy (D1, D8). Keep unknown keys on a round trip. Implement the transitions in `HealthCache.record()` (D3) and carry the fields over in `record_liveness`, `record_passive_traffic`, `record_passive_failure`, the single-call and billing-revocation paths and `record_agentic_evidence`.
- [ ] 1.4 In `verdict/prove_at_rest.py`, pass the probe start as `observed_at` on the prove-at-rest agentic path (the screen path already does). Test in `tests/test_prove_at_rest*.py` that a probe that started before a failure and finished after it does not count.
- [ ] 1.5 In `agentic_capability()`, set `qualified` false for a recovering entry and add `recovering`, `pass_streak`, `passes_needed`, `failure_at`, `failure_source` only then (D1).
- [ ] 1.6 Add red tests for `HealthCache.record_agentic_failure(routes, *, at, source)` in `tests/test_health_cache.py`: it sets recovery without touching `agentic_ok`, `agentic_checked_at`, session fields, `last_failure_at` or health state; a stale `at` is ignored; a route with no entry gets a minimal entry that reads as unprobed with an epoch `checked_at`, and a concurrent probe write is not superseded by it; it saves through `merge_and_save`. Then implement it (D6).

## 2. Gate and visibility

- [ ] 2.1 Add red tests in `tests/test_eligibility_gate.py`: a FREE route with one pass after a failure returns `agentic_recovering`; so does an UNKNOWN route; a recovering FREE route with a fresh registry proof still returns it; a recovering route with a fresh session pass still returns it; a never-failed route with one fresh pass qualifies; a SUBSCRIPTION route is unaffected; a recovering route in liveness backoff keeps its liveness reason.
- [ ] 2.2 In `verdict/orchestration/eligibility.py`, return `agentic_recovering` first in the not-qualified branch (D4). Keep `explain.py` `_MISSING_PROOF_REASONS` as it is.
- [ ] 2.3 Add a red test that `verdict eligibility --json` carries `agentic_capability.recovering`, `pass_streak`, `passes_needed`, `failure_at` and `failure_source` for a recovering route and today's keys for others. Pass the keys through `verdict/orchestration/contracts.py` and the eligibility CLI output if it fails.
- [ ] 2.4 Add red tests, one per reader, that a recovering route with a fresh pass is shown as not proven with the reason `agentic_recovering`: `verified_models.py` (the list at about 1579-1585), `identify_pools.py` `_proof_routes`, `discovery_funnel.py`, the `prove_at_rest.py` stats and warm pool, and `harness_prime_compat.py`. Add the `identify-maintenance` passive-report case (route is `fallback`, not `eligible`, and a sibling alias does not make it `eligible`). Then fix each reader that reads `agentic_ok` instead of `agentic_capability()`.

## 3. Screen re-tests a recovering route

- [ ] 3.1 Add red tests in `tests/test_identify_screen.py`:
  - a recovering route with a fresh pass is probed and not `skipped_fresh`;
  - a recovering route whose alias has a fresh pass is probed and not `skipped_alias`;
  - a recovering route in negative state is `skipped_negative`;
  - a recovering route over a provider cap, under backoff, without tools, or outside the capacity filter is skipped as today;
  - a recovering route on a provider stopped by a rate limit is not probed and counted in `recovering_not_reached`;
  - a not-recovering fresh route is still `skipped_fresh`;
  - two screen runs with passing probes end recovery.
- [ ] 3.2 In `verdict/identify.py screen_models()`, read the recovering state inside `decide()` from the route's own entry. Treat it like `requested` in the alias skip and in `skipped_fresh`, and ignore sibling proof for it (D5). Add a row field `recovering` in both row builders (about lines 569 and 775) and the `recovering_not_reached` count in the report.

## 4. Acceptance records the failure

- [ ] 4.1 Add a failure class (`model`, `cache`, `gateway`) to the `ToolCheck` result in `verdict/acceptance_toolcheck.py` and record the start time of the final failing attempt. Test the class for a timeout, a missing tool call, wrong output, a cache hit, a 404 and a connection error.
- [ ] 4.2 In `tests/test_acceptance_red_fixes.py`, change `test_acceptance_failing_all_listed_produces_rescreen_hint`: the route now has a recovering entry with source `acceptance_independent_check`, `agentic_ok` and `agentic_checked_at` unchanged, the hint still queued, and `quality["agentic_failure_recorded"] == [route]`. Add tests: an account-level outcome records nothing; a cache hit, a 404 and a connection error record nothing and still queue the hint; 4 failures out of 12 sampled routes record nothing and set `quality["recording_suppressed"] == "gateway_suspect"`; a cache error does not fail the run, sets `agentic_failure_recorded_error` and still queues the hint; a stale time is ignored; precision counts the failing route as sampled and `caught_by_acceptance` counts it when its probe proof was still qualified.
- [ ] 4.3 In `verdict/acceptance.py`, call `record_agentic_failure` for the recordable routes in its own `try`, separate from `request_rescreen`. Apply the guard `max(2, 25%)`. Set `agentic_failure_recorded`, `agentic_failure_recorded_error`, `recording_suppressed` and `caught_by_acceptance`, and add a trend of `caught_by_acceptance` next to the existing acceptance trend. Add no provider call.
- [ ] 4.4 Archive order. `contested-proof-rescreen` archives first (its task 4.5 is an independent live check). Then this change's MODIFIED delta applies to the archived requirement. If this change is ready to archive first, its archive step carries the reconciled text from `specs/contested-proof-rescreen/spec.md`, and the other change's archive must not overwrite it. Do not edit the other change's files.

## 5. Docs and gates

- [ ] 5.1 Describe the two-pass rule, the ignore list, the `agentic_recovering` reason, the visible streak, `caught_by_acceptance` and the screen's expected time to relist in `docs/CONFIGURATION.md`. Give no line numbers.
- [ ] 5.2 `uv run ruff check . && uv run ruff format --check .` clean
- [ ] 5.3 `uv run mypy verdict --strict` clean
- [ ] 5.4 Full suite green: `uv run python -m pytest -q -n auto -p no:cacheprovider`
- [ ] 5.5 `uv run python scripts/check_lint_gates.py`, `scripts/check_reachability.py`, `scripts/check_dod.py --all` and strict OpenSpec validation pass. Every new symbol has a production caller.

## 6. Live checks

Verify each item by running its command on installed main, not in a worktree, and keep the output as proof. Use a copy of the cache for reads: `cp ~/.verdict/health-cache.json /tmp/hc-after.json`.

- [ ] (post-merge) 6.1 Every cache writer runs the new code. Reinstall installed main, update the main checkout whose `.venv` backs `~/.local/bin/verdict` (`/home/nick/dev/verdict-core/.venv/bin/python`), restart the services, then run `verdict --version` and check that `verdict doctor --json` reports ok and names no old writer.
- [ ] (post-merge) 6.2 Before installing, save `cp ~/.verdict/health-cache.json /tmp/hc-before.json`. After installing, with the new code run `agentic_capability` over that snapshot and over the pre-install code's answer for the same routes, at one fixed time. The set of qualified routes is identical (no listing changed at install).
- [ ] (post-merge) 6.3 After the first screen that sees a failed route, `verdict eligibility --json | jq '.. | objects | select(.agentic_capability?.recovering == true) | {route_id, reason, agentic_capability}'` shows `recovering` true with `pass_streak`, `passes_needed` and `failure_at`. The reason `agentic_recovering` shows only for a route that is healthy. A route in liveness backoff shows its liveness reason.
- [ ] (post-merge) 6.4 After two screens in which a recovering route passes (about 12 hours), the same command shows it with `recovering` absent and the route is listed again. A route with a pass and no failure stays listed throughout.
- [ ] (post-merge) 6.5 Over a full day of hourly acceptance runs, every listed route that acceptance failed on a real model reply is recovering with source `acceptance_independent_check` (`jq` over `/tmp/hc-after.json`), `eligible_free` is never 0, and no precision failure that day hit a route that had a counted failure in the preceding 12 hours. Read `caught_by_acceptance` and its trend from the acceptance detail. A gateway outage during the day appears as `recording_suppressed: "gateway_suspect"`, not as recovering routes.
- [ ] (post-merge) 6.6 The free list size (`jq` over `verdict eligibility --json`, FREE and tool-capable) is recorded each hour for a day. Compare it with the 15-19 listed on 12-07. The proposal estimates about 9-13. Record the real number.
