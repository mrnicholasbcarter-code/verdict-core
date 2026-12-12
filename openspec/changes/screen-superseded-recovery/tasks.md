# Tasks

Write each test first and see it fail, then write the code. The build starts after the operator approves this design.

## 1. Tests

- [ ] 1.1 Add tests in `tests/test_identify_screen.py`, next to `test_newer_negative_during_conversation_wins_and_original_clock_is_kept`, that drive `identify.screen_models()` with a writer that saves a newer entry for the route during the probe: a superseded pass raises the streak to 1 and keeps the newer proof fields; a newer counted agentic failure means the pass does not count; a superseded counted failure restarts recovery (streak 0, failure time = probe start, source `agentic_probe`) and keeps the newer proof fields. See the first and third fail on main.

## 2. Code

Verify with the tests from group 1, which must pass after these steps.


- [ ] 2.1 Move the scoring half of `Prober._record_agentic()` into a pure `Prober._agentic_result()`, with no behaviour change.
- [ ] 2.2 In the superseded branch of `Prober.screen_route()`, when the stored `checked_at` is strictly newer than the probe start, call `HealthCache.record(..., recovery_only_when_older=True)` with `_agentic_result()`. Keep the tie case writing nothing and add no stats, auth buffer, pool revocation or dispatch observation.

## 3. Checks

Verify each with the command named in it.


- [ ] 3.1 `uv run --frozen ruff check . && uv run --frozen ruff format --check .` and `uv run --frozen mypy verdict --strict` clean.
- [ ] 3.2 `uv run --frozen python scripts/check_lint_gates.py` passes, including strict OpenSpec validation and the vendored validator.
- [ ] 3.3 Full suite green under `flock /tmp/verdict-full-suite.lock uv run --frozen python -m pytest -q -n auto -p no:cacheprovider`, and vgate passes on the host.
- [ ] 3.4 Cross-family review through `ocr` on the exact build SHA.

## 4. After merge

Verify on installed main from the merged SHA and keep the raw output as proof.


- [ ] (post-merge) 4.1 On a copy of the installed `~/.verdict` state from merged main, replay a screen probe of a recovering FREE route with a newer write saved during the probe, and record that the streak rises and the newer entry's proof fields are unchanged.
- [ ] (post-merge) 4.2 Over the next screen runs on installed main, confirm with `verdict eligibility --json` that no SUBSCRIPTION or METERED route shows `recovering` and the FREE listing changes only by routes whose recovery completed.
