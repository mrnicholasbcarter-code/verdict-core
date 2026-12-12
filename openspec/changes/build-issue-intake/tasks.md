# Tasks — verdict build-issue (checked intake)

Build starts only after the operator approves this design (slow lane). Tasks 1 to 7 are build tasks with a verify line each. Section 8 holds the live checks, run after the build PR merges and installs.

## 1. Request, repository and GitHub reads

- [ ] 1.1 `verdict build-issue N [--intake-dir DIR] [--json]` parser and dispatch, with no repository, force, skip-check or accept option. Register the action in `verdict/actions/registry.py`. Verify: parser test listing the option set; `N=0` is `refused` `invalid_request` with the fake runner never called; no number is a usage error.
- [ ] 1.2 Repository from the `origin` remote, `github.com` only, owner and name validated against `^[A-Za-z0-9._-]+$`; reuse the existing remote parse. Verify: tests for ssh and https remotes, no remote, another host and a hostile name, each ending `failed` `repository_unknown` with no query sent.
- [ ] 1.3 The issue read and the dependency read as fixed GraphQL query constants run through the injectable argument-list runner; `gh_missing`, `gh_unauthenticated`, `github_unreachable`, `github_response_invalid` and `github_response_incomplete` (any `hasNextPage` or `totalCount` above the nodes). Verify: table-driven tests with recorded response shapes, covering timeout, non-zero exit, non-JSON, a missing author, labels that are not a list, and a connection with another page.
- [ ] 1.4 `issueOrPullRequest` mapping: NOT_FOUND is `issue_not_found`, a pull request is `not_an_issue`, any other GraphQL error is `failed`. Verify: tests for each.

## 2. Who and whose text

- [ ] 2.1 Operator and provenance rules: write permission, author login and numeric id, body edit history (foreign, unattributed or deleted revision), latest `type/story` label event actor. No issue text is read when permission, existence or type fails. Verify: tests for every refusal in the provenance scenarios, including same login with a different id, a bot author, a ghost author, a hidden revision, and a label removed after being applied; a test that the sanitiser is never called on these paths.

## 3. Scope

- [ ] 3.1 Scope rules: closed, `type/story` missing, `operator-only`, `epic`, `size:L`, `size:XL`; no `size:*` label is allowed. Verify: one test per reason, and a test that no size label is accepted.

## 4. Issue text as data

- [ ] 4.1 Sanitiser: CR and CRLF, HTML comments including unclosed ones, `Cf` and `Cc` characters, variation selectors, tag characters, link-definition lines, repeated to a fixed point; counts only, never content. Verify: unit tests for each class, for the pass that would rejoin `<!` and `--`, and a property test (at most 200 generated cases) that the output never contains `<!--` or a removed class.
- [ ] 4.2 Section parser: fenced code, `###` subheadings, case and spacing of headings, `Goal`, `Outcome` and `Acceptance check` kept, all else dropped; ambiguous, missing, placeholder and oversized sections. Verify: tests for each scenario in the spec, plus the 75 current open stories parsed from a recorded fixture with the expected accepted, refused and reason counts from the proposal.
- [ ] 4.3 Unsafe markup rule with the fixed tag list and the bare-placeholder allowance. Verify: tests for `<script>`, `<img src=x>`, an attribute on a placeholder, and `<run>` and `<slug>` passing.
- [ ] 4.4 No issue text reaches a command, path, branch name or environment. Verify: a fake-runner test with shell metacharacters in title, body and labels that asserts every recorded command is a list of strings with none of that text.

## 5. Dependencies

- [ ] 5.1 Dependency extraction and resolution: `#N` references, blocked-by links, the checkable-line rule, cross-repository references, the 25-reference limit, and the met, open, not-completed and unresolved states. Verify: tests for each scenario, and for a `None; preparation only.` line.

## 6. Statuses, record and hand-off

- [ ] 6.1 Fixed reason order, `reasons` and `reason`, `failed` that never mixes in refusals, and exit codes `0`, `3` and `4`. Verify: a test with three simultaneous refusals checking order, and one asserting that an unexpected exception exits non-zero with no accepted record.
- [ ] 6.2 Atomic `intake.json` and `intake.sha256`, read-back verification, replacement of an earlier decision, no issue text in refused or failed records, and `record_write_failed`. Verify: tests for a verifying accepted record, a refusal replacing an acceptance, a refused record scanned for the fixture's text, an interrupted write and a tampered file.
- [ ] 6.3 A verifier function for consumers (digest, status, `content_digest`) and the "next stage not installed" text. Verify: tests that tampering with the file, the status or the sections each fail verification, and a test that an accepted run creates no run directory, branch, worktree or pull request.
- [ ] 6.4 Hand-off contract for #1271, written as a short section in the build PR's docs, naming the verifier function and the rule that the sections are data. Verify: a docs check that the contract text names the function that exists.

## 7. Never-does tests, docs and gates

- [ ] 7.1 Surface test in the style of `tests/test_deliver_github_surface.py`: no merge, approve, close, label, comment, assign, edit, create, push or mutation name or literal in the module, and no import of a model client, `deliver`'s publish step or `orchestrate`. Verify: the test fails when a banned verb is added (mutation check).
- [ ] 7.2 `.gitignore` entry for `.verdict/intake/`, `docs/CLI_REFERENCE.md` entry, one-paragraph "Amended" note on ADR-052 decision 1 and a `docs/decisions/LOG.md` entry. Verify: the docs-drift and lint gates pass.
- [ ] 7.3 Full gate run: `scripts/check_lint_gates.py`, the full suite under the shared lock (`flock /tmp/verdict-full-suite.lock`), `openspec validate build-issue-intake --strict` and the vendored validator. Verify: all exit 0, with the output attached to the build PR.

## 8. Live checks

Run against the real repository and the real `gh` login after the build PR merges and the installed `verdict` is updated. They make read-only GitHub calls and no model call. They are not added to the hourly acceptance run (design D11).

- [ ] 8.1 (post-merge) `verdict build-issue 1214 --json` on the installed binary exits 0 with `accepted`, and `sha256sum` of `intake.json` equals `intake.sha256`. Evidence: command output and the record in the closeout.
- [ ] 8.2 (post-merge) Refusals on real issues: #1248 gives `operator_only`, #1461 gives `goal_missing`, #1430 gives `dependency_open` while #1425 is open, all with exit 3. If the live state of an issue has changed by then, name the replacement issue in the closeout. Evidence: three outputs.
- [ ] 8.3 (post-merge) Number classes on the real repository: a pull request number (#1469) gives `not_an_issue`, and `999999` gives `issue_not_found`. Evidence: two outputs.
- [ ] 8.4 (post-merge) Provenance live view: `verdict build-issue 1214 --json` shows the operator login and id equal to `gh api user`, and the record lists no foreign editor. The foreign-editor and hidden-revision paths cannot be reproduced live with one account, so they stay covered by the fixture tests of 2.1; the closeout says so. Evidence: output and the note.
- [ ] 8.5 (post-merge) Fail closed live: with `GH_TOKEN` set to an invalid value, `verdict build-issue 1214` exits 4 with `gh_unauthenticated` (or `github_unreachable`), and `intake.json` for 1214 is a `failed` record that holds no issue text. Evidence: output and the record.
- [ ] 8.6 (post-merge) Nothing written, nothing started: record the issue's `updatedAt`, labels and comment count and the repository's open pull request list before and after the runs in 8.1 to 8.5. They are identical, and no run directory or branch was created. Evidence: the two snapshots.
- [ ] 8.7 (post-merge) Hidden-text check on a scratch issue the operator creates and closes at the end (labelled `type/story`, with a Goal that holds an HTML comment and a zero-width joiner): intake accepts on the visible text, the record holds neither hidden part, and `stripped` counts them. Evidence: the record and the issue link.
- [ ] 8.8 (post-merge) Doctor and docs: `verdict doctor` still reports `github_delivery` healthy, and the CLI reference lists `build-issue`. Evidence: output.
