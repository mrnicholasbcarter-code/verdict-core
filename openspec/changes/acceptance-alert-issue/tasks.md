# Tasks

Write each test first and see it fail, then write the code.

## 1. Build (after the operator approves this design)

- [ ] 1.0 Wait for the shared origin resolver from delivery (#1434) to be on `main`; use it, add no second parser. Until then this build does not start
- [ ] 1.1 Failing tests first, one per scenario in the spec, in `tests/test_acceptance_alert_issue.py` (recording runner, autouse guard that fails on a real `gh`/`git` start or socket connect, no network)
- [ ] 1.2 `red_since` and `last_finished_at` (both from `finished_at`), gap restart and the 10500 s threshold in `update_alert_state`
- [ ] 1.3 `verdict/acceptance_issue.py`: injected runner, find by label and marker with the exhaustive lookup and `lookup_incomplete`, `label_missing` check (no label writes), intent record and repair, open, edit, close, body allowlist, final guard, error categories, rate-limit back-off, dry-run files
- [ ] 1.4 `--issue off|dry-run|on` through `parsers_runtime.py`, the acceptance action and `run_acceptance`; issue step after the result file is written, catches every `Exception`, outcome under `issue_alert`
- [ ] 1.5 `acceptance_service` renders `--issue on`; update the existing unit-render test
- [ ] 1.6 `doctor_check` warning, from `state.json` only
- [ ] 1.7 Acceptance guide and `docs/CLI_REFERENCE.md`: what the issue is, the flag, how to turn it off, which login it uses
- [ ] 1.8 Focused tests, ruff check, ruff format --check, mypy --strict, doc links, reachability ratchet, then the full suite and `scripts/check_lint_gates.py`

## 2. Live checks

Each item is a verify step run on the host after merge, with its output recorded on #1444.

- [ ] (post-merge) 2.1 Operator creates the label by hand with `gh label create acceptance-red` (Verdict never does); show `gh label list --search acceptance-red`
- [ ] (post-merge) 2.2 Run `verdict acceptance install-service` on the host and show the unit's `ExecStart` contains `--issue on`
- [ ] (post-merge) 2.3 With acceptance red or a seeded `state.json`, run `verdict acceptance run --issue dry-run` and read the dry-run file for any host path, URL or token
- [ ] (post-merge) 2.4 Start the unit with `systemctl --user start verdict-acceptance.service` (not from a shell) and confirm the stored `gh` login works there; with a seeded old `red_since` one issue is opened, the next run finds it again (no duplicate), and the first green run closes it with one comment. Record the issue URL
- [ ] (post-merge) 2.5 With `gh` removed from `PATH`, run once and record `gh_missing` in `state.json` and the doctor warning; confirm the result file and exit code are unchanged
- [ ] (post-merge) 2.6 Read the opened issue as a logged-out reader: no path, URL, hostname or token
