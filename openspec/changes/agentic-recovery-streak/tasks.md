# Tasks

## 1. Recovery state on the health entry

- [ ] 1.1 Add red tests in `tests/test_health_cache.py`: a turn-1 timeout (`chat_ok=False`) after a pass keeps `agentic_ok` and `agentic_checked_at` and sets recovering with streak 0; a later-turn timeout revokes the proof and sets recovering; a 429, auth, payment, permission, not-found, gone, catalog-stale and model-mismatch result leaves the state unchanged; two passes in order end recovery; a counted failure after one pass resets the streak to 0; liveness, passive traffic, a single-call pass and `record_agentic_evidence()` leave the fields unchanged; the fields survive save, reload and `merge_and_save`.
- [ ] 1.2 Add red tests in `tests/test_health_cache.py` for entries without the new fields: `agentic_ok` true is not recovering, `agentic_ok` false with `agentic_checked_at` is recovering with streak 0 and `failure_at = agentic_checked_at`, no `agentic_checked_at` is not recovering. Assert `agentic_capability()` for a not-recovering entry has exactly today's keys.
- [ ] 1.3 In `verdict/orchestration/health_cache.py`, add `AGENTIC_RECOVERY_PASSES = 2` and the four `HealthEntry` fields with `to_dict`, `from_dict` and validation. Write fields only when set, so old readers see the old shape. Implement the transitions in `HealthCache.record()` (design D2 and D3) and carry the fields over in `record_liveness`, `record_passive_traffic`, `record_passive_failure` and `record_agentic_evidence`.
- [ ] 1.4 In `agentic_capability()`, set `qualified` false for a recovering entry and add `recovering`, `pass_streak`, `passes_needed`, `failure_at`, `failure_source` only then (D1, D8).
- [ ] 1.5 Add `HealthCache.record_agentic_failure(routes, *, at, source)` (D6). Test in `tests/test_health_cache.py`: it sets recovery without touching `agentic_ok`, `agentic_checked_at`, session fields or health state; a stale `at` is ignored; a route with no entry gets a minimal entry that reads as unprobed.

## 2. Gate and visibility

- [ ] 2.1 Add red tests in `tests/test_eligibility_gate.py`: a FREE route with one pass after a failure returns `agentic_recovering`; so does an UNKNOWN route; a recovering FREE route with a fresh registry proof still returns `agentic_recovering`; a route with a session pass and a recovering probe state still returns `agentic_recovering`; a never-failed route with one fresh pass qualifies; a SUBSCRIPTION route is unaffected.
- [ ] 2.2 In `verdict/orchestration/eligibility.py`, return `agentic_recovering` first inside the `not proof["qualified"]` branch (D4). Keep `explain.py` `_MISSING_PROOF_REASONS` as it is.
- [ ] 2.3 Add a test that `verdict eligibility --json` carries `agentic_capability.pass_streak`, `passes_needed`, `failure_at` and `failure_source` for a recovering route and today's keys for others. Make `verdict/orchestration/contracts.py` and the eligibility CLI output pass it through if the test fails.
- [ ] 2.4 Add `agentic_recovering` as a drop reason in `verdict/discovery_funnel.py` and test it in the funnel's existing test file.

## 3. Screen re-tests a recovering route

- [ ] 3.1 Add red tests in `tests/test_identify_screen.py`: a recovering route with a fresh pass is probed and not `skipped_fresh`; a recovering route whose alias has a fresh pass is probed and not `skipped_alias`; a recovering route in negative state is `skipped_negative`; a recovering route over a provider cap, under backoff, or without tools is skipped as today; a not-recovering fresh route is still `skipped_fresh`; two screen runs with passing probes end recovery.
- [ ] 3.2 In `verdict/identify.py screen_models()`, compute the recovering set once next to `requested`. Treat it like `requested` in the alias skip and in `skipped_fresh`, and ignore sibling proof for it (D5). Add a row field `recovering` next to `rescreen_requested`.

## 4. Acceptance records the failure

- [ ] 4.1 In `tests/test_acceptance_red_fixes.py`, change `test_acceptance_failing_all_listed_produces_rescreen_hint`: the route now has a recovering entry with source `acceptance_independent_check`, `agentic_ok` and `agentic_checked_at` unchanged, and the hint still queued. Add tests: an account-level outcome records nothing; a cache error does not fail the run and sets `agentic_failure_recorded_error`.
- [ ] 4.2 In `verdict/acceptance.py`, call `record_agentic_failure` for `failed_all_listed` next to `request_rescreen`, in the same guarded block. Set `quality["agentic_failure_recorded"]` or `quality["agentic_failure_recorded_error"]`. Add no provider call.
- [ ] 4.3 If `openspec/changes/contested-proof-rescreen` is still unarchived, edit its "writes no health entry" wording to match D6.

## 5. Docs and gates

- [ ] 5.1 Describe the two-pass rule, the `agentic_recovering` reason and the visible streak in `docs/CONFIGURATION.md`. Say that only the screen's tool test counts, and give no line numbers.
- [ ] 5.2 `uv run ruff check . && uv run ruff format --check .` clean
- [ ] 5.3 `uv run mypy verdict --strict` clean
- [ ] 5.4 Full suite green: `uv run python -m pytest -q -n auto -p no:cacheprovider`
- [ ] 5.5 `scripts/check_reachability.py`, `scripts/check_dod.py --all`, `scripts/check_doc_links.py` and strict OpenSpec validation pass. Every new symbol has a production caller.

## 6. Live checks

Verify each item on installed main and record the commands and output.

- [ ] (post-merge) 6.1 On installed main, `verdict eligibility --json` shows a route that failed its last screen as `agentic_recovering` with its streak, passes needed and failure time.
- [ ] (post-merge) 6.2 After two scheduled screens in which a recovering route passes, `verdict eligibility --json` lists it again. A route with a pass and no failure stays listed.
- [ ] (post-merge) 6.3 Over a full day of hourly acceptance runs, precision is at or above its floor and no listed route is a recovering one. Read the result from the acceptance detail.
- [ ] (post-merge) 6.4 After install, the 165 routes that were qualified before the change are still qualified, and `verdict doctor --json` reports ok.
- [ ] (post-merge) 6.5 On a route that failed an acceptance check, the health cache shows `agentic_failure_source: acceptance_independent_check` and the next screen probes it.
