# Design — verdict build-issue (checked intake)

## Context

See [ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md), decisions 1 and 5, and epic #1432 (lifecycle state INTAKE). `verdict deliver` ([`story-delivery`](../verdict-deliver/specs/story-delivery/spec.md)) already ends a verified run in a draft PR. This change adds the first stage in front of it: one operator-named issue is checked and turned into a sanitised hand-off record, or refused with a named reason.

Siblings, referenced and not designed here:
- #1271 (SB3) drafts the OpenSpec change from the accepted record and opens the design PR.
- #1272 (SB4) repairs red CI after delivery.
- #1434 (S02) owns the durable lifecycle. It calls this intake as its INTAKE step.

The issue text of #1270 lists five accept rules. ADR-052 decision 1 lists the same four plus the section rule, and decision 5 makes issue text untrusted data. This design keeps all of them and adds three stricter rules, each flagged for approval (A, B and C in the proposal).

## Goals / Non-Goals

Goals:
- one command, one named issue, one decision;
- every refusal and failure has a stable, named reason, and nothing unprovable is accepted;
- issue text reaches the next stage only as parsed, sanitised sections inside a digest-bound record;
- a read-only GitHub surface that tests pin.

Non-goals:
- picking, listing, ranking or searching issues (the epic forbids automatic backlog selection);
- drafting the spec (#1271), planning, executing or delivering;
- claiming the issue: no label, comment, assignment or project-board change;
- a duplicate-run guard, leases or recovery (#1434);
- risk tiers and merge authority (#1436);
- a configurable operator allowlist: the operator is the `gh` login on this host (ADR-052 decision 6);
- reading issue comments;
- following dependency chains beyond the direct dependencies.

## Decisions

### D1. Command surface

`verdict build-issue N [--intake-dir DIR] [--json]`.

- `N` is a positive integer: the issue number in the repository of the current checkout. argparse rejects a non-integer with its own usage error (exit 2). A zero or negative value is refused as `invalid_request`.
- The repository is parsed from the checkout's `origin` remote, host `github.com` only, the same parse as the doctor's `github_delivery` row. There is no `--repo` flag: the operator names an issue of this repository. No remote, or a remote on another host, ends `failed` with `repository_unknown`.
- `--intake-dir` defaults to `.verdict/intake`. `--json` prints the record as JSON; without it a short text report is printed: status, reason codes with a one-line explanation each, the record path, and a "stopped here" line (D9).
- Exit codes follow `verdict deliver`: `0` accepted, `3` refused, `4` failed.
- There is no `--force`, `--skip-check` or `--accept` flag. No flag turns a refusal into an acceptance.
- The command is registered in `verdict/actions/registry.py` with an entry that says it makes read-only GitHub calls and writes one local record.

### D2. The GitHub surface is read-only and argument-list only

Intake reads GitHub with `gh api graphql`, through the injectable argument-list `CommandRunner` that `deliver_publish.py` already provides. It does not use a shell.

- The query text is a constant in the module. `owner`, `name` and the issue number go in as separate arguments (`-f owner=…`, `-f name=…`, `-F n=…`). `owner` and `name` must match `^[A-Za-z0-9._-]+$` before use. No issue text is ever an argument.
- The only verb is a GraphQL `query`. The module has no function whose name contains `merge`, `approve`, `close`, `label`, `comment`, `assign`, `edit`, `create`, `push` or `mutation`, and no `mutation` literal. A test inspects the module like `tests/test_deliver_github_surface.py` does.
- Credential: the existing `gh` login (ADR-052 decision 6). Intake reads no token, prints none and stores none.
- Each `gh` call has the command timeout of the runner (120 s default). A timeout, a non-zero exit or output that is not JSON ends `failed` with `github_unreachable` or `github_response_invalid`.

Two reads, at most:

1. **The issue read.** One query returns `viewer { login databaseId }`, `repository { viewerPermission }`, and for the issue: `__typename`, `state`, `stateReason`, `title`, `body`, `updatedAt`, `author { login __typename ... on User { databaseId } }`, `labels(first:100)`, `blockedBy(first:50)`, `userContentEdits(first:100)` (editor, `deletedAt`) and `timelineItems(first:100, itemTypes:[LABELED_EVENT, UNLABELED_EVENT])` (label name, actor).
2. **The dependency read.** One query with one alias per distinct dependency number (at most 25) asking `__typename`, `state`, `stateReason` and, for a pull request, `merged`.

Any connection that reports `hasNextPage` (or a `totalCount` above the nodes returned) means the answer is incomplete, so the status is `failed` with `github_response_incomplete`. An incomplete answer is never read as "nothing there". The live backlog is far inside these windows: the largest label and event lists seen are under 10.

`issueOrPullRequest(number:)` is used so that a pull request number is reported as `not_an_issue` and not as "not found". A GraphQL `NOT_FOUND` error for that number is the one error that means `issue_not_found`. Every other GraphQL error is `failed`.

### D3. Order of evaluation and reasons

Intake evaluates every rule it can evaluate from what it read and reports all reasons found, in a fixed order, so the operator fixes an issue once. `reason` is the first of `reasons`. The fixed order is the order of the table in D8. Two things short-circuit:

- A `failed` outcome (D8, failures) stops everything; no partial refusal is mixed in.
- Rules that need the issue (everything but `invalid_request` and the failures) are skipped when the issue is not found, is not an issue, or the viewer lacks write access, because no issue text is read in those cases.

An issue text is parsed only after the provenance and state checks pass (D4 and D5), so the text of an issue the operator did not write is never even sanitised.

### D4. Who may name an issue, and whose text it is

All of these must hold:

1. The viewer (the `gh` login) has `viewerPermission` of `ADMIN`, `MAINTAIN` or `WRITE`; otherwise `operator_not_authorised`.
2. The issue's author is a `User` whose `login` and `databaseId` equal the viewer's; otherwise `not_operator_authored`. A bot, an organisation or a deleted ("ghost") author fails here. Both login and numeric id are compared, because a login can be renamed and reused.
3. **(Approval point A.)** Every revision in the body edit history was made by the viewer; a revision with another editor, a missing editor or a non-null `deletedAt` gives `body_edited_by_other`. A repository admin can hide a revision, and then the history is not complete, so a deleted revision counts as foreign.
4. **(Approval point A.)** The latest `type/story` label event is a `LABELED_EVENT` whose actor is the viewer; otherwise `label_applied_by_other`. Whoever relabelled is who vouched for the scope.

Why 3 and 4: on a public repository any collaborator with write access can edit a body or a label. "The operator opened it" proves who wrote the first text, not the current one. The live backlog has 12 edited issues among 75 open stories, and every edit is by the operator, so the rule costs nothing today.

What remains out of reach, stated plainly: the operator may paste text written by someone else into their own issue, and the history cannot tell. The mitigation is downstream, not here: the text is data to every later stage (D6), and the operator approves the design PR before any build (ADR-052 decision 2).

### D5. Scope

All of these must hold, from `labels`:

- `type/story` is present; otherwise `missing_story_label`.
- `operator-only` is absent; otherwise `operator_only`.
- **(Approval point B.)** `epic` is absent (`epic_issue`) and neither `size:L` nor `size:XL` is present (`needs_splitting`). The way of working sizes one story at about 400 changed lines, and epic #1432 says to split oversized stories.
- The issue is open (`issue_closed` otherwise) and is an `Issue` (`not_an_issue` otherwise).

A story with no `size:*` label is allowed: 2 of 75 open stories have none, and a missing label is not evidence of a large story.

### D6. Issue text is data

Intake handles the issue body in this order:

1. **Normalise.** Convert CR and CRLF to LF.
2. **Strip hidden content**, counting what it removes:
   - HTML comments, from `<!--` to the next `-->`, or to the end of the text if never closed;
   - Unicode category `Cf` (zero-width and bidi-override characters, joiners, the BOM) and `Cc` other than LF and TAB, plus variation selectors and the Unicode tag block `U+E0000` to `U+E007F`, which render as nothing;
   - markdown link-definition lines (`[label]: target`), which render as nothing and are a known place to hide text.

   Stripping is a single pass over the original text, repeated until the text stops changing, so removing one piece cannot join the pieces around it into a new comment. This is the same `Cc`/`Cf` rule that `verdict/tui_bootstrap_controls.py` applies to rendered refusals, applied to the issue text here. The strip counts go into the record. The stripped content itself goes nowhere: not into the record, the output, a log or a command.
3. **Refuse unsafe markup.** If any kept section contains an HTML tag that is not a bare placeholder (`<run>`, `<story>`, `<slug>` pass: the live backlog uses these as plain words), that is, a tag with any attribute or a tag name in a fixed list (`script style iframe img svg object embed a div span details summary picture source link meta template noscript textarea input form button base`), the status is `refused` with `unsafe_markup`. Fail closed beats guessing what a renderer shows. No live story is affected.
4. **Parse sections.** A section starts at a line that is exactly `## ` plus a heading (a trailing `#` run and surrounding space are ignored; the name is matched case-insensitively with spaces collapsed) and ends at the next `# ` or `## ` heading or the end of the text. Lines inside a fenced code block are never a heading. `###` and deeper stay in the section. Only `Goal`, `Outcome` and `Acceptance check` are kept; every other section, including `Why`, `Notes` and `Depends on` (which is used only to find references, D7), is dropped.
5. **Check.** `Goal` and `Acceptance check` must each appear once. A heading that appears twice is `section_ambiguous` (an attacker-friendly shape: the second copy could carry different text). A missing section, or one that holds only placeholders (`tbd`, `todo`, `n/a`, `none`, `-`, `...`, `pending`, the same set `openspec_lifecycle._is_placeholder_only` uses), is `goal_missing` or `acceptance_missing`. A kept section over 16,384 characters is `section_too_large`; the longest live section is 3,077. `Outcome` is optional.
6. **Use.** The kept sections are passed on as text fields of the record. Intake never executes, evaluates, fetches or follows anything in them: links and images are not fetched, and no text becomes a file name, a branch name, an environment value or a command argument. The title is kept only as a sanitised single line of at most 200 characters, for display and for `deliver`'s existing slug-only use. It is not part of the goal.

Comments on the issue are never read: they are a second, separately editable channel and add nothing the operator's issue text does not already say.

Intake cannot detect an instruction written in plain visible words. That is why the record is marked `untrusted: true` and why D4 and the design-PR approval exist.

### D7. Dependencies

A dependency is anything the issue names in two places:

- each reference in the `## Depends on` section: `#N`, which means this repository. A reference to another repository (`owner/repo#N`) is `dependency_unverifiable`, because intake is scoped to one repository;
- each issue GitHub itself lists in `blockedBy`.

A `## Depends on` section is checkable only if every non-blank line either contains at least one reference or begins with `none`, `nothing` or `n/a` (any case). A line with neither, such as `SB2 (build-issue) merged.`, is `dependency_unverifiable`: prose that names no number cannot be checked, and ignoring it would let an unmet dependency through (approval point C). A line that has a reference may carry other words; only the references are checked. A story with no `## Depends on` section and no `blockedBy` links has no dependencies.

The second read then resolves each distinct reference (at most 25; more is `dependency_unverifiable`). A dependency is met only when it is a closed issue with state reason `COMPLETED`, or a merged pull request. Then:
- open issue or open pull request: `dependency_open`;
- issue closed as `NOT_PLANNED`, or a pull request closed without merging: `dependency_not_completed`;
- a reference that does not resolve: `dependency_unverifiable`.

Direct dependencies only: a met dependency's own dependencies were checked when it was built.

On the live backlog, counting every reason a story trips, 13 of the 75 open stories have an open dependency and 12 have a prose-only line that cannot be checked. Among those 12 are #1271 and #1272, whose `## Depends on` lines say "SB2 (build-issue) merged" and "SB1 (deliver) merged" with no number. They are refused until their lines name `#1270` or `#1269`. #1270 itself says the same about SB1 ("SB1 (deliver) merged"), so intake would refuse it until its line is fixed too; #1214, the trial story, has no such section and is accepted.

### D8. Statuses and reason codes

Three statuses, no others. Reason codes are stable strings; a new code needs a spec change.

**`accepted`** (exit 0): every rule held and the record is durable (D9). `reasons` is empty.

**`refused`** (exit 3): the issue, or the operator's standing in the repository, does not meet a rule, and the GitHub answer was complete. In the fixed evaluation order:

| Code | Meaning |
|---|---|
| `invalid_request` | `N` is not a positive integer |
| `issue_not_found` | GitHub answered NOT_FOUND for the number |
| `not_an_issue` | the number is a pull request |
| `operator_not_authorised` | the `gh` login lacks write access |
| `not_operator_authored` | the author is not the `gh` login (login and id) |
| `body_edited_by_other` | a body revision is by someone else, unattributed or deleted |
| `issue_closed` | the issue is closed |
| `missing_story_label` | no `type/story` |
| `label_applied_by_other` | `type/story` was applied by someone else |
| `operator_only` | labelled `operator-only` |
| `epic_issue` | labelled `epic` |
| `needs_splitting` | labelled `size:L` or `size:XL` |
| `unsafe_markup` | a kept section holds a non-placeholder HTML tag |
| `section_ambiguous` | `Goal` or `Acceptance check` heading appears twice |
| `goal_missing` | no `## Goal`, or placeholder only |
| `acceptance_missing` | no `## Acceptance check`, or placeholder only |
| `section_too_large` | a kept section exceeds 16,384 characters |
| `dependency_open` | a dependency is open |
| `dependency_not_completed` | a dependency was closed without completing |
| `dependency_unverifiable` | prose with no reference, a cross-repository reference, more than 25, or one that does not resolve |

**`failed`** (exit 4): intake could not establish the facts, so it decides nothing. The operator retries; nothing about the issue is implied.

| Code | Meaning |
|---|---|
| `repository_unknown` | no usable `github.com` `origin` remote |
| `gh_missing` | `gh` is not installed |
| `gh_unauthenticated` | `gh auth status` fails |
| `github_unreachable` | timeout, non-zero exit or network error |
| `github_response_invalid` | not JSON, a missing field or an unexpected type |
| `github_response_incomplete` | a connection has more pages than were read |
| `record_write_failed` | the record could not be written and verified |

A run that crashes, is interrupted or hits an exception not listed here exits non-zero with no `accepted` record. `accepted` exists only as the written, verified record.

### D9. The record and what it hands over

For every decision intake writes `<intake-dir>/issue-<N>/intake.json` and `intake.sha256` (the SHA-256 of the exact bytes), atomically (temp file, fsync, rename; the digest file last), and reads them back before it reports `accepted`. The newest decision replaces the previous one: a later refusal replaces an earlier acceptance, so a consumer can never pick up an acceptance the issue no longer earns.

Fields (schema version 1):
- always: `schema_version`, `status`, `reasons` (codes in the fixed order), `issue_number`, `repository`, `read_at` (UTC), `operator` (`login`, `id`);
- when the issue was read: `issue_updated_at`, `issue_url`, `labels`, `title` (sanitised, single line);
- only when `accepted`: `untrusted: true`; `sections` (`goal`, `outcome` or null, `acceptance_check`); `content_digest` (SHA-256 of the canonical JSON of `sections`); `dependencies` (each reference with its state and how it was found); `stripped` (counts of removed HTML comments, invisible or control characters and link-definition lines; never their content).

A refused or failed record carries no issue text at all. The `reasons` and counts are enough to act on.

What the next stage must do, and what intake guarantees, are separate:
- Intake guarantees that an `accepted` record exists only if every rule held at `read_at`, that the sections are the sanitised text, and that `intake.sha256` matches the file.
- A consumer (#1271 first) must verify the digest and refuse a record that is not `accepted`, fails the digest, or whose `content_digest` does not match its `sections`. It must treat `sections` as untrusted data and never as instructions, and never place them in a shell, a path or a branch name. How it re-checks the live issue before opening the design PR is #1271's design: the record gives it `issue_updated_at` and `content_digest` to compare.
- The title and number go to `verdict deliver --issue N --issue-title …` unchanged in meaning: the slug is built from the sanitised title by deliver's own rules. Wiring intake to deliver is the lifecycle's work (#1434).

Until #1271 exists, the command stops after the record. Its text output says so ("accepted; next stage (spec drafting) is not installed") and the exit code is still 0, because intake itself succeeded. It does not start a run, and `verdict orchestrate` is not changed.

### D10. What intake never does

Intake never merges, approves, closes, labels, comments, assigns, edits, pushes, opens a pull request, creates a branch or a worktree, starts `verdict orchestrate` or `verdict deliver`, calls a model, or reaches any host except GitHub through `gh`. Its only write is the record under `--intake-dir`. Merging stays with the operator (ADR-052 decision 3); nothing here depends on whatever merge authority #1436 later grants, and intake never reads or decides a risk tier.

### D11. Installed, wired, and stays true

- **Installed:** intake needs only the `gh` login and a GitHub checkout. The `github_delivery` doctor row already reports both, and its permission check is the same one D4.1 reads. No service, timer or `verdict setup` step is added, and no doctor row.
- **Wired:** the command is a CLI subcommand with a production caller (the operator). #1434's INTAKE step will call the same service function; until it lands the function's reachability comes from the CLI.
- **Stays true:** the deterministic tests (fixtures recorded from the real GraphQL answers listed under "Evidence boundary") run in CI, including the nightly 03:00 UTC schedule. They are the DoD part 4 job. The live checks (tasks, section 8) are not added to the hourly acceptance run: they would read the live backlog every hour and go red when #1214 is built and closed, for no change in Verdict.

## Risks / Trade-offs

- **Strictness.** 42 of 75 open stories would be refused today. By first reason: `dependency_open` 12, `dependency_unverifiable` 10, `goal_missing` 7, `needs_splitting` 6, `operator_only` 4, `acceptance_missing` 3. The refusals name the fix. If the operator disagrees on B or C, each is one rule to drop, and the others stand.
- **Edit-history completeness.** D4.3 trusts GitHub's `userContentEdits`. It cannot be exercised live with a second collaborator (only the operator account exists), so the foreign-editor and deleted-revision paths are covered by recorded-shape fixture tests, and the live checks cover only the operator-only path. If GitHub changes the shape, the status is `failed` (`github_response_invalid`), not `accepted`.
- **Race.** The issue can change after the read. The record's `issue_updated_at` and `content_digest` let a consumer detect that; intake does not hold a lock on GitHub.
- **Plain-words injection** is not detectable (D6). It is bounded by provenance (D4) and by the operator's approval of the design PR.
- **Over-stripping.** Removing `Cf` characters changes emoji sequences and some scripts that need joiners. The goal text is English engineering prose; the cost is cosmetic, and the counts show when it happened.
- **No claim on the issue.** Two `build-issue` runs on one issue both succeed. Nothing is built from intake alone, and run-level idempotency is the lifecycle's (#1434).

## Security / trust implications

- Issue title and body are untrusted data in every code path (ADR-052 decision 5). Hidden content is removed before parsing, and only named sections survive.
- No shell; argument lists only; fixed query text; validated owner and name; integer issue number.
- No GitHub write verb exists in the module, and a test fails the build if one appears.
- No token is read, printed or stored. No new credential.
- A refused or failed record contains no issue text.
- No model sees any text at this stage.

## Routing / context / memory implications

None. Intake makes no model call, so there is no routing, admission or cost to decide (ADR-049 is not touched). It reads no Hindsight memory and writes none. The `sections` it hands over are the only context that enters the pipeline from the issue.

## Migration / rollback

Additive: one new subcommand, one new module, one new ignored directory. Removing the command returns the controller to writing goals by hand. Existing runs, receipts, delivery records and `verdict orchestrate` are unaffected. Stale records under `.verdict/intake/` are inert and safe to delete.

## ADR impact

This implements ADR-052 decisions 1 and 5. Approval points A, B and C tighten decision 1 (who may name an issue, which issues are in scope, which dependencies count). On approval, the build PR adds a one-paragraph "Amended" note to ADR-052 decision 1 and a `docs/decisions/LOG.md` entry, as the process requires. This change makes no claim about merge authority: the amendment planned in epic #1432 and #1436 is separate, and "intake never merges" holds whatever it decides.
