# Design

## Context

- `update_alert_state` (`verdict/acceptance_state.py`) runs inside `run_acceptance`, under the
  run lock, once per result. It keeps `state.json` (`last_status`, `red_streak`, `seen_green`,
  `alerted`) and sends at most one email per streak. Red is `not is_green(checks)`: a failed
  check, or no eligible FREE route. A result has `started_at` and `finished_at`; the alert clock uses `finished_at` only.
- Acceptance runs from `verdict-acceptance.timer` (`OnCalendar=hourly`, `Persistent=true`),
  which starts a oneshot unit from the installed-main worktree (`TimeoutStartSec=50min`). A
  red result exits 3 and the unit treats that as success.
- The unit passes `--notify dry-run` (operator, 2026-10-13), so no existing alert reaches the
  operator. This change must not depend on `--notify send`.
- The repository `mrnicholasbcarter-code/verdict-core` is public. Anything in an issue is
  world-readable.
- `gh` is logged in on the host as the repository owner, token kept in
  `~/.config/gh/hosts.yml`, scopes `repo` and `workflow`: a much wider grant than an issue
  needs. Verdict cannot narrow the token, only what it does with it. `gh` prefers
  `GH_TOKEN`/`GITHUB_TOKEN` from the environment over the stored login.
- Verdict can turn issues into pull requests (ADR-052, epic #1432), but only an issue the
  operator names and that is labelled `type/story` and not `operator-only`; "Verdict never
  picks an issue on its own". No workflow in `.github/workflows` triggers on `issues`.
- Today's `state.json` on the host has `red_streak` but no `red_since`.

## Goals / Non-Goals

Goals: one open alert issue at a time, found again after a restart, cheap in API calls, safe
to publish, harmless when `gh` is not there or not allowed.

Non-goals: the repository, issue and content-digest to run binding and its reconciliation (delivery, #1434); a second origin parser; replacing the email path; alerting from more than one host (a second host would
share the issue); paging; auto-fixing; changing the timer cadence; part (b) of #1444.

## Decisions

1. **Own flag, not `--notify`.** `--issue {off,dry-run,on}`, default `off` so tests, manual
   runs and the CLI never touch GitHub unasked. The unit file renders `--issue on`.
   Alternative: reuse `--notify send`. Rejected: it would also start emailing, and the unit is
   deliberately dry-run.
2. **"Red for 3 hours" is wall clock from the first red result of the streak.**
   `update_alert_state` sets `red_since` to the result's `finished_at` on the first red after a
   green (or on the first result it ever sees), and clears it on green. The threshold is
   reached when `finished_at - red_since >= 10500 s` (3 h less 5 min). Both ends are
   `finished_at`, so run duration cancels out.
   - Why not `red_streak >= 3`: three red runs span about 2 hours.
   - Why 5 minutes of tolerance: timer jitter is about a minute, so the fourth run measures
     3 h plus or minus jitter. The third run measures 2 h plus or minus jitter, far below
     the threshold. So the fourth consecutive red hourly run is the first to alert.
   - **A gap restarts the streak.** If more than 2 h 5 min (7500 s) passed between the previous
     result's `finished_at` (stored as `last_finished_at`) and this result's `finished_at`,
     `red_since` restarts at this result's `finished_at`. A host that was off or whose timer stopped did not
     observe red for those hours; doctor already reports a stale result. Open question 2.
   - A `red_since` later than `finished_at` (clock moved back) restarts the streak.
   - A state file without `red_since` (today's host) starts it at the next red result.
3. **No `seen_green` gate.** The email skips a job that was never green because that red state
   is "known". An issue is the durable record and dedup keeps it to one, so a job that has
   been red since install still files one issue. Open question 3.
4. **Find, don't remember; the lookup is exhaustive or nothing is written.** Dedup is by
   label `acceptance-red`, state open, and a match on the issue itself: the body begins with
   the hidden marker `<!-- verdict-acceptance-alert:v1 -->`, or the title is exactly
   `Live acceptance has been red for 3+ hours`. Lookup is
   `gh issue list --repo R --label acceptance-red --state open --json number,title,body --limit 1000`
   (label filters are consistent; the search index is not). A page cap cannot prove that no
   alert exists, so if `gh` returns as many items as `--limit` asked for, or the output is not
   one complete JSON list, the lookup is `lookup_incomplete` and the run makes no
   `gh issue create`, `edit` or `close` call. Matching runs over the whole list, so an alert at
   position 500 is found. The marker keeps the match when someone edits the title; the label
   keeps unrelated issues out, so an issue that merely carries the label but neither marker nor
   title is ignored. `state.json` holds the number as a hint only. Every run that needs the
   issue does the lookup, because the operator may close, edit or delete it by hand. If several
   match, use the lowest number and touch none of the others.
5. **Open once, edit rarely, close once.**
   - Open: check the label exists with `gh label list --repo R --search acceptance-red --json name`
     (some entry must be exactly `acceptance-red`), then
     `gh issue create --label acceptance-red`. Verdict never creates, edits or deletes a label:
     the operator provisions `acceptance-red` once (post-merge task 2.1). If it is absent the
     category is `label_missing`, no issue is created, doctor warns, and the next run retries.
   - While red: `gh issue edit --body` only when the digest differs from the stored one and
     at least 30 minutes passed since the last write. The digest covers the sorted failed
     check names and `eligible_free` only. The body also shows times, which are refreshed only
     when it is rewritten, so a steady red run changes nothing. No comments while red.
   - Green: on the first green run with a stored issue (or a recorded failed close), look the
     issue up and close the match with one `gh issue close --comment`. The comment says
     acceptance recovered, and when. If the lookup is complete and no open match exists
     (closed by hand), that counts as done. A failed close keeps the number and retries on the
     next green run. A green run with no stored issue, pending close or unresolved intent makes no `gh` call.
   - A new streak after a close opens a new issue; the 3 h threshold bounds flapping to 8
     issues a day. Alternative: reopen the last one. Open question 1.
6. **Public-safe body by allowlist.** Title, body and close comment are fixed templates filled
   only with: the names of failed checks, each of which must be a member of the registered
   check names the acceptance plan itself is built from (anything else is shown as
   `unnamed-check`; a character pattern is not enough), `eligible_free` as an integer,
   `verdict_version` (only if it fully matches `[0-9]+(\.[0-9]+){1,3}` and
   is at most 32 characters, else omitted), `source_sha` (lowercase hex, at most 40, else
   omitted), `red_since` and the latest `finished_at` in UTC, the red duration in whole hours,
   and the fixed line "Run `verdict doctor` on the host; the result file has each check."
   No `reason`, `detail`, `gateway`, `python`, `path`, URL, hostname or exception text is read
   into the template. Before any call a final guard refuses a title, body or comment that
   contains `/home/`, `/Users/`, `://` or `@`, or that `redact_text` would change (the marker
   is fixed text and is exempt). A refusal records `body_refused` and sends nothing. The
   allowlist is the control; the guard is a second lock.
7. **The only commands that run.** `gh issue list|create|edit|close` and `gh label list`,
   always as an argv list (no shell), with `--repo` set. Never `gh label create|edit|delete`,
   `gh api`, `gh auth`, `gh pr`, `gh issue view` or a token argument. The only label this code
   ever puts on anything is `acceptance-red`, on an issue it creates itself; it never applies
   `merge:auto` or any other label. `wip` on the design pull request is the one other label
   in this whole change and is applied by hand to that pull request alone. No temp files: the
   body is an argv `--body`.
   **Repository and Verdict home.** The `o/r` slug is not parsed in this module. It comes from
   the shared origin resolver that delivery owns (`verdict deliver`, ADR-052); acceptance
   calls it and keeps no second parser. The resolver is given an explicit repository root (the
   checkout the installed package runs from, passed in by the caller), never the process
   working directory, and the result, state and dry-run files live under the acceptance
   directory of the Verdict home, never the current directory. The resolver returns `o/r` only;
   no remote URL is stored, logged or passed on, since an https remote can carry credentials.
   A remote it does not accept files nothing (`no_github_remote`). The build is blocked on the
   resolver being on `main` (task 1.0); it is not copied here.
8. **Which credentials, and none by default.** Authentication is the stored `gh` login of the
   unit's user and nothing else. The child environment is the unit's with `GH_TOKEN`,
   `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` and `GITHUB_ENTERPRISE_TOKEN` removed (Verdict never
   reads or logs them), `GH_HOST=github.com`, `GH_PROMPT_DISABLED=1` and
   `GH_NO_UPDATE_NOTIFIER=1` set. stdin is closed. Each call has a 30 s timeout and captured
   output. At most 4 calls per run (open is the largest: list, label list, create, list). `gh`
   output is never stored or logged as text: it is read only to classify a failure into a
   category (decision 9), and `state.json` and logs keep the category and nothing else. No
   credentials, or a login without `repo` scope, means `gh_not_logged_in` or `gh_failed`.
9. **Failure never changes the result.** The issue step runs after the result file has been
   written and renamed into place, inside the same run lock, and catches every `Exception`.
   The result file is byte-for-byte what `--issue off` would write (the outcome is not in
   it); the outcome goes to `state.json` and to the dict `run_acceptance` returns under
   `issue_alert`. The exit code is unchanged. Categories: `gh_missing`, `gh_not_logged_in`
   (stderr says to log in or the token is invalid), `gh_timeout`, `gh_rate_limited` (stderr
   mentions a rate limit or abuse detection, HTTP 429, or a `Retry-After`; a bare 403 is
   `gh_failed`), `gh_failed`, `label_missing`, `lookup_incomplete`, `body_refused`,
   `no_github_remote`. Nothing is retried inside the run. On `gh_rate_limited` the issue code
   makes no `gh` call until `issue.backoff_until` (1 hour later). Everything else retries on
   the next run. A success clears `last_error`.
10. **Rate-limit budget.** Idle green or below-threshold red without pending work: 0 calls. Past the threshold and
    steady: 1 call per run (the lookup), 24 a day. Open: 4. Edit: 2, at most one per 30
    minutes. Close: 2. GitHub allows 5,000 authenticated requests per hour and limits content
    creation to a few hundred per hour; this stays two orders of magnitude below both.
11. **Doctor.** `doctor_check` adds a warning when the streak is past the threshold and
    `issue.last_error` is set or no issue number is stored, "red for N h and no alert issue
    could be filed (<category>)", from `state.json` alone. Doctor makes no `gh` call. It is a
    warning, not an issue, because the red result already is an issue.
12. **No work signal.** The issue gets only the `acceptance-red` label, no assignee, and none
    of the `status-*`, `assigned-model`, `priority-*` or `type/story` labels the pipeline
    reads. Its body is untrusted text for any reader, as AGENTS.md says of ticket text.
13. **Dry-run.** `--issue dry-run` writes `issue-<stamp>-<action>.json` (`0600`) holding the
    argv lists and the text, in the acceptance directory, and starts no `gh` process and does not call the resolver
    (so the repo slug is the placeholder `OWNER/REPO`). It stores no issue number. It writes
    one `open` file when the threshold is first reached in a streak (`issue.dry_run_for` holds that streak's `red_since`) and one
    `close` file on recovery after such an `open`, and prunes `issue-*.json` to the newest 10.
14. **Tests make no call.** The module is written around an injected runner (default: a thin
    `subprocess.run` wrapper). Tests pass a recording fake and add an autouse guard in the new
    test module that makes any real `subprocess` start of `gh` or `git`, and any socket
    connect, fail the test. The existing acceptance tests run with the default `off`.

15. **Intent before the write; repair from verified facts only.** Before an `issue create`,
    `edit` or `close` the run writes `issue.intent` to `state.json` (`action`, the digest, the
    time). Clear edit/close intent on confirmed success. After create, repeat decision 4's
    lookup as call four and atomically replace intent with the verified number only on a
    match. A lost response, failed verification or missing match leaves intent pending.
    On the next eligible run, after back-off and before any green or below-threshold skip,
    reconcile even without a number. Reuse this lookup for the normal decision: close a
    recovered alert immediately on green; a complete negative clears stale create intent.
    Repair uses the lookup in decision 4
    and nothing else: an issue is adopted only if it was found on GitHub carrying the marker or
    the exact title (a verified fact), and a leftover `create` intent never causes a second
    create when such an issue exists. Nothing is inferred from `state.json` alone, and no
    issue number is trusted without being seen in the lookup. If the lookup is incomplete the
    intent is kept and nothing is written.
16. **Relation to delivery.** The durable (repository, issue, content digest) to run binding,
    its stages, reconciliation and closeout belong to the delivery change (#1434). The alert
    issue is not a delivered issue and creates no such binding: it carries none of the labels
    delivery selects on (decision 12), so `verdict deliver` never picks it. Only the origin
    resolver is shared (decision 7).

## Risks / Trade-offs

- **Public leak** → allowlist plus final guard plus tests that feed secrets, paths and URLs
  through every result field and the origin URL.
- **Wide `gh` token** → fixed verb allowlist, no `gh api`, `--repo` always the origin repo,
  environment tokens stripped; documented because the token cannot be narrowed by Verdict.
- **Runaway writes** → at most 4 calls a run, one write per 30 min on edit, rate-limit
  backoff, one issue at a time.
- **State and GitHub disagree** (manual close, deleted issue, lost `state.json`) → dedup by
  label plus marker or title on every run that needs it; state is a hint. If `state.json` is
  lost while an issue is open and acceptance is green, that issue stays open until the next
  streak adopts and later closes it. Accepted: it is a stale note, not a missed alert.
- **Alert never arrives because the unit still lacks `--issue on`, or because the unit's
  environment cannot reach the `gh` login** → post-merge tasks re-install the unit and run it
  through systemd, not from a shell.
- **Operator closes the issue while still red** → the next run finds no open issue and opens
  a new one. Accepted: red for 3 h still needs attention.
- **Result gap hides a long outage** (decision 2) → doctor already flags a stale result.
- **The `acceptance-red` label is not provisioned** → `label_missing`, nothing filed, doctor warns; post-merge task 2.1 creates it by hand before the unit is switched on.

## Risk class

Slow lane, account risk (an unattended GitHub write under the owner's login). Declared here so the merged design carries it; the build story inherits it. A build pull request is READY only with every required check green on its exact head SHA and an independent review (a different model family from the author) of that same head.

## Security / trust implications

This is the first unattended GitHub write by Verdict, under the owner's wide `gh` login. Controls: opt-in flag, a fixed verb allowlist with `--repo` pinned to `origin`, environment tokens stripped so the stored login is the only credential, an allowlist body plus a guard because the repository is public, no work-signal labels, and no effect on the acceptance result when anything fails (decisions 6 to 9, 12). The issue body is untrusted text for any reader. Without credentials nothing is filed, the category is recorded and doctor warns; acceptance fails open.

## Routing / context / memory implications

None. No routing, eligibility, spend, context or memory path changes. `state.json` gains `red_since`, `last_finished_at` and `issue`; `red_streak`, `alerted` and the email path are untouched.

## ADR impact

The proposed create-time use of `acceptance-red` requires separate operator approval and a write-surface test before enablement. Amendment 1 (#1501) grants no label writes. ADR-052 (issue to PR) is unchanged: this issue carries none of the labels it requires and Verdict never picks an issue on its own.

## Migration Plan

Ship with the flag default `off`. After merge the operator runs
`verdict acceptance install-service` once; the unit then renders `--issue on`. Rollback:
re-run it from a checkout without the flag, or run with `--issue off`. Existing `state.json`
files without the new keys read as "no red_since, no issue, no last_finished_at".

## Open Questions

1. Reopen the most recent closed alert issue instead of opening a new one when a new streak
   starts within, say, 24 h? Default here is a new issue.
2. Is the 5 minute tolerance on the 3 hour threshold acceptable, and should a result gap over
   2 h 5 min restart the streak (default here) or count as red time?
3. Should a host that has never been green file (default here: yes)?
