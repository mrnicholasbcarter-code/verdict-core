# Open one GitHub issue when hourly acceptance has been red for 3 hours

## Why

Refs #1444. Hourly live acceptance was red on every run from 2026-11-30 06:00Z and nobody
was told. Today's only alert is an email that the installed unit never sends: the unit runs
`verdict acceptance run --notify dry-run`, which writes the message to a file. The operator
decided on 2026-12-11: when acceptance has been red for 3 hours or more, open or update
**one** GitHub issue, and comment on or close it when acceptance is green again.

## Lane

Slow lane. This is the first time Verdict acts on GitHub under the host's `gh` login by
itself, from a timer, with no operator at the keyboard. That is account risk, so the design
is approved before the build. Nothing here touches eligibility, spend or an invariant.
Design only: this change adds no code. Part (b) of #1444 (doctor flags a stale `index.lock`)
is a separate change.

## What Changes

- New flag `verdict acceptance run --issue {off,dry-run,on}`, default `off`. `dry-run` writes
  the `gh` commands and the body it would use to a `0600` file in the acceptance directory
  and calls nothing. The unit rendered by `verdict acceptance install-service` passes
  `--issue on`; the operator re-runs that command once to pick it up.
- `state.json` records `red_since` (when the current red streak began), `last_finished_at` and an
  `issue` object (number, body digest, last write time, last error, back-off).
- "Red for 3 hours" means wall clock: the current red result finished at least 10500 s (3 h
  less 5 min of timer jitter) after `red_since`, the `finished_at` of the first red result of
  the streak. Both ends are `finished_at`, so run duration does not count. With the hourly timer that is the fourth consecutive red run. A gap of more
  than 2 h 5 min between results restarts the streak, so a host that was off does not alert
  on time nobody observed.
- At that point acceptance opens one issue titled `Live acceptance has been red for 3+ hours`,
  labelled `acceptance-red` (a label the operator provisions once; Verdict never creates or edits labels), whose body starts with a hidden marker
  `<!-- verdict-acceptance-alert:v1 -->`. Every run finds the issue again by label and marker
  (title as fallback) and never creates a second. The lookup covers every open issue with the label (limit 1000) or, if it cannot prove that, writes nothing. While red it edits the body only when the
  failed checks changed. On the first green run it closes the issue with one comment.
- The body is built from an allowlist (check names, counts, version, source SHA, times). It
  never contains check reasons, URLs, hostnames, paths or tokens, because the repository is
  public.
- Every `gh` call is bounded and failure never changes the acceptance result or exit code.
  Authentication is the host's stored `gh` login only, and the repository comes from the shared origin resolver that delivery (#1434) owns, never from the current directory. When `gh` is missing, not logged in,
  or rate limited, nothing is filed, the category is recorded in `state.json`, the next run
  retries, and `verdict doctor` warns.

## Evidence boundary

- KNOWN (read on 2026-12-12): the installed unit runs `--notify dry-run`; `update_alert_state` keeps `red_streak` but no wall-clock start; the host's `gh` is logged in as the repository owner with scopes `repo` and `workflow`; the host `state.json` has no `red_since`; the repository is public; no workflow triggers on `issues`.
- INFERRED: the `gh` login is reachable from the systemd user unit (same user and home, but never run from the unit); 4 GitHub calls per run stay far inside rate limits.
- NOT AVAILABLE: a live `gh` run from the unit, the GitHub secondary rate limits for content creation on this account, and any real alert issue. The post-merge checks in tasks.md 2.x supply these.

## Acceptance criteria

- The spec delta `acceptance-alert-issue` passes `openspec validate --strict` and the vendored validator.
- Every requirement has at least one scenario; the scenarios cover: exactly one issue found by label and marker, the 3 hour wall-clock threshold and its restart rules, rare writes and rate-limit back-off, recovery close, public-safe content, the fixed command set and the host login only, failure that never changes acceptance, and tests without network.
- The operator approves this design before any code is written.

## Capabilities

### New Capabilities
- `acceptance-alert-issue`: the red-for-3-hours GitHub issue and its life cycle.

### Modified Capabilities

## Impact

`verdict/acceptance_state.py` (state fields, doctor), new `verdict/acceptance_issue.py`,
`verdict/acceptance.py` and `verdict/actions/extra.py` (flag), `verdict/commands/parsers_runtime.py`
(parser), `verdict/acceptance_service.py` (unit command), `docs/` acceptance guide, tests.
The repository gets one new label, `acceptance-red`, created on first use.
