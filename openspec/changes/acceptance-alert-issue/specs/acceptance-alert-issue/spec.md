# Spec Delta

## Purpose
Tell the operator, in one durable place, that hourly live acceptance has been red for hours, and say when it recovers, without spamming GitHub or publishing anything private.

## ADDED Requirements

### Requirement: The GitHub alert is opt-in per run

`verdict acceptance run` SHALL accept `--issue off|dry-run|on` with default `off`. With `off`
it SHALL NOT start `gh` or the origin resolver and SHALL write no `issue-*.json` file. With `dry-run` it
SHALL write the intended commands and text to a `0600` file in the acceptance directory and
SHALL NOT start `gh` or call the origin resolver. The acceptance result file and the exit code SHALL NOT depend on
the value. The unit rendered by `verdict acceptance install-service` SHALL pass `--issue on`.

#### Scenario: Default does nothing
- **WHEN** acceptance has been red for 5 hours and the run uses no `--issue` flag
- **THEN** no subprocess is started for GitHub, no `issue-*.json` exists, and `state.json` records `red_since`

#### Scenario: Dry-run
- **WHEN** the threshold is reached with `--issue dry-run`
- **THEN** one `issue-<stamp>-open.json` with mode `0600` exists, no `gh` process ran and the resolver was not called, and `state.json` stores no issue number

#### Scenario: Dry-run writes once per streak
- **WHEN** three consecutive runs past the threshold use `--issue dry-run`
- **THEN** exactly one `open` file exists, and the first green run adds one `close` file

#### Scenario: Unit renders the flag
- **WHEN** the acceptance unit is rendered
- **THEN** its `ExecStart` contains `--issue on`

#### Scenario: Flag does not change the result
- **WHEN** the same red checks are run with `--issue off` and with `--issue on` and a failing `gh`
- **THEN** the result files are identical except for timestamps and the exit codes are both 3

### Requirement: Red duration is wall-clock time from the start of the streak

`state.json` SHALL hold `red_since`, the `finished_at` of the first red result after a green
one (or of the first result seen), and `last_finished_at`. A green result SHALL clear
`red_since`. The threshold SHALL be reached when the current result is red and its
`finished_at` minus `red_since` is at least 10500 seconds (3 hours less 5 minutes). Both ends
are `finished_at`, so the run duration does not count, and the run count does not matter. A
result missing either time SHALL NOT reach the threshold. `red_since` SHALL restart at the
current result's `finished_at` when more than 7500 seconds (2 h 5 min) passed between the
previous `last_finished_at` and the current `finished_at`, or when `red_since` is later than the
current `finished_at`. A `state.json` without these keys SHALL be read as no streak history.

#### Scenario: Not yet
- **WHEN** acceptance is red and the current `finished_at` is 10499 seconds after `red_since`
- **THEN** no issue is opened

#### Scenario: Exactly at the threshold
- **WHEN** acceptance is red and the current `finished_at` is exactly 10500 seconds after `red_since`
- **THEN** the issue is opened

#### Scenario: Third hourly run is not enough
- **WHEN** acceptance is red on three consecutive hourly runs
- **THEN** no issue is opened

#### Scenario: Reached with timer jitter
- **WHEN** acceptance is red on the fourth consecutive hourly run, with `finished_at` 3 h less 1 minute after `red_since`
- **THEN** the issue is opened

#### Scenario: A long run does not count as red time
- **WHEN** the first red run took 50 minutes and the third finished 2 h after the first finished
- **THEN** no issue is opened

#### Scenario: Green resets the clock
- **WHEN** a green result arrives between two red ones
- **THEN** the second streak's `red_since` is its own first red `finished_at`

#### Scenario: A gap restarts the streak
- **WHEN** the previous result finished 6 hours before the current red result finished, with `red_since` older than that
- **THEN** `red_since` becomes the current result's `finished_at` and no issue is opened

#### Scenario: Clock moved back
- **WHEN** `red_since` is later than the current `finished_at`
- **THEN** `red_since` becomes the current `finished_at` and no issue is opened

#### Scenario: Old state file
- **WHEN** `state.json` holds `red_streak: 2` and no `red_since`, and the run is red
- **THEN** `red_since` is set to this result's `finished_at` and no issue is opened

### Requirement: One alert issue, found by an exhaustive lookup of label and marker

Acceptance SHALL keep at most one open alert issue. The issue SHALL carry the label
`acceptance-red`, a title `Live acceptance has been red for 3+ hours`, and a body whose first
line is `<!-- verdict-acceptance-alert:v1 -->`. Before creating, editing or closing one it SHALL
list open issues with that label (`--limit 1000`), search the whole list, and treat as the
alert any whose body starts with the marker or whose title equals the fixed title. If one
exists it SHALL use it and SHALL NOT create another, even when `state.json` is missing or names
a different number. When several match it SHALL use the lowest number and SHALL NOT edit or
close the others. An open issue that has the label but neither the marker nor the title SHALL
be ignored. The lookup SHALL be complete or nothing is written: when the number of items
returned equals the limit, or the output is not one complete JSON list, the category SHALL be
`lookup_incomplete` and no `create`, `edit` or `close` call SHALL be made. Acceptance SHALL NOT
create, edit or delete a label. Before creating an issue it SHALL check with `gh label list`
that a label named exactly `acceptance-red` exists; when it does not, it SHALL create no issue
and record `label_missing`.

#### Scenario: Lost state
- **WHEN** an open alert issue exists on GitHub and `state.json` has no issue number
- **THEN** the run adopts that issue and creates none

#### Scenario: Alert far down the list
- **WHEN** 600 unrelated open issues carry `acceptance-red` and the alert is the 600th
- **THEN** it is found and no second issue is created

#### Scenario: Result list at the limit
- **WHEN** the lookup returns exactly 1000 items and none match
- **THEN** the category is `lookup_incomplete` and no `create`, `edit` or `close` call is made

#### Scenario: Truncated or invalid output
- **WHEN** the lookup output is not a complete JSON list
- **THEN** the category is `lookup_incomplete` and nothing is written

#### Scenario: Closed by hand
- **WHEN** `state.json` names an issue that is closed and acceptance is still red
- **THEN** a new issue is created and its number stored

#### Scenario: Title edited
- **WHEN** the open alert issue's title was changed but its body still starts with the marker
- **THEN** it is found and no second issue is created

#### Scenario: Unrelated issue with the label
- **WHEN** an open issue has label `acceptance-red`, a different title and no marker
- **THEN** it is not edited and a new alert issue is created

#### Scenario: Duplicates
- **WHEN** two open issues match
- **THEN** only the lower-numbered one is edited and the other receives no call

#### Scenario: Label missing
- **WHEN** no label named exactly `acceptance-red` exists
- **THEN** no `gh issue create` is run, no label is created, and `issue.last_error` is `label_missing`

#### Scenario: Similar label name
- **WHEN** the label list holds `acceptance-red-old` but not `acceptance-red`
- **THEN** the label counts as missing

#### Scenario: Crash after create
- **WHEN** a run created the issue but died before storing its number, leaving `issue.intent`
- **THEN** the next run finds that issue by label and marker in the lookup, adopts it and creates none

#### Scenario: Intent without a verified issue
- **WHEN** `issue.intent` is left over and the complete lookup finds no matching issue
- **THEN** the intent is cleared and the normal rules decide, with no number taken from `state.json`

### Requirement: Writes are rare

While red, acceptance SHALL edit the issue body only when the digest of the sorted failed check
names and `eligible_free` differs from the stored digest and at least 1800 seconds have passed
since the last write, and SHALL NOT add comments. Without unresolved intent, a red run below the threshold and a green run
with no issue to close SHALL make no `gh` call. It SHALL make at most 4 `gh` calls per run.
After a `gh_rate_limited` failure it SHALL make no `gh` call until `issue.backoff_until`, 3600
seconds later.

#### Scenario: Steady red
- **WHEN** the issue is open, the failed checks are unchanged and the run is red
- **THEN** only the lookup call is made

#### Scenario: Failed checks change
- **WHEN** the failed set changes and the last write was 1 h ago
- **THEN** exactly one `gh issue edit` is made

#### Scenario: Failed checks change twice quickly
- **WHEN** the failed set changes and the last write was 10 minutes ago
- **THEN** no `gh issue edit` is made

#### Scenario: Below the threshold and green are silent
- **WHEN** no intent remains and the run is red below threshold or green without an issue or pending close
- **THEN** no `gh` call is made

#### Scenario: Rate limited
- **WHEN** `gh` fails with a rate-limit message
- **THEN** the category is `gh_rate_limited`, `issue.backoff_until` is one hour later, and runs before then make no `gh` call

#### Scenario: Call budget
- **WHEN** any single run opens, edits or closes an issue
- **THEN** it starts at most 4 `gh` processes

### Requirement: A write intent is recorded first and repaired only from what is verified

Before an `issue create`, `edit` or `close` call, acceptance SHALL record `issue.intent`
(action, digest and time) in `state.json` and SHALL clear edit/close intent on confirmed success.
After create it SHALL verify by repeating the exhaustive lookup (fourth call), atomically
storing the matched number and clearing intent. An ambiguous failure or unverified create
SHALL retain intent. After back-off, the next run SHALL reconcile before skipping green or
below-threshold red, reusing that lookup for normal processing. A leftover
intent SHALL be resolved only by the exhaustive lookup: an issue is adopted only if it was seen
in that lookup carrying the marker or the exact title. A leftover `create` intent SHALL NOT cause
a second create when such an issue exists, and no issue number SHALL be trusted without being
seen in the lookup. When the lookup is incomplete the intent SHALL be kept and nothing written.

#### Scenario: Intent kept on incomplete lookup
- **WHEN** a `create` intent is left over and the lookup is `lookup_incomplete`
- **THEN** the intent stays and no write call is made

#### Scenario: Intent cleared on success
- **WHEN** a create succeeds and the fourth call verifies the new alert
- **THEN** `issue.intent` is absent and the number seen in the lookup is stored

#### Scenario: Lost create response followed by green
- **WHEN** GitHub creates the alert but the call fails locally and the next eligible run is green with only the intent
- **THEN** that run looks up the alert, adopts the verified number and closes it once without another create

#### Scenario: Create not yet visible
- **WHEN** the fourth call returns no match after create
- **THEN** the intent remains and no number is trusted

### Requirement: Recovery closes the issue once

When a green result arrives and an alert issue is stored or a close is pending, acceptance
SHALL look the issue up and run one `gh issue close` with a comment that says acceptance
recovered and when. A failed close SHALL be retried on the next green run. An issue that is
already closed, or that is not found open, SHALL count as closed. A new red streak SHALL NOT
wait for a pending close: the lookup reuses the still-open issue.

#### Scenario: Recovery
- **WHEN** acceptance turns green with an open alert issue
- **THEN** the issue is closed with one comment and `issue` is cleared from `state.json`

#### Scenario: Close fails
- **WHEN** the close call fails
- **THEN** the issue number stays in `state.json` and the next green run closes it

#### Scenario: Closed by hand before recovery
- **WHEN** acceptance turns green and the stored issue is already closed
- **THEN** no close call is made and `issue` is cleared

#### Scenario: Red again before the close succeeded
- **WHEN** a close failed, and the next run is red past the threshold
- **THEN** the same open issue is reused and no second issue is created

### Requirement: The issue is safe to publish

The issue title, body and close comment SHALL be built only from: failed check names that are members of
the registered check names of the acceptance plan (others shown as `unnamed-check`), the integer `eligible_free`,
`verdict_version` (only when it is two to four dot-separated ASCII decimal components of at most 32 characters, else omitted), a lowercase-hex `source_sha` of at most 40 characters, UTC times, the red
duration in whole hours and fixed text. They SHALL NOT include any check `reason` or `detail`,
the `gateway` or `python` fields, any URL, hostname, `/home/` or other absolute path, exception
text, or credential. Before any `gh` call a guard SHALL refuse a title, body or comment
containing `/home/`, `/Users/`, `://` or `@`, or text that `redact_text` would change, record
`body_refused` and send nothing. Output captured from `gh` SHALL be used only to choose a
category: neither its text nor any part of it SHALL be stored, logged or written to a file.

#### Scenario: Hostile result
- **WHEN** a failed check's name, reason and detail contain a bearer token, a `/home/` path and an `https://` URL, and `gateway` and `python` hold a URL and a path
- **THEN** none of them appears in the title, the body, the comment, the dry-run file or `state.json`

#### Scenario: Guard
- **WHEN** a failed check name that passes the pattern still makes the guard match
- **THEN** nothing is sent and `issue.last_error` is `body_refused`

#### Scenario: Unregistered check name
- **WHEN** a failed check is named `deadbeef-token` (matches a character pattern but is not registered)
- **THEN** the body shows `unnamed-check` for it

#### Scenario: Odd version string
- **WHEN** `verdict_version` is `1.0 https://x.test/p?t=s` or `1.2+db01.prod.internal`
- **THEN** the version is omitted from the body

#### Scenario: Bad source SHA
- **WHEN** `source_sha` is not lowercase hex
- **THEN** it is omitted from the body

#### Scenario: gh output is never stored
- **WHEN** `gh` exits non-zero with stderr containing a bearer token and 500 characters of text
- **THEN** `state.json`, the logs and every file hold only the category, not the token and not any of that text

### Requirement: Only a fixed set of commands runs, with the host's own login

Acceptance SHALL run only `gh issue list|create|edit|close` and `gh label list`, each as an argv
list without a shell, with `--repo` set to the `owner/repo` that the shared origin resolver
owned by delivery returns, stdin closed, a 30 second timeout, `GH_HOST=github.com` and
`GH_PROMPT_DISABLED=1`. It SHALL NOT parse a remote itself. The resolver SHALL be given an
explicit repository root passed by the caller, never the process working directory, and the
acceptance files SHALL be written under the acceptance directory of the Verdict home, never the
current directory. It SHALL NOT run `gh label create|edit|delete`, `gh api`, `gh auth`, `gh pr`
or `gh issue view`, pass a token argument, or read a token. It SHALL remove `GH_TOKEN`,
`GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` and `GITHUB_ENTERPRISE_TOKEN` from the child environment,
so the only credential is the `gh` login stored for the unit's user. The only label it SHALL
apply is `acceptance-red`, on an issue it creates; it SHALL NOT apply `merge:auto`, any
`status-*`, `assigned-model`, `priority-*` or `type/story` label, or an assignee. When the
resolver does not return an `owner/repo` on `github.com`, acceptance SHALL file nothing and
record `no_github_remote`. No remote URL SHALL be stored, logged or passed on.

#### Scenario: Argv allowlist
- **WHEN** a full open, edit and close cycle runs against a recording runner
- **THEN** every recorded argv is one of the allowed forms, each has `--repo`, none goes through a shell, and none contains `api`, `auth`, `pr`, `view`, `create` after `label`, or a token

#### Scenario: Environment tokens are not used
- **WHEN** `GH_TOKEN` and `GITHUB_TOKEN` are set in the process environment
- **THEN** the environment passed to every child has neither

#### Scenario: Run from another directory
- **WHEN** acceptance runs with the current directory set to an unrelated temporary directory
- **THEN** the resolver receives the explicit repository root, and every file is written under the Verdict home

#### Scenario: Foreign or unresolved remote
- **WHEN** the resolver returns no `github.com` repository
- **THEN** no `gh` call is made and `issue.last_error` is `no_github_remote`

#### Scenario: Remote URL never kept
- **WHEN** the resolver is fed a URL containing credentials
- **THEN** that URL appears in no argv, file, log or state

#### Scenario: No work signal
- **WHEN** the issue is created
- **THEN** the create argv has exactly one `--label`, `acceptance-red`, no `--assignee`, and never `merge:auto`

### Requirement: Failure is recorded and never changes acceptance

When `gh` is missing, not logged in, lacks permission, times out, is rate limited or fails
(including a crash of the issue code itself), acceptance SHALL still write the same result file
and return the same exit code as with `--issue off`. The issue step SHALL run after the result
file is in place and SHALL catch every `Exception`. It SHALL record one category
(`gh_missing`, `gh_not_logged_in`, `gh_timeout`, `gh_rate_limited`, `gh_failed`,
`label_missing`, `lookup_incomplete`, `body_refused`, `no_github_remote`) as `issue.last_error` in `state.json` and in the
`issue_alert` outcome, SHALL NOT retry within the run, and SHALL try again on the next run. A
success SHALL clear `issue.last_error`. `verdict doctor` SHALL add a warning, from `state.json`
alone and without calling `gh`, when the threshold has been reached and no alert issue is
recorded or `issue.last_error` is set; the warning SHALL name only the category.

#### Scenario: gh not installed
- **WHEN** `gh` is not on `PATH` and the threshold is reached
- **THEN** the result and exit code match a run with `--issue off` and `issue.last_error` is `gh_missing`

#### Scenario: Not logged in
- **WHEN** `gh` exits non-zero saying it is not logged in
- **THEN** the category is `gh_not_logged_in`, nothing is created, and the next run tries again

#### Scenario: Timeout
- **WHEN** a `gh` call exceeds 30 seconds
- **THEN** the category is `gh_timeout`, the process is killed and acceptance still returns its normal exit code

#### Scenario: Permission denied is not a rate limit
- **WHEN** `gh` fails with HTTP 403 and no rate-limit text
- **THEN** the category is `gh_failed` and no back-off is set

#### Scenario: The issue code crashes
- **WHEN** the issue step raises an unexpected exception
- **THEN** the result file exists, the exit code is unchanged, and `issue.last_error` is `gh_failed`

#### Scenario: Recovery from failure
- **WHEN** a run failed with `gh_missing` and the next run succeeds
- **THEN** the issue is opened and `issue.last_error` is cleared

#### Scenario: Doctor warns
- **WHEN** the threshold has been reached and `issue.last_error` is `gh_not_logged_in`
- **THEN** doctor lists a warning naming `gh_not_logged_in` and no path or output text, and starts no process

#### Scenario: Doctor is quiet below the threshold
- **WHEN** acceptance is red for 1 hour and no issue is recorded
- **THEN** doctor adds no alert warning

### Requirement: Tests make no GitHub or network call

The issue module SHALL take its command runner as a parameter, defaulting to a wrapper over
`subprocess.run`. The tests for it SHALL pass a recording fake and SHALL fail if any real `gh`
or `git` process or network connection is started.

#### Scenario: Guard in the test module
- **WHEN** a test in the new module reaches the default runner with `gh` or `git`
- **THEN** the test fails with a named error instead of starting the process
