# Tasks

Write each test first and see it fail, then write the code. The build starts after the operator approves this design.

## 1. Tests

- [x] 1.1 In `tests/test_identify_screen.py`, drive `identify.screen_models()` with a mid-probe writer. For a trusted pass after the recorded failure, have the newer entry still recovering with a streak of 0 or 1. Assert `skipped_newer_evidence`, unchanged newer proof and health fields, and respectively a streak of 1 or cleared recovery (streak 0, failure time and source cleared). See both cases fail on main.
- [x] 1.2 Show that a newer counted failure prevents the older pass from counting. Show that a superseded counted failure restarts recovery (streak 0, failure time = probe start unless a later failure is recorded, source `agentic_probe` for a new failure) without replacing newer proof. See the restart case fail on main.
- [x] 1.3 Save a negative entry at exactly the probe start, not one second later. Assert `skipped_newer_evidence` and compare the entire stored entry before and after the callback. With a strictly newer write, check that incomplete, cached, wrong-model and rate-limited probes retain their original outcomes without advancing recovery.

## 2. Code

Verify with the tests from group 1, which must pass after these steps.


- [x] 2.1 Move the scoring half of `Prober._record_agentic()` into a pure `Prober._agentic_result()`, with no behaviour change.
- [x] 2.2 In the superseded branch of `Prober.screen_route()`, when the stored `checked_at` is strictly newer than the probe start, call `HealthCache.record(..., recovery_only_when_older=True)` with `_agentic_result()`. Keep the tie case writing nothing and add no stats, auth buffer, pool revocation or dispatch observation.

## 3. Checks

Verify each with the command named in it.


- [x] 3.1 `uv run --frozen ruff check . && uv run --frozen ruff format --check .` and `uv run --frozen mypy verdict --strict` clean.
- [ ] 3.2 `uv run --frozen python scripts/check_lint_gates.py` passes, including strict OpenSpec validation and the vendored validator.
- [ ] 3.3 Full suite green under `flock /tmp/verdict-full-suite.lock uv run --frozen python -m pytest -q -n auto -p no:cacheprovider`, and vgate passes on the host.
- [ ] 3.4 Cross-family review through `ocr` on the exact build SHA.

## 4. After merge

Verify on installed main from the merged SHA and keep the raw output as proof.


- [ ] (post-merge) 4.1 On a copy of the installed `~/.verdict` state from merged main, replay a trusted passing screen probe started after a recovering FREE route's recorded failure. Save a newer write during the probe that leaves the route recovering with a streak of 0. Record that the streak rises to 1 and the newer entry's proof fields are unchanged.
- [ ] (post-merge) 4.2 Compare `verdict eligibility --json` by route before and after screen runs on installed main. For FREE and UNKNOWN, check that a counted failure starts or restarts the recovery block and only a second qualifying pass lifts it. Separate unrelated health, capacity and eligibility changes: lifting this block need not make a route eligible. Confirm that SUBSCRIPTION and METERED routes show neither `agentic_capability.recovering` nor the `agentic_recovering` reason.
