# Design — verdict build-issue (checked intake)

## Context

See [ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md), decisions 1 and 5, and epic #1432 (lifecycle state INTAKE). `verdict deliver` ([`story-delivery`](../verdict-deliver/specs/story-delivery/spec.md)) already ends a verified run in a draft PR. This change adds the first stage in front of it: one operator-named issue is checked and turned into a sanitised hand-off record, or refused with a named reason.

Siblings, referenced and not designed here:
- #1271 (SB3) drafts the OpenSpec change from the accepted record and opens the design PR.
- #1272 (SB4) repairs red CI after delivery.
- #1434 (S02) owns the durable lifecycle: the `(repository, issue, content_digest)` to run binding, the stages, reconciliation and closeout. It calls `verify_intake` as its INTAKE step.
- Delivery owns the shared origin resolver and the per-repository Verdict home that intake consumes (D1).

The issue text of #1270 lists five accept rules. ADR-052 decision 1 lists the same four plus the section rule, and decision 5 makes issue text untrusted data. This design keeps all of them and adds three stricter rules, each flagged for approval (A, B and C in the proposal).

## Goals / Non-Goals

Goals:
- one command, one named issue, one decision;
- every refusal and failure has a stable, named reason, and nothing unprovable is accepted;
- issue text reaches the next stage only as parsed, sanitised sections inside a digest-bound record;
- a read-only GitHub surface that tests pin;
- authorization before text: issue text is requested only after the operator's standing and the issue's provenance and scope are established;
- an accepted record that is immutable and can never be consumed once a newer decision exists.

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

`verdict build-issue N [--json]`.

- `N` is a positive integer: the issue number in the repository of the current checkout. argparse rejects a non-integer with its own usage error (exit 2). A zero or negative value is refused as `invalid_request`.
- The repository comes from the shared origin resolver that delivery owns (the `deliver-hands-off` design; #1434 consumes the same one). Intake does not parse remotes of its own. The resolver's contract, which intake relies on, is: `github.com` only, an owner and name that match `^[A-Za-z0-9._-]+$`, and one named failure when it cannot answer. That failure is `failed` with `repository_unknown`. There is no `--repo` flag: the operator names an issue of this repository.
- The record directory is under the per-repository Verdict home that the same shared resolver names, never under the current working directory. This is the **one authoritative log** for an issue (D9). No flag moves it: there is no `--intake-dir`, and argparse rejects it as an unknown option (exit 2, before any GitHub call and before any record). A second log for the same issue would let a newer refusal land where no consumer looks, leaving an older acceptance as the newest entry the consumer sees. The home is derived only from the shared resolver, which honours `VERDICT_HOME` for every Verdict component alike; no argv value reaches it. The Python entry points (`run_intake`, `verify_intake`, `recheck_eligibility`) take `home` as an explicit, required argument so a test can pass a temporary directory. A test-injected home is a separate world that production code cannot reach: only the action layer calls them with a home, and it takes that home from the resolver. `recheck_eligibility`'s `expected` value holds a `seq` and a digest, never a path, so a caller cannot point a recheck at a different log than the one intake wrote.
- `--json` prints the decision as JSON; without it a short text report is printed: status, reason codes with a one-line explanation each, the record path, and a "stopped here" line (D9).
- Exit codes follow `verdict deliver`: `0` accepted, `3` refused, `4` failed.
- There is no `--force`, `--skip-check` or `--accept` flag. No flag turns a refusal into an acceptance.
- The command is registered in `verdict/actions/registry.py` with an entry that says it makes read-only GitHub calls and writes local records.

### D2. The GitHub surface is read-only, argument-list only, and staged so authorization comes before issue text

Intake reads GitHub with `gh api graphql`, through the injectable argument-list `CommandRunner` that `deliver_publish.py` already provides. It does not use a shell.

- Each query text is a constant in the module. `owner`, `name` and the issue number go in as separate arguments (`-f owner=…`, `-f name=…`, `-F n=…`). No issue text is ever an argument.
- The only verb is a GraphQL `query`. The module has no function whose name contains `merge`, `approve`, `close`, `label`, `comment`, `assign`, `edit`, `create`, `push` or `mutation`, and no `mutation` literal. A test inspects the module like `tests/test_deliver_github_surface.py` does.
- Credential: the existing `gh` login (ADR-052 decision 6). Intake reads no token, prints none and stores none.
- Each `gh` call has the command timeout of the runner (120 s default). A timeout, a non-zero exit or output that is not JSON ends `failed` with `github_unreachable` or `github_response_invalid`, with two exceptions, each bound to one read (see "Classifying a `gh` answer" below): in the standing read, a sole number-specific `NOT_FOUND`, which wins over the non-zero exit; in the dependency read, a body that meets the predicate of rule 4 (each named alias distinct, present and null), which is a dependency that does not resolve.

Four reads at most, each made only if the one before it passed. None of the first two requests the issue's `title` or `body`, or any comment:

1. **Standing read.** `viewer { login databaseId }`, `repository { viewerPermission }`, and for the number only `__typename`, `state` and `author { login __typename ... on User { databaseId } }`. This decides `operator_not_authorised`, `issue_not_found`, `not_an_issue` and `not_operator_authored`. If any of them holds, intake stops: no further read is made, so no issue text, label or edit history is retrieved for an issue the operator is not entitled to name.
2. **Metadata read.** The same viewer, permission, author and `state` again, so that every comparison has both sides, plus for the issue: `stateReason`, `updatedAt`, `labels(first:100)`, `blockedBy(first:50)` (each node's `number` and `repository { nameWithOwner }`), `userContentEdits(first:100)` (editor and `deletedAt` only, not the revision text) and `timelineItems(first:100, itemTypes:[LABELED_EVENT, UNLABELED_EVENT])` (label name and actor). **Before it evaluates any D4 or D5 rule, intake compares this snapshot with the standing snapshot** (the viewer's `login` and `databaseId`, `viewerPermission`, the author and `state`) and re-applies the standing rules to it: the viewer must still have write access, still be the author, and the issue must be in the state the standing read saw. A difference from the standing snapshot is not a refusal: it is `failed` with `issue_changed_during_read`, and the decision names the kinds (`operator`, `permission`, `author`, `state`). Only then does it decide the provenance and scope reasons of D4 and D5. If any holds, intake stops: the text of an issue that is `operator-only`, an epic, too large or edited by someone else is never retrieved.
3. **Text read.** One query returns `title` and `body` together with a fresh copy of everything the earlier reads decided on: the viewer's `login` and `databaseId`, `viewerPermission`, the author, `state`, `stateReason`, `updatedAt`, `labels`, the label events, `blockedBy` (number and repository of each node), and the edit history's editors, deletion marks and count. Because it is one query, the text and the state it was read under are one snapshot. Intake compares that snapshot with the metadata read and, separately, with the standing read, and re-applies the standing rules to it (write access, authorship, state), **before** it looks at the text. Comparing with the standing read matters when the metadata and text snapshots agree with each other and both differ from the standing one: for example write access at the standing read, `READ` at the metadata read and `READ` again at the text read. That drift is caught at the metadata comparison, before any text is requested, and the text-stage comparison with the standing read is the second line of defence if the metadata read was skipped by a code path. If anything differs, the issue changed between reads: the status is `failed` with `issue_changed_during_read`, the decision names which kinds changed (`operator`, `permission`, `author`, `state`, `body_edit`, `labels`, `blockers`) and no more, and the retrieved text is discarded unparsed. It is never sanitised, parsed, recorded, logged or retained, whoever made the change. If the snapshot differs because of a revision by anyone but the operator, that is still `failed` and not `refused`: intake did not know of that edit when it decided to ask for the text, and a refusal is only for what the metadata read established. This is how the two cases differ: a foreign edit already present at the metadata read is `refused` with `body_edited_by_other` and the text is never requested; a foreign edit that appears only after it is `failed` with `issue_changed_during_read` (changed kind `body_edit`) and the operator re-runs, which then refuses it at the metadata read. If the snapshot is unchanged, the text is parsed (D6).

So the order is: standing read (write authorization established) -> metadata read (compared with standing, standing rules re-applied, then provenance and scope) -> text read (compared with both, standing rules re-applied, then parsed). Write authorization is therefore revalidated before the text is requested, not only compared for equality afterwards.
4. **Dependency read.** One query with one alias per distinct dependency **identity** (D7; at most 25), asking `__typename`, `number`, `repository { nameWithOwner }`, `state`, `stateReason` and, for a pull request, `merged`. Aliases are positional (`d0`, `d1`, ...) and never taken from issue text. The answer for an alias is accepted only if its `number` and `repository` equal the identity that was asked for; any other answer leaves that dependency unresolved (`dependency_unverifiable`).

Any connection that reports `hasNextPage` (or a `totalCount` above the nodes returned) means the answer is incomplete, so the status is `failed` with `github_response_incomplete`. An incomplete answer is never read as "nothing there". The live backlog is far inside these windows: the largest label and event lists seen are under 10.

`issueOrPullRequest(number:)` is used so that a pull request number is reported as `not_an_issue` and not as "not found". In the standing read, a GraphQL `NOT_FOUND` that is the sole error for that number is the one answer that means `issue_not_found`. Every other GraphQL error is `failed`, except, in the dependency read, a body that meets the predicate of rule 4 below, whose aliases are `dependency_unverifiable`.

**Classifying a `gh` answer.** `gh api graphql` exits non-zero for any GraphQL error, including `NOT_FOUND`, and still writes the whole JSON body to stdout (checked on 2026-12-12 with number 999999: exit 1, `data.repository.issueOrPullRequest` null, one error of type `NOT_FOUND` with path `["repository","issueOrPullRequest"]`, viewer and permission present). So the exit status alone cannot tell "GitHub could not be reached" from "GitHub answered that the number does not exist". Intake decides in this order, using the runner's `returncode`, `stdout` and `stderr`:
1. The command timed out or could not be run: `failed`, `github_unreachable`.
2. `stdout` is not JSON: `failed`, `github_unreachable` if the exit was non-zero, `github_response_invalid` if it was zero.
3. **Standing-read `NOT_FOUND` wins.** This applies to the standing read only: never to the metadata, text or dependency read. It matches only when **exactly one** error is present (`errors` is a list of length 1), that error has type `NOT_FOUND` and path exactly `["repository","issueOrPullRequest"]`, `data.repository.issueOrPullRequest` is present and `null`, and `data.viewer` and `data.repository.viewerPermission` are present. Then the answer is `issue_not_found` (a refusal), whatever the exit status was. The non-zero exit is gh's normal way of reporting that error, not a transport failure, and the body is the specific, structured and complete answer from GitHub; if the exit status won, `issue_not_found` could never be reported. The predicate is "exactly one error", not "every error matches": two errors that each look like the number-specific one, even identical ones, are not the sole-error answer GitHub gives for a missing number, and are not this case. The match is that narrow so the win cannot hide anything else: an error at another path (for example `["repository"]`, an unreadable or inaccessible repository), an error of another type, any second error (identical or not), an `issueOrPullRequest` that is missing or not `null`, or a missing viewer or permission is not this case, and the answer is classified by rule 5 or 6.
4. **A dependency alias's own `NOT_FOUND` (dependency read only).** gh reports a dependency that does not resolve the same way it reports a missing number (checked on 2026-12-12 with `d0` an existing issue and `d1` number 999999: exit 1, `d0` resolved, `d1` `null`, one error of type `NOT_FOUND` with path `["repository","d1"]`). The rule matches only when `data.repository` is present and `errors` is a non-empty list, every error has type `NOT_FOUND` and a path of exactly `["repository", alias]`, the aliases so named are pairwise distinct and each is an alias the query asked, and each is present and `null` in `data.repository`. The aliases are pairwise distinct, so two errors at the same alias path never match, identical or not, even when that alias is explicitly `null`. The exit status is not consulted: these errors are per-dependency answers, not a failed read. Each named alias is unresolved (`dependency_unverifiable`, D7, a refusal) and the other aliases are validated as in rule 7. **Which rule governs a non-zero exit in the dependency read:** if the body matches this rule, rule 4 governs it and the exit is not `github_unreachable`; for any other non-empty `errors` rule 5 governs it, and for no errors rule 6. The exception of rule 3 (the `NOT_FOUND` beats the exit status for the issue number) is **not** applied to the dependency read, and rule 4 is never applied to the standing read, so the two cannot both fire: rule 3 is bound to the standing stage, rule 4 to the dependency stage, and a body that holds any error outside the rule's own pattern matches neither and falls to rule 5.
5. Any other non-empty `errors` (present, and not `null` or an empty list) is `failed`: `github_unreachable` when the exit was non-zero (which is how gh reports every one of them), `github_response_invalid` when it was zero. In the metadata, text and dependency reads a `NOT_FOUND` for the number is not `issue_not_found`: the issue was found by the standing read, so it is an error like any other there. In the dependency read, every body that rule 4 does not match ends the whole read `failed` here, and no dependency is classified from it: an error of another type or at another path, an alias that was not asked, an alias that is absent or not `null`, any alias named by two or more errors (identical or not, null or not), a missing `data.repository`, or a rule-4 error together with any such error.
6. Non-zero exit, `stdout` is JSON, and `errors` is absent, `null` or empty: `failed`, `github_unreachable`. The exit status says gh failed and the body names no GraphQL cause, so the body is not trusted as data, in any of the four reads. This is the only branch for a non-zero exit with parseable JSON and no `errors`.
7. Exit 0 and no `errors`: the body is validated for required fields and incomplete connections as described above.

### D3. Evaluation tiers and reasons

Rules are evaluated in three tiers, matching the reads of D2. Within a tier intake evaluates every rule and reports all reasons found, in the fixed order of the table in D8, so the operator fixes an issue once. `reason` is the first of `reasons`. A tier that produces any reason ends the run as `refused`; the next tier is not read.

- **Tier 1, standing** (standing read, revalidated at every later read): `invalid_request`, `issue_not_found`, `not_an_issue`, `operator_not_authorised`, `not_operator_authored`. If `N` is invalid, no GitHub call is made at all.
- **Tier 2, metadata** (metadata read): `body_edited_by_other`, `issue_closed`, `missing_story_label`, `label_applied_by_other`, `operator_only`, `epic_issue`, `needs_splitting`.
- **Tier 3, text and dependencies** (text read, then dependency read): `unsafe_markup`, `markup_ambiguous`, `section_ambiguous`, `goal_missing`, `acceptance_missing`, `section_too_large`, `dependency_open`, `dependency_not_completed`, `dependency_unverifiable`. The dependency read is made even when a text reason was found, provided the Depends on section could be parsed, so one run reports both; it is skipped only when the section is ambiguous or the markup is ambiguous (`markup_ambiguous`), because then the Depends on section cannot be read reliably.

So a combined refusal can mix reasons only within a tier. An `operator-only` story is reported as `operator_only` (with any other tier 2 reasons) and its text is never retrieved, so it is never also reported as `goal_missing`.

A `failed` outcome (D8, failures) stops everything; no partial refusal is mixed in. Text is requested only after tiers 1 and 2 pass, and parsed only after the text snapshot matches the metadata read (D2), so the text of an issue the operator did not write or may not name is never requested, and text read under a changed state is never parsed.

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
2. **Strip hidden content, Markdown-aware**, counting what it removes. The order matters, because what is code decides what is a comment:
   1. Remove the invisible set first: Unicode category `Cf` (zero-width and bidi-override characters, joiners, the BOM) and `Cc` other than LF and TAB, plus variation selectors and the Unicode tag block `U+E0000` to `U+E007F`, which render as nothing. A hidden character can then no longer split a fence marker, a backtick run or `<!--`.
   2. Classify Markdown code the way CommonMark does: a **fenced block** opens on a line of up to three spaces then three or more backticks or tildes, and closes on a line of the same character and at least that many; an **inline code span** is a backtick run closed by a run of the same length in the same paragraph. Text in code is literal: a `<!--` there is not a comment, is never stripped and is not counted. The section parser (step 4) uses this same classification, so the sanitiser and the parser cannot disagree about what is code.
   3. Outside code, remove each HTML comment, from `<!--` to the next `-->`, and each markdown link-definition line (`[label]: target`), both of which render as nothing and are known places to hide text.
   4. **Refuse what cannot be classified.** The status is `refused` with `markup_ambiguous`, and nothing is stripped or parsed, when the body holds `<!--` that is: outside code with no `-->` after it (an unclosed comment; the old rule ran it to the end of the text, which could swallow a later `## Depends on`); inside a fenced block that never closes; on a line indented by four or more spaces or a tab (whether it is code depends on list context); after a backtick run that no run of the same length closes in that paragraph; or in a comment whose span from `<!--` to `-->` contains a fence line. Fail closed beats guessing what a renderer shows. `markup_ambiguous` is the only reason of its tier: no section is parsed, so no other text or dependency reason can be reported with it.
   5. Repeat steps 2 to 4 on the output until the text stops changing, so removing one piece cannot join the pieces around it into a new comment, fence or code span. More than 8 passes is `markup_ambiguous`. When it stops, no `<!--` remains outside code.

   The strip counts go into the record. The stripped content itself goes nowhere: not into the record, the output, a log or a command. The `Cc`/`Cf` rule is the one `verdict/tui_bootstrap_controls.py` applies to rendered refusals, applied to the issue text here. A `markup_ambiguous` decision has no `stripped` counts, because the sanitiser did not finish.
3. **Refuse unsafe markup.** If any kept section contains an HTML tag that is not a bare placeholder (`<run>`, `<story>`, `<slug>` pass: the live backlog uses these as plain words), that is, a tag with any attribute or a tag name in a fixed list (`script style iframe img svg object embed a div span details summary picture source link meta template noscript textarea input form button base`), the status is `refused` with `unsafe_markup`. Fail closed beats guessing what a renderer shows. No live story is affected.
4. **Parse sections.** A section starts at a line that is exactly `## ` plus a heading (a trailing `#` run and surrounding space are ignored; the name is matched case-insensitively with spaces collapsed) and ends at the next `# ` or `## ` heading or the end of the text. Lines inside a fenced code block, as classified in step 2, are never a heading. `###` and deeper stay in the section. Only `Goal`, `Outcome` and `Acceptance check` are kept; every other section, including `Why`, `Notes` and `Depends on` (which is used only to find references, D7), is dropped.
5. **Check.** `Goal` and `Acceptance check` must each appear once. A heading that appears twice is `section_ambiguous` (an attacker-friendly shape: the second copy could carry different text). A missing section, or one that holds only placeholders (`tbd`, `todo`, `n/a`, `none`, `-`, `...`, `pending`, the same set `openspec_lifecycle._is_placeholder_only` uses), is `goal_missing` or `acceptance_missing`. A kept section over 16,384 characters is `section_too_large`; the longest live section is 3,077. `Outcome` is optional.
6. **Use.** The kept sections are passed on as text fields of the record. Intake never executes, evaluates, fetches or follows anything in them: links and images are not fetched, and no text becomes a file name, a branch name, an environment value or a command argument. The title is kept only as a sanitised single line of at most 200 characters, for display and for `deliver`'s existing slug-only use. It is not part of the goal.

Comments on the issue are never read: they are a second, separately editable channel and add nothing the operator's issue text does not already say.

Intake cannot detect an instruction written in plain visible words. That is why the record is marked `untrusted: true` and why D4 and the design-PR approval exist.

### D7. Dependencies

A dependency is anything the issue names in two places:

- each reference in the `## Depends on` section: `#N`, which means this repository, or `owner/name#N`;
- each issue GitHub itself lists in `blockedBy`, taken with the `repository { nameWithOwner }` GitHub returns for that node.

**Identity.** A dependency is identified by `(repository, number)`, never by number alone. The repository is compared case-insensitively and stored as GitHub spells it. `#N` and `owner/name#N` naming this repository (the one the resolver gave, D1) are the same identity. **The only supported repository is the one of the current checkout.** A dependency in any other repository, whether written `owner/other#N` or returned by `blockedBy`, is `dependency_unverifiable`: intake is scoped to one repository, and a number in another repository says nothing about the local issue that has the same number. It is never resolved against, merged with or deduplicated into a local number. A `blockedBy` node with no `repository`, or no `number`, is a malformed answer (`github_response_invalid`), not a local dependency. Deduplication, the limit of 25 and the changed-kind comparison (`blockers`) all work on identities.

A `## Depends on` section is checkable only if every non-blank line either contains at least one reference or begins with `none`, `nothing` or `n/a` (any case). A line with neither, such as `SB2 (build-issue) merged.`, is `dependency_unverifiable`: prose that names no number cannot be checked, and ignoring it would let an unmet dependency through (approval point C). A line that has a reference may carry other words; only the references are checked. A story with no `## Depends on` section and no `blockedBy` links has no dependencies.

The dependency read (the fourth read of D2) then resolves each distinct identity (at most 25; more is `dependency_unverifiable`). A dependency is met only when it is a closed issue with state reason `COMPLETED`, or a merged pull request. Then:
- open issue or open pull request: `dependency_open`;
- issue closed as `NOT_PLANNED`, or a pull request closed without merging: `dependency_not_completed`;
- an identity in another repository, or one that does not resolve (including each alias named by a body in which `errors` is a non-empty list, every error has type `NOT_FOUND` and a path of exactly `["repository", alias]`, the aliases so named are pairwise distinct and each is an alias the query asked, and each is present and `null` in `data.repository`, even though `gh` exits non-zero with it: D2, rule 4) or does not match what was asked: `dependency_unverifiable`.

Direct dependencies only: a met dependency's own dependencies were checked when it was built.

**The resolver trace.** The dependency resolver returns, with its verdict, a trace: one entry per distinct identity, holding the qualified identity `owner/name#N` as GitHub spells the repository, how it was found (`section`, `blocked_by` or both) and its outcome (`met`, `open`, `not_completed` or `unverifiable`). The trace is an in-memory return value. It exists so that a test can assert exactly which identities were resolved and how, including the two that share a number (a completed local #9 and an unverifiable `other/repo#9`). It is not written to `decision.json` or `started.json`, and it is not logged: the identities come from the issue's own text, and a refused or failed record holds no text taken from the issue (D9). For an accepted decision the same entries are stored as `dependencies` in the record (D9), because only an accepted decision carries issue-derived content. The resolver's trace and the persisted record are checked separately, so a refusal that names both identities in the trace is still verified to omit `dependencies` on disk.

On the live backlog (the prototype ignored the tiers of D3 and counted every reason a story trips), 13 of the 75 open stories have an open dependency and 12 have a prose-only line that cannot be checked. Among those 12 are #1271 and #1272, whose `## Depends on` lines say "SB2 (build-issue) merged" and "SB1 (deliver) merged" with no number. They are refused until their lines name `#1270` or `#1269`. #1270 itself says the same about SB1 ("SB1 (deliver) merged"), so intake would refuse it until its line is fixed too; #1214, the trial story, has no such section and is accepted.

### D8. Statuses and reason codes

Three statuses, no others. Reason codes are stable strings; a new code needs a spec change.

**`accepted`** (exit 0): every rule held and the decision is complete, with its completion marker staged, verified and then committed last by rename (D9). `reasons` is empty.

**`refused`** (exit 3): the issue, or the operator's standing in the repository, does not meet a rule, and the GitHub answer was complete. In the fixed evaluation order (the tiers of D3 are, top to bottom: the first five rows, the next seven, and the rest):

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
| `markup_ambiguous` | `<!--` that cannot be classified safely against Markdown code: unclosed, in an unterminated fence, indented, after an unmatched backtick run, or spanning a fence line (D6) |
| `section_ambiguous` | `Goal` or `Acceptance check` heading appears twice |
| `goal_missing` | no `## Goal`, or placeholder only |
| `acceptance_missing` | no `## Acceptance check`, or placeholder only |
| `section_too_large` | a kept section exceeds 16,384 characters |
| `dependency_open` | a dependency is open |
| `dependency_not_completed` | a dependency was closed without completing |
| `dependency_unverifiable` | prose with no reference, a dependency in another repository (`Depends on` or `blockedBy`), more than 25, or one that does not resolve or does not match the identity asked for |

**`failed`** (exit 4): intake could not establish the facts, so it decides nothing. The operator retries; nothing about the issue is implied. A `failed` record, where one can be written, holds no issue text.

| Code | Meaning |
|---|---|
| `repository_unknown` | the shared origin resolver found no usable `github.com` repository |
| `gh_missing` | `gh` is not installed |
| `gh_unauthenticated` | `gh auth status` fails |
| `github_unreachable` | timeout, network error, or a non-zero exit that is neither a sole standing-read number-specific `NOT_FOUND` (`issue_not_found`) nor a dependency-read body in which `errors` is a non-empty list, every error has type `NOT_FOUND` and a path of exactly `["repository", alias]`, the aliases so named are pairwise distinct and each is an alias the query asked, and each is present and `null` in `data.repository` (`dependency_unverifiable`, D2 rule 4), including a non-zero exit whose JSON body has no `errors` (D2) |
| `github_response_invalid` | not JSON, a missing field or an unexpected type |
| `github_response_incomplete` | a connection has more pages than were read |
| `issue_changed_during_read` | the issue's `updatedAt` or edit count differs between the metadata read and the text read |
| `lock_unavailable` | the per-issue lock could not be taken within its fixed 5-second timeout (claim, completion or recheck confirmation). It says nothing about the issue, so it is never a refusal; the operator retries. |
| `record_write_failed` | the claim, the decision record or the staged completion marker could not be written and verified, before the marker's rename; never reported once the marker has been renamed |
| `superseded_by_newer_run` | an entry with a higher number appeared before this run could publish its marker |
| `intake_superseded` | (recheck only) the newest entry is not the expected acceptance: a newer entry of any kind including an incomplete claim, a different digest, or an entry that no longer verifies; the raw `verify_intake` reason is carried as `detail` |

A run that crashes, is interrupted or hits an exception not listed here exits non-zero with no `accepted` record. `accepted` exists only as a complete, verified entry (decision, checksum and marker), and a consumer is given it only while it is the newest entry of the log (D9).

### D9. The decision log, the record, and what it hands over

Records are an append-only, per-issue decision log. An accepted record is never rewritten, replaced or deleted. A newer decision does not touch an older one: it supersedes it, and the consumer rule below makes "newest" the only decision that counts.

**Where.** `<intake-base>/<owner>__<name>/issue-<N>/<seq>/`, where `<intake-base>` is `intake/` under the per-repository Verdict home named by the shared resolver (D1), never the current directory, and `<seq>` is a zero-padded integer starting at `000001`. For path uniqueness, each `_` in the repository slug is percent-encoded as `%5F` before the `/` separator is encoded as `__`; this prevents different valid owner/name pairs from sharing a directory. This directory is the **single authoritative log** for the issue (D1): intake writes to no other, `verify_intake` and `recheck_eligibility` read no other, and nothing in argv selects it. A newer refusal, failure or claim therefore always lands in the log that a consumer reads, and supersedes any earlier acceptance there.

**Writing a decision, in this order.** A per-issue advisory lock (`flock` on `issue-<N>/.lock`, taken with a fixed 5-second timeout that no flag changes) is held only for steps 1 and 4, never across a GitHub call. If it cannot be taken in time, the status is `failed` with `lock_unavailable` (D8), never a refusal: at step 1 no entry exists and no GitHub call has been made; at step 4 the claim stays with its decision but no marker, which is the same pre-commit state as `record_write_failed`, so it is never an acceptance.
1. **Claim** (under the lock). Create the next `<seq>` directory with an exclusive `mkdir` and write `started.json` into it atomically: schema version, `seq`, `issue_number`, `repository`, `started_at`. Nothing is read from GitHub before this succeeds; if it cannot be written the status is `failed` with `record_write_failed` and no GitHub call has been made.
2. **Decide.** Run the reads and rules of D2 to D8.
3. **Record.** Write `decision.json` atomically (temp file, fsync, rename), then `decision.sha256` (SHA-256 of the exact bytes of `decision.json`), then read both back and verify. If this fails, intake reports `failed` with `record_write_failed`; the claim stays, with no completion marker (no marker has been committed, so this is the pre-commit failure).
4. **Complete** (under the lock). Check that no entry with a higher `<seq>` exists. If one does, a newer run has superseded this one: intake writes no marker and reports `failed` with `superseded_by_newer_run`. Otherwise **stage** the marker as `complete.json.tmp` in the entry directory (`repository`, `issue_number`, `seq`, the SHA-256 of `decision.json` and `completed_at`), fsync it, and **read the staged file back and verify it before the rename**. If staging or its read-back fails, intake removes the staged file, writes no marker and reports `failed` with `record_write_failed`: nothing was committed. Then rename `complete.json.tmp` to `complete.json`, atomically and last. **The successful rename is the commit point.** After it the decision is complete and is the entry's outcome: intake reports the decision's own status (`accepted`, `refused` or `failed` with its own reason) and never `record_write_failed`, whatever happens next. A failure of a check after the rename (a directory fsync, a read-back of the final marker) is reported as a warning line on the output, changes neither the status nor the exit code, and is settled by `verify_intake`, which is the only judge of an entry. A staged `complete.json.tmp` is never a marker: `verify_intake` ignores it. A decision without its `complete.json` is incomplete, and is never an acceptance, a refusal the operator can rely on, or a record a consumer returns.

**What the claim does for staleness.** The moment a new run claims its entry, the previous acceptance stops being the newest entry, so it can no longer be consumed, whatever happens next: a refusal, a failure, a crash, a kill, a full disk or an interrupted write leave the newest entry as "started" (`intake_in_progress`) or "decided but not completed" (`intake_incomplete`). An older acceptance can never again become the newest entry, because entries only ever get higher numbers.

**Consumer rule.** `verify_intake(repository, issue, home)` looks only at the entry with the highest `<seq>`, and returns it as an acceptance only if all of these hold:
- the entry directory names are all six-digit integers and the sequence has no gap (a stray name or a gap is `intake_malformed`);
- it holds `started.json`, `decision.json`, `decision.sha256` and `complete.json`;
- the SHA-256 of `decision.json` equals `decision.sha256` and the digest in `complete.json`;
- `repository`, `issue_number` and `seq` are the same in `started.json`, `decision.json` and `complete.json`, equal the directory path and equal what the caller asked for (`intake_identity_mismatch` otherwise);
- `status` is `accepted` and `content_digest` matches `sections`.

Otherwise it returns one named non-acceptance and never an older entry: `no_intake`, `intake_in_progress` (newest has only `started.json`: a claim that has not finished, or one that was abandoned), `intake_incomplete` (newest has a decision but no valid marker), `intake_not_accepted` (newest is a complete refusal or failure), `intake_digest_mismatch`, `intake_identity_mismatch`, `intake_malformed`. Any newer claim, finished or not, therefore blocks every older acceptance. A consumer must call it, not read files itself, and it must treat `sections` as untrusted data and never place them in a shell, a path or a branch name.

**Recheck before acting (see D12).** A verified acceptance says what was true at `finished_at`. It is not permission to act later.

**Fields (schema version 1).** Every `decision.json` has `schema_version`, `seq`, `issue_number`, `status`, `reasons` (codes in the fixed order, empty when accepted), `started_at` and `finished_at` (UTC). What else it has depends on how far intake got, and a field that was not established is absent, not guessed:
- `repository`: always present. It is known at the claim, because a run that cannot resolve the repository never claims an entry (D9, "When no record can be written"), and it is persisted in `started.json` and in every `decision.json`.
- `operator` (`login`, `id`): present once the standing read has answered, and absent for a decision that ended before it (`gh_missing`, `gh_unauthenticated`, a failed first read, `record_write_failed`).
- after the metadata read: `issue_updated_at`, `issue_url`, `labels`.
- every decision whose sanitiser ran to completion, which means `accepted` and every text-tier refusal (`unsafe_markup`, `section_*`, `goal_missing`, `acceptance_missing`, `dependency_*`): `stripped`, the counts of removed HTML comments, invisible or control characters and link-definition lines. These are counts, never content. A decision refused or failed before the text was requested has no `stripped`, and neither has one that failed at the text stage (`issue_changed_during_read`), because that text is discarded unparsed. For `issue_changed_during_read` the decision holds `changed`, the list of kinds (`operator`, `permission`, `author`, `state`, `body_edit`, `labels`, `blockers`), and nothing else about the content.
- only when `accepted`: `untrusted: true`; `title` (sanitised, single line, at most 200 characters); `sections` (`goal`, `outcome` or null, `acceptance_check`); `content_digest` (SHA-256 of the canonical JSON of `sections`); `dependencies` (each as its qualified identity `owner/name#N`, with its state and how it was found: `section`, `blocked_by` or both). A `refused` or `failed` decision has no `dependencies`, including a `dependency_*` refusal: the identities come from the issue's `## Depends on` text, and a refusal holds no text taken from the issue (D9, "A refused decision has no issue text"). The qualified identities of a refused run are visible on the dependency resolver's trace (D7), not in the record.

A refused or failed record carries no issue text at all: the title and sections are never in it, and neither is any substring of them. The reasons and counts are enough to act on. A field that was not established is absent, so the records differ by how far the run got: an `operator_not_authorised`, `not_operator_authored`, `issue_not_found` or `not_an_issue` record has no labels, no `issue_updated_at`, no URL and no `stripped`; a tier-2 refusal has labels, `issue_updated_at` and URL but no `stripped`; a text-tier refusal has all three, except `markup_ambiguous`, which has no `stripped` because the sanitiser did not finish. A decision that ended before the standing read answered (`gh_missing`, `gh_unauthenticated`, a failed first read) has `repository` but no `operator`.

**When no record can be written.** If the repository cannot be resolved (`repository_unknown`) there is no Verdict home to write to, and for `invalid_request` there is no issue to name. Those two outcomes are reported on the command output only, with exit code 3 or 4, and say that no record was written. This cannot leave a stale acceptance: the consumer resolves the repository through the same resolver and fails the same way, and an invalid number names no log.

**What intake guarantees.** An `accepted` decision exists only if every rule held at `finished_at`, the text snapshot matched the metadata read, the sections are the sanitised text, `decision.sha256` matches `decision.json`, the completion marker was verified in staging and then committed last by rename, and the entry was still the newest when the marker was committed. It does not guarantee the issue is unchanged afterwards; D12 is what covers that.

### Consumer hand-off

Downstream callers must invoke `verify_intake(repository, issue, home)` and then `recheck_eligibility(expected, authorize)` in that order, immediately before acting. A non-eligible recheck stops the caller. The accepted `sections` are untrusted data and must never be interpolated into a shell command, path, or branch name. #1434 owns binding `(repository, issue, content_digest)` to a run; this intake slice does not create a run binding or start the next stage.

**Hand-off.** After `verify_intake` and the recheck of D12, the title and number go to `verdict deliver --issue N --issue-title …` unchanged in meaning: the slug is built from the sanitised title by deliver's own rules. Binding an accepted intake to a run, the stages after it, reconciliation and closeout belong to #1434: it owns the durable `(repository, issue, content_digest)` to run binding, and calls `verify_intake` as its INTAKE step. Intake keeps no run state and does not know about runs. Intake also never reads, assigns or implies a risk tier: the merged design declares risk, and merge authority is #1436's.

Until #1271 exists, the command stops after the record. Its text output says so ("accepted; next stage (spec drafting) is not installed") and the exit code is still 0, because intake itself succeeded. It does not start a run, and `verdict orchestrate` is not changed.

### D10. What intake never does

Intake never merges, approves, closes, labels, comments, assigns, edits, pushes, opens a pull request, creates a branch or a worktree, starts `verdict orchestrate` or `verdict deliver`, calls a model, or reaches any host except GitHub through `gh`. Its only writes are the decision-log entries of D9 under the per-repository Verdict home, the one authoritative log (D1). Merging stays with the operator (ADR-052 decision 3); nothing here depends on whatever merge authority #1436 later grants, and intake never reads or decides a risk tier (the merged design declares risk).

### D11. Installed, wired, and stays true

- **Installed:** intake needs only the `gh` login and a GitHub checkout. The `github_delivery` doctor row already reports both, and its permission check is the same one D4.1 reads. No service, timer or `verdict setup` step is added, and no doctor row.
- **Wired:** the command is a CLI subcommand with a production caller (the operator). #1434's INTAKE step will call `verify_intake`; until it lands, the CLI is the production caller of the decision path and `verify_intake` is reached from the CLI's own read-back check.
- **Stays true:** the deterministic tests (fixtures recorded from the real GraphQL answers listed under "Evidence boundary") run in CI, including the nightly 03:00 UTC schedule. They are the DoD part 4 job. The live checks (tasks, section 8) are not added to the hourly acceptance run: they would read the live backlog every hour and go red when #1214 is built and closed, for no change in Verdict.

### D12. Recheck before acting: expected entry, a fresh shared eligibility read, and confirmation under the lock

The caller of a downstream action holds an **expected acceptance**: the entry number `seq` and the `decision.sha256` digest it received from `verify_intake`. `recheck_eligibility(expected, authorize)` is the one function every downstream action calls to act on it. It is shared: #1271 calls it before it opens the design PR, and #1434 before each dispatch and before delivery, so none of them keeps its own copy of the rules. Matching `issue_updated_at` or `content_digest` alone is not enough, because neither shows that the operator can still write to the repository, that the labels still put the issue in scope, or that a dependency has not been reopened.

1. **Expected entry, before any network call.** Run `verify_intake`. The newest entry must be an acceptance, its `seq` must equal `expected.seq` and its decision digest must equal `expected.digest`. Any other outcome is one reason, `intake_superseded`: the newest entry is not the expected acceptance, whether it is a newer incomplete claim or one without a marker, a newer refusal or failure, a newer **acceptance**, a different digest, a tampered or malformed entry, or an empty log. `recheck_eligibility` attaches the raw `verify_intake` reason as `detail` (`intake_in_progress`, `intake_incomplete`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_identity_mismatch`, `intake_malformed`, `no_intake`, or `newer_acceptance` for a newer complete acceptance), so the caller can show it, but the code it branches on is always `intake_superseded`. Called on its own, `verify_intake` returns the specific reason, for example `intake_in_progress`. Both read the one authoritative log (D1, D9); `expected` holds no path. A newer acceptance counts too, because the caller was told about an older one and the operator's newer intent has not been examined.
2. **Live read, no lock held.** Run the same staged reads and rules as intake (D2 to D7), through the same code, against GitHub now: the `gh` login's permission, the author, the open state, the provenance, the scope labels, the blockers, the fresh sections against the accepted `content_digest`, and every dependency resolved again, so a dependency that was reopened, or closed as not planned, refuses. This takes network time, and the per-issue lock is never held across any network call, in this function or in intake.
3. **Confirm and authorize, under the lock.** Take the per-issue lock (with the same fixed 5-second timeout as intake; failing to get it is `failed` with `lock_unavailable`, never a refusal, because it says nothing about the issue or the operator's standing), repeat step 1 against the log, and only if the newest entry is still exactly the expected one call `authorize`. `authorize` is the caller's local action (for #1434, writing its run binding); it must not make a network call, and it is the only thing run under the lock. Release the lock. Anything the live read found, or any change in the log since step 1, means `authorize` is not called.

It returns `eligible`, or the same reason codes as intake, with `content_changed` when the text differs, `intake_superseded` for step 1 and step 3 (with the raw reason as `detail`), and `failed` with a named reason when GitHub cannot answer (`github_*`) or the lock cannot be taken (`lock_unavailable`). It appends no entry to the log: it is a question that ends in the caller's own authorization, not a decision. A caller that gets anything but `eligible` stops its action and records the reasons in its own state; to proceed the operator runs `verdict build-issue N` again, which appends a new entry, and the caller starts from that entry. There is a window between the live read of step 2 and the action the caller takes after step 3; D12 does not close it, and the caller's own delivery steps re-read GitHub as they act.

## Risks / Trade-offs

- **Strictness.** 42 of 75 open stories would be refused today. By first reason: `dependency_open` 12, `dependency_unverifiable` 10, `goal_missing` 7, `needs_splitting` 6, `operator_only` 4, `acceptance_missing` 3. The refusals name the fix. If the operator disagrees on B or C, each is one rule to drop, and the others stand.
- **Edit-history completeness.** D4.3 trusts GitHub's `userContentEdits`. It cannot be exercised live with a second collaborator (only the operator account exists), so the foreign-editor and deleted-revision paths are covered by recorded-shape fixture tests, and the live checks cover only the operator-only path. If GitHub changes the shape, the status is `failed` (`github_response_invalid`), not `accepted`.
- **Race.** The issue can change after the read. Between the metadata and text reads intake detects it (`issue_changed_during_read`). After the decision, D12's fresh read is what a consumer must run; `issue_updated_at` and `content_digest` are inputs to it, not a substitute. Intake holds no lock on GitHub.
- **Plain-words injection** is not detectable (D6). It is bounded by provenance (D4) and by the operator's approval of the design PR.
- **Markdown-aware sanitising refuses some odd bodies.** A `<!--` that is unclosed, indented, or entangled with an unclosed fence or backtick run is refused (`markup_ambiguous`) instead of being guessed at. On the 82 open stories read on 2026-12-12, none contains `<!--` and none has an unbalanced code fence, so the live cost is 0. The operator fixes the text and re-runs.
- **One log, one residual.** The log lives under the home the shared resolver names, and the resolver honours `VERDICT_HOME` for all of Verdict. Two shells with different `VERDICT_HOME` have two homes, as they do for every other Verdict record; intake adds no second way to move the log, and #1434's run binding is stored in the same home. This is stated, not closed here.
- **Over-stripping.** Removing `Cf` characters changes emoji sequences and some scripts that need joiners. The goal text is English engineering prose; the cost is cosmetic, and the counts show when it happened.
- **No claim on the issue.** Two `build-issue` runs on one issue each take their own log entry and both can succeed; the newest wins. Nothing is built from intake alone, and run-level idempotency is the lifecycle's (#1434).
- **Log growth.** The log is append-only, so entries accumulate: a few hundred bytes per decision and a few kilobytes per acceptance. Pruning is not part of intake; deleting an old entry is safe only while a newer entry exists, and #1434's closeout owns it.

## Security / trust implications

- Issue title and body are untrusted data in every code path (ADR-052 decision 5). Hidden content is removed before parsing, and only named sections survive.
- No shell; argument lists only; fixed query text; validated owner and name; integer issue number.
- No GitHub write verb exists in the module, and a test fails the build if one appears.
- No token is read, printed or stored. No new credential.
- A refused or failed record contains no issue text, and for an unauthorised or foreign issue none was ever requested from GitHub (D2).
- An accepted record is immutable and cannot be superseded into an acceptance by a failed or interrupted run (D9).
- No model sees any text at this stage.

## Routing / context / memory implications

None. Intake makes no model call, so there is no routing, admission or cost to decide (ADR-049 is not touched). It reads no Hindsight memory and writes none. The `sections` it hands over are the only context that enters the pipeline from the issue.

## Migration / rollback

Additive: one new subcommand, one new module and an `intake/` directory under the per-repository Verdict home, so nothing is written inside the checkout and no `.gitignore` entry is needed. Removing the command returns the controller to writing goals by hand. Existing runs, receipts, delivery records and `verdict orchestrate` are unaffected. The log is inert without the command.

## ADR impact

This implements ADR-052 decisions 1 and 5. Approval points A, B and C tighten decision 1 (who may name an issue, which issues are in scope, which dependencies count). On approval, the build PR adds a one-paragraph "Amended" note to ADR-052 decision 1 and a `docs/decisions/LOG.md` entry, as the process requires. This change makes no claim about merge authority: the amendment planned in epic #1432 and #1436 is separate, and "intake never merges" holds whatever it decides.
