# Tasks

Write each test first and see it fail, then write the code. Order inside a group: red tests, then code.

## 1. Recovery state on the health entry

- [x] 1.1 Add red tests in `tests/test_health_cache.py`:
  - a turn-1 timeout (`chat_ok=False`) after a pass keeps `agentic_ok` and `agentic_checked_at` and sets recovering with streak 0 and failure time = probe start;
  - a later-turn timeout revokes the proof and sets recovering;
  - an answered tool failure (`agentic_fail`), `http_error`, `malformed_response` and an unknown category each start recovery;
  - `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale`, `model_mismatch` and a billing revocation neither start nor reset it, and an ignored category on a healthy route does not start it;
  - two passes that started after the failure end recovery and clear the streak, failure time and source;
  - a pass that started before or at the failure time does not count (ties go to the failure), including a probe that started at 10:00, finished at 10:05, with a failure recorded at 10:03;
  - a counted failure after one pass resets the streak to 0;
  - liveness, passive traffic, passive failure, a single-call pass, a billing revocation and `record_agentic_evidence()` leave the fields unchanged and never clear or set them;
  - the fields survive save, reload and `merge_and_save`;
  - an unknown key on a stored entry survives a load and a save, and survives each writer that rebuilds an entry (`record`, `record_liveness`, `record_passive_traffic`, `record_passive_failure`, `record_agentic_evidence`, `record_agentic_failure`) and `merge_and_save`;
  - a later failure moves `failure_at` forward only, the latest failure's source wins, and on equal times the stored source is kept;
  - a session failure on a route with no entry leaves it not recovering after save and reload, and a probe pass on a route with no entry stores `agentic_recovering` as `false`.
- [x] 1.2 Add red tests in `tests/test_health_cache.py` for entries without the new fields, using the real stored categories: `agentic_ok` true is not recovering; `agentic_ok` false with `agentic_checked_at` and category `timeout` is recovering with streak 0, `failure_at = agentic_checked_at` and source `legacy_agentic_failure`; the same with `catalog_stale` is not recovering; no `agentic_checked_at` is not recovering; a later single-call result with another category does not change a classified entry after save and reload. Assert `agentic_capability()` for a not-recovering entry has exactly today's keys.
- [x] 1.3 In `verdict/orchestration/health_cache.py`, add `AGENTIC_RECOVERY_PASSES = 2`, the ignore list as one constant, and the four `HealthEntry` fields with `to_dict` and `from_dict`. Serialise `False` explicitly. Treat an absent key as legacy only when reading a file, and default the in-memory field to `False` (D1, D8). Keep unknown keys on a round trip in every writer that rebuilds an entry. `HealthEntry` is frozen and hashes its fields, so store them as a tuple of key and value pairs (not a dict or a `MappingProxyType`, which are unhashable) and carry them through `replace()`. Add a test that the entry is still hashable with unknown keys present. Implement the transitions in `HealthCache.record()` (D3) and carry the fields over in `record_liveness`, `record_passive_traffic`, `record_passive_failure`, the single-call and billing-revocation paths and `record_agentic_evidence`.
- [x] 1.4 Add a red test in `tests/test_prove_at_rest*.py` that a prove-at-rest agentic probe that started before a failure and finished after it does not count. Then pass the probe start as `observed_at` in `verdict/prove_at_rest.py` on the prove-at-rest agentic path (the screen path already does).
- [x] 1.5 Add red tests in `tests/test_health_cache.py`, then the code:
  - `agentic_recovery_applies(entry, capacity_class)` in `health_cache.py` is true only for a recovering entry on a FREE or UNKNOWN route (D4);
  - `agentic_capability(entry, now, capacity_class)` takes the capacity as a required argument. For a recovering FREE or UNKNOWN entry it sets `qualified` false and adds `recovering`, `pass_streak`, `passes_needed`, `failure_at`, `failure_source`. For a recovering SUBSCRIPTION or METERED entry it returns the same `qualified` and exactly today's keys, with no `recovering` key (D1);
  - update every caller to pass the capacity: `eligibility.py` (the gate and the assessment copy at about line 917), `identify.py`, `identify_pools.py`, `discovery_funnel.py`, `prove_at_rest.py` (stats and warm pool), `verified_models.py` and `harness_prime_compat.py`. Add `scripts/run_certification_rehearsals.py` (about line 353) and the test call sites of `agentic_capability()`. A caller that has no capacity class passes UNKNOWN, never a `capacity_evidence` string. The helper accepts both the `CapacityClass` enum (`eligibility` holds it) and its string value (`identify` holds strings), and a test covers both forms. A test per caller fails if one passes no capacity or the wrong one.
- [x] 1.6 Add red tests for `HealthCache.record_agentic_failure(routes, *, at, source)` in `tests/test_health_cache.py`: it sets recovery without touching `agentic_ok`, `agentic_checked_at`, session fields, `last_failure_at` or health state; a stale `at` (strictly older than `max(agentic_failure_at, agentic_checked_at)`) is ignored and an equal `at` is applied; a route with no entry gets a minimal entry that reads as unprobed with an epoch `checked_at`, and a concurrent probe write is not superseded by it; it saves through `merge_and_save`. Then implement it (D6).

## 2. Gate and visibility

- [x] 2.1 Add red tests in `tests/test_eligibility_gate.py`: a FREE route with one pass after a failure returns `agentic_recovering`; so does an UNKNOWN route; a recovering FREE route with a fresh registry proof still returns it; a recovering route with a fresh session pass still returns it; a never-failed route with one fresh pass qualifies; a SUBSCRIPTION route and a METERED route with the flag stored are unaffected; a recovering route in liveness backoff keeps its liveness reason.
- [x] 2.2 In `verdict/orchestration/eligibility.py`, return `agentic_recovering` first in the not-qualified branch, through the helper (D4). Keep `explain.py` `_MISSING_PROOF_REASONS` as it is.
- [x] 2.3 Add a red test that `verdict eligibility --json` carries `agentic_capability.recovering`, `pass_streak`, `passes_needed`, `failure_at` and `failure_source` for a recovering FREE or UNKNOWN route and today's keys, with no `recovering` key, for every other route including a recovering SUBSCRIPTION or METERED one. Pass the keys through `verdict/orchestration/contracts.py` and the eligibility CLI output if it fails.
- [x] 2.4 Add red tests, one per reader, that a recovering FREE or UNKNOWN route with a fresh pass is shown as not proven with the reason `agentic_recovering`, and that a SUBSCRIPTION route and a METERED route with the flag stored are shown as before: `verified_models.py` (the list at about 1579-1585), `identify_pools.py` `_proof_routes`, `discovery_funnel.py`, the `prove_at_rest.py` stats and warm pool, and `harness_prime_compat.py`. Add the `identify-maintenance` passive-report case (route is `fallback`, not `eligible`, and a sibling alias does not make it `eligible`). Then fix each reader to use the helper, and pass it a capacity where a reader lacks one.

## 3. Screen re-tests a recovering route

- [x] 3.1 Add red tests in `tests/test_identify_screen.py`:
  - a recovering route with a fresh pass is probed and not `skipped_fresh`;
  - a recovering route whose alias has a fresh pass is probed and not `skipped_alias`;
  - a recovering SUBSCRIPTION route with a fresh pass is `skipped_fresh` and not probed;
  - a recovering route in negative state is `skipped_negative`;
  - a recovering route over a provider cap, under backoff, without tools, or outside the capacity filter is skipped as today;
  - a recovering route on a provider stopped by a rate limit is not probed and counted in `recovering_not_reached`;
  - a not-recovering fresh route is still `skipped_fresh`;
  - two screen runs with passing probes end recovery.
- [x] 3.2 In `verdict/identify.py screen_models()`, read the recovering state inside `decide()` from the route's own entry and its capacity from `evidence.route_capacities`, through the helper. Treat it like `requested` in the alias skip and in `skipped_fresh`, and ignore sibling proof for it (D5). Add a row field `recovering` in both row builders (about lines 569 and 775) and the `recovering_not_reached` count in the report. Add a `--report-file PATH` option to `verdict identify --screen` that writes the same JSON report to a file (controller's call: a cheap build task, chosen because the journald output is one long line-wrapped JSON that is hard to rejoin). Test that the file holds the report. Define the row field `recovering` as the result of the helper `agentic_recovery_applies`, not the stored flag, so a flagged SUBSCRIPTION row reads `false`. Add the option to the installed unit in `identify_service.manage_service` (the `ExecStart` for the screen service), with `--report-file %h/.verdict/screen-report.json` (`%h`, not `~`, which systemd does not expand), so each run overwrites it. `verdict setup` writes the unit, so re-running it installs the change.

## 4. Acceptance records the failure

- [x] 4.1 Add red tests in `tests/test_acceptance_toolcheck*.py` for a failure class on `ToolCheck`: `model` for a timeout, a missing tool call and wrong output; `cache` for an untrusted reply; `request` for HTTP 400, 404, 422 and other non-account 4xx; `gateway` for 5xx and connection errors. Test the recorded start time of the final failing attempt. Then add the class and the start time to the `ToolCheck` result in `verdict/acceptance_toolcheck.py`.
- [x] 4.2 In `tests/test_acceptance_red_fixes.py`, change `test_acceptance_failing_all_listed_produces_rescreen_hint`: the route now has a recovering entry with source `acceptance_independent_check`, `agentic_ok` and `agentic_checked_at` unchanged, the hint still queued, and `quality["agentic_failure_recorded"] == [route]`. Add tests: an account-level outcome records nothing; a cache hit, an HTTP 400, 404 or 422, a 5xx and a connection error each record nothing and still queue the hint; 3 failures out of 8 measured routes (one model, two 502) record nothing and set `quality["recording_suppressed"] == "gateway_suspect"`, and 2 model failures out of 8 are recorded; a cache error does not fail the run, sets `agentic_failure_recorded_error` and still queues the hint; a stale time is ignored and an equal time is recorded; precision counts the failing route as sampled and `caught_by_acceptance` counts it when its probe proof was still qualified; `held_by_acceptance` counts a FREE route recovering with source `acceptance_independent_check`, and does not count one whose latest failure was a probe failure, nor a SUBSCRIPTION route.
- [x] 4.3 In `verdict/acceptance.py`, call `record_agentic_failure` for the recordable routes in its own `try`, separate from `request_rescreen`. Apply the guard (more than 2 of the measured sampled routes, counting every failure class). Set `agentic_failure_recorded`, `agentic_failure_recorded_error`, `recording_suppressed`, `caught_by_acceptance` and `held_by_acceptance` (computed from the health cache: recovering FREE and UNKNOWN routes with source `acceptance_independent_check` and no later probe failure), and add a trend of the last two next to the existing acceptance trend. Add no provider call.
- [x] 4.4 Check the archive in a scratch copy of the repository: archive `contested-proof-rescreen` first, then this change, and confirm the `contested-proof-rescreen`, `omniroute-evidence-safety` and `identify-maintenance` MODIFIED deltas apply and the archived `contested-proof-rescreen` spec carries the reconciled text from `specs/contested-proof-rescreen/spec.md`. Do not edit the other change's files in the real tree.

## 5. Docs and gates

- [x] 5.1 Describe the two-pass rule, the ignore list, the `agentic_recovering` reason, the visible streak, `caught_by_acceptance` and the screen's expected time to relist in `docs/CONFIGURATION.md`. Give no line numbers.
- [x] 5.2 `uv run ruff check . && uv run ruff format --check .` clean
- [x] 5.3 `uv run mypy verdict --strict` clean
- [x] 5.4 Full suite green: `uv run python -m pytest -q -n auto -p no:cacheprovider`
- [x] 5.5 `uv run python scripts/check_lint_gates.py`, `scripts/check_reachability.py`, `scripts/check_dod.py --all` and strict OpenSpec validation pass. Every new symbol has a production caller.

## 6. Live checks

Verify each item by running its command on installed main, not in a worktree, and keep the output as proof. Let `M` be the merge commit of this change on main.

- [ ] (post-merge) 6.0 `contested-proof-rescreen` is archived before this change. Its post-merge task 4.5 is an independent live check, so it archives first. This change's MODIFIED delta for "Acceptance queues rescreen hints for failing listed routes" needs that spec in `openspec/specs`. Archiving this change first aborts with "MODIFIED and RENAMED operations require an existing spec" and changes no file. Do not archive this change until 6.0 is ticked, and do not edit the other change's files.
- [ ] (post-merge) 6.1 Every cache writer runs the new code, checked by source revision.
  - Installed main: `git -C ~/.local/share/verdict/installed-main merge-base --is-ancestor M HEAD && echo ok`.
  - The checkout behind `~/.local/bin/verdict`: `P=$(dirname "$(dirname "$(readlink -f ~/.local/bin/verdict)")")`, then `git -C "$(cd "$P" && git rev-parse --show-toplevel)" merge-base --is-ancestor M HEAD && echo ok`. This interpreter resolves to `/home/nick/dev/verdict-core/.venv/bin/python`, the operator's development checkout. That checkout must be on main or contain the merge. Today it sits on `operator/workflow-docs`.
  - Both commands print `ok`. A failure means a writer on old code can drop the fields.
  - Re-run `verdict setup`, then `grep -c -- '--report-file %h/.verdict/screen-report.json' ~/.config/systemd/user/verdict-identify-screen.service` prints `1`, so the screen unit has the new `ExecStart`.
- [ ] (post-merge) 6.2 The FREE listing is identical at install, compared between old and new code on a copy of the state. The copy takes only the state the listing reads (the JSON files, session evidence and four directories), not the whole `~/.verdict`, so it is small and fast.
  - Make the old code from a repository: `git -C ~/.local/share/verdict/installed-main worktree add /tmp/old-code M^ && (cd /tmp/old-code && uv sync --frozen)`.
  - Copy the state and compare:

    ```
    set -o pipefail
    mkdir -p /tmp/state/.verdict && cd ~/.verdict && cp -p *.json session-evidence.jsonl /tmp/state/.verdict/ && cp -rp prove-at-rest discovery evidence bootstrap /tmp/state/.verdict/
    for py in /tmp/old-code/.venv/bin/python ~/.local/share/verdict/installed-main/.venv/bin/python; do
      name=$(basename "$(dirname "$(dirname "$(dirname "$py")")")")
      VERDICT_HOME=/tmp/state/.verdict "$py" -m verdict eligibility --json > /tmp/elig-$name.json
      jq -e '.verdicts | length > 0' /tmp/elig-$name.json >/dev/null || { echo "no verdicts from $name"; exit 1; }
      jq -r '.verdicts[] | select(.capacity_class=="free" and (.reached=="TASK_ELIGIBLE" or .reached=="SELECTED") and .supports_tools==true) | .route_id' /tmp/elig-$name.json | sort > /tmp/free-$name.txt
    done
    diff /tmp/free-old-code.txt /tmp/free-installed-main.txt
    ```

  - The expected result is an empty diff. Every route that classification flags was already unlisted, so no listing changes at install.
  - Falsify it: edit `/tmp/state/.verdict/health-cache.json` with `jq` so the FREE flagged entries have `agentic_ok` true and a fresh `agentic_checked_at`, and run the loop again. The new code must still list those that are otherwise eligible. A classifier that flagged every failed entry would remove them and show a diff.
  - Remove the worktree and `/tmp/state` afterwards. The real `~/.verdict` is never written.
- [ ] (post-merge) 6.3 After the first screen that sees a failed FREE route, `verdict eligibility --json | jq '.verdicts[] | select(.agentic_capability.recovering == true) | {route_id, capacity_class, agentic_capability}'` shows `recovering` true with `pass_streak`, `passes_needed` and `failure_at`. A route in liveness backoff shows its liveness reason, not `agentic_recovering`.
- [ ] (post-merge) 6.4 SUBSCRIPTION and METERED routes are not changed.
  - `verdict eligibility --json | jq '[.verdicts[] | select(.capacity_class=="subscription" or .capacity_class=="metered") | select(.agentic_capability.recovering != null or .reason=="agentic_recovering")] | length'` prints `0`. This checks that `agentic_capability.recovering` is absent for every SUBSCRIPTION and METERED route.
  - `jq '[.routes[] | select(.recovering == true and (.capacity=="subscription" or .capacity=="metered"))] | length' ~/.verdict/screen-report.json` prints `0`. The report file comes from task 3.2, and its row field `recovering` is the helper's result, so a flagged SUBSCRIPTION row reads `false`.
  - Flagged SUBSCRIPTION rows are still skipped as today. Take the SUBSCRIPTION routes that have a stored flag and a fresh pass from the cache copy. For each, `jq --arg r ROUTE '.routes[] | select(.route_id==$r) | .result' ~/.verdict/screen-report.json` prints `skipped_fresh`, the result it had before this change, and never `probed`.
- [ ] (post-merge) 6.5 After two screens in which a recovering FREE route passes (about 12 hours), the command in 6.3 no longer shows it and it is listed again. A route with a pass and no failure stays listed throughout.
- [ ] (post-merge) 6.6 Over a full day of hourly acceptance runs: every listed route that acceptance failed on a real model reply is recovering with source `acceptance_independent_check`; `eligible_free` is never 0; no precision failure that day hit a route that had a counted failure in the preceding 12 hours. Read `caught_by_acceptance` and `held_by_acceptance` and their trend from the acceptance detail. A gateway outage during the day appears as `recording_suppressed: "gateway_suspect"`, not as recovering routes.
- [ ] (post-merge) 6.7 Record the FREE tool-capable listing size each hour for a day (`jq` over `verdict eligibility --json`). Compare it with the 15-19 listed on 12-07. The proposal estimates about 9-13. Record the real number.
