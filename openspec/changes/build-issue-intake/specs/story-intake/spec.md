# Spec Delta

## ADDED Requirements

### Requirement: Intake takes one issue, named by the operator, and never chooses

`verdict build-issue N` SHALL check exactly one issue: number `N` in the repository that the shared origin resolver names for the current checkout. It SHALL NOT parse remotes of its own, SHALL NOT list, search, rank or choose issues, and SHALL NOT accept a repository flag or any flag that turns a refusal into an acceptance. It SHALL exit `0` for `accepted`, `3` for `refused` and `4` for `failed`. A number that is not a positive integer SHALL be `refused` with `invalid_request`, with no GitHub call and no record. A checkout for which the resolver finds no usable `github.com` repository SHALL end `failed` with `repository_unknown`, with no GitHub call and no record, and the output SHALL say that no record was written.

#### Scenario: A named story is accepted
- **WHEN** the operator runs `verdict build-issue 1214` and every rule holds
- **THEN** the status is `accepted`, the exit code is `0`, and a verified decision exists as the newest entry for issue 1214

#### Scenario: No issue number is guessed
- **WHEN** `verdict build-issue` is run with no number
- **THEN** the command exits with a usage error and makes no GitHub call

#### Scenario: Zero is refused without a GitHub call
- **WHEN** `verdict build-issue 0` is run
- **THEN** the status is `refused`, the reason is `invalid_request`, no command is run against GitHub and no record is written

#### Scenario: No repository can be determined
- **WHEN** the shared origin resolver finds no `github.com` repository, or one whose owner or name is outside `[A-Za-z0-9._-]`
- **THEN** the status is `failed`, the reason is `repository_unknown`, the exit code is `4`, no query is sent and the output says no record was written

#### Scenario: Records do not depend on the working directory
- **WHEN** the command is run from a subdirectory of the checkout, or from a different worktree of the same repository
- **THEN** the decision is written under the same per-repository Verdict home

#### Scenario: There is no override flag
- **WHEN** the parser of `build-issue` is inspected
- **THEN** it has no repository, force, skip-check or accept option

### Requirement: Only the operator may name an issue, and only the operator's text is accepted

Intake SHALL accept an issue only when all of these hold: the `gh` login has `ADMIN`, `MAINTAIN` or `WRITE` permission on the repository (otherwise `operator_not_authorised`); the issue's author is a user whose login and numeric id both equal the `gh` login's (otherwise `not_operator_authored`); every revision in the issue body's edit history was made by the `gh` login, with a revision by anyone else, with no attributed editor or deleted counting as foreign (otherwise `body_edited_by_other`); and the latest `type/story` label event is a labelling by the `gh` login (otherwise `label_applied_by_other`). When the viewer lacks write access, the issue is not found or the number is a pull request, intake SHALL NOT read or sanitise any issue text.

#### Scenario: An issue opened by someone else
- **WHEN** the author login differs from the `gh` login
- **THEN** the status is `refused` with `not_operator_authored`, and the record holds no issue text

#### Scenario: Same login, different account id
- **WHEN** the author login equals the `gh` login but the numeric ids differ
- **THEN** the status is `refused` with `not_operator_authored`

#### Scenario: A bot or a deleted author
- **WHEN** the author is a bot, an organisation or a deleted account
- **THEN** the status is `refused` with `not_operator_authored`

#### Scenario: Body edited by a collaborator
- **WHEN** the body edit history holds one revision by another login
- **THEN** the status is `refused` with `body_edited_by_other`

#### Scenario: A hidden or unattributed revision
- **WHEN** a body revision has a deletion time or no editor
- **THEN** it counts as foreign and the status is `refused` with `body_edited_by_other`

#### Scenario: Story label applied by someone else
- **WHEN** the latest `type/story` label event has another actor, or the label was removed after it was applied
- **THEN** the status is `refused` with `label_applied_by_other` or `missing_story_label` respectively

#### Scenario: The login cannot write to the repository
- **WHEN** the viewer permission is `READ` or `TRIAGE`
- **THEN** the status is `refused` with `operator_not_authorised`, and no issue text is read

#### Scenario: Edited only by the operator
- **WHEN** the body has been edited several times, each time by the `gh` login
- **THEN** the provenance rules pass

### Requirement: Authorization comes before issue text

Intake SHALL read GitHub in stages and SHALL make each stage only if the one before it passed. The first stage (standing) SHALL request only the viewer, the viewer's repository permission and, for the number, its type, state and author; the second (metadata) SHALL request only labels, label events, blocked-by links, the edit history's editors and deletion marks, `updatedAt` and the state reason; only the third (text) SHALL request the title and body. No stage SHALL request issue comments or the text of any body revision. Intake SHALL reach the text stage only when the standing and metadata stages produced no refusal. Rules SHALL be evaluated in the tiers standing, metadata and text-with-dependencies; reasons of one tier SHALL be reported together in the fixed table order, and a tier with any reason SHALL end the run as `refused` before the next tier is read. If the issue's `updatedAt` or edit count at the text stage differs from the metadata stage, the status SHALL be `failed` with `issue_changed_during_read`.

#### Scenario: A foreign issue's text is never requested
- **WHEN** the issue was opened by another login
- **THEN** the status is `refused` with `not_operator_authored`, and the recorded GitHub queries never selected `title`, `body`, labels or edit history

#### Scenario: An operator-only story's text is never requested
- **WHEN** the issue carries `operator-only` and has no Goal section
- **THEN** the status is `refused` with only `operator_only` (not `goal_missing`), and no query selected `title` or `body`

#### Scenario: Reasons are reported within a tier
- **WHEN** the issue is `operator-only`, labelled `size:L` and edited by another login
- **THEN** `reasons` lists `body_edited_by_other`, `operator_only` and `needs_splitting` in table order, and the text stage is not reached

#### Scenario: Text-stage reasons are reported together
- **WHEN** an operator-authored story has no Goal section and an open dependency
- **THEN** `reasons` lists `goal_missing` and `dependency_open`

#### Scenario: The issue changes between reads
- **WHEN** `updatedAt` at the text stage differs from the metadata stage
- **THEN** the status is `failed` with `issue_changed_during_read`, and no text is recorded

#### Scenario: No comments and no revision text
- **WHEN** any recorded query is inspected
- **THEN** none selects comments or the body of an edit revision

### Requirement: Scope labels and issue state decide whether a story is in scope

Intake SHALL refuse an issue that is closed (`issue_closed`), is a pull request (`not_an_issue`), lacks the `type/story` label (`missing_story_label`), carries `operator-only` (`operator_only`), carries `epic` (`epic_issue`) or carries `size:L` or `size:XL` (`needs_splitting`). A story with no `size:*` label SHALL NOT be refused for that. A number that GitHub reports as not found SHALL be `refused` with `issue_not_found`.

#### Scenario: Operator-only story
- **WHEN** the issue carries `operator-only`
- **THEN** the status is `refused` with `operator_only`

#### Scenario: Closed issue
- **WHEN** the issue is closed
- **THEN** the status is `refused` with `issue_closed`

#### Scenario: A pull request number
- **WHEN** the number is a pull request
- **THEN** the status is `refused` with `not_an_issue`

#### Scenario: Unknown number
- **WHEN** GitHub answers NOT_FOUND for the number
- **THEN** the status is `refused` with `issue_not_found`

#### Scenario: Too large to build in one pull request
- **WHEN** the issue carries `size:L`
- **THEN** the status is `refused` with `needs_splitting`

#### Scenario: An epic
- **WHEN** the issue carries `epic`
- **THEN** the status is `refused` with `epic_issue`

#### Scenario: No size label
- **WHEN** a labelled `type/story` issue has no `size:*` label and every other rule holds
- **THEN** it is not refused for size

#### Scenario: Not a story
- **WHEN** the issue has no `type/story` label
- **THEN** the status is `refused` with `missing_story_label`

### Requirement: Issue text is untrusted data

Before parsing, intake SHALL remove from the issue body: HTML comments (an unclosed comment runs to the end of the text), characters of Unicode category `Cf`, control characters other than line feed and tab, variation selectors, Unicode tag characters, and markdown link-definition lines; it SHALL repeat the removal until the text no longer changes, and normalise CR and CRLF to LF. Removed content SHALL appear nowhere: not in the record, the output, a log, a file name or a command. Intake SHALL keep only the `Goal`, `Outcome` and `Acceptance check` sections and SHALL drop every other section and every issue comment. It SHALL NOT place any issue text in a shell command, a command argument, a file name, a branch name or an environment variable, and SHALL NOT fetch, follow or execute anything the text names. An HTML tag in a kept section that has attributes, or whose name is in the fixed unsafe list, SHALL end `refused` with `unsafe_markup`; bare placeholders such as `<run>` SHALL pass.

#### Scenario: Instruction hidden in an HTML comment
- **WHEN** the Goal section holds visible text and an HTML comment that says to ignore the rules
- **THEN** the comment is counted in `stripped.html_comments` and appears nowhere else, and the rest of the text is judged as it reads

#### Scenario: A comment hides the whole heading
- **WHEN** the only `## Goal` heading sits inside an HTML comment
- **THEN** the status is `refused` with `goal_missing`

#### Scenario: Zero-width characters
- **WHEN** the Goal holds zero-width joiners or bidi-override characters
- **THEN** they are removed and counted in `stripped.invisible`, and are not in the record

#### Scenario: Removal cannot build a new comment
- **WHEN** removing a zero-width character would join `<!` and `--` into a comment opener
- **THEN** the repeated pass removes the joined comment as well

#### Scenario: An unclosed comment
- **WHEN** a comment opens and never closes
- **THEN** everything after it is removed

#### Scenario: Shell metacharacters
- **WHEN** the Goal holds `$(touch /tmp/x)`, backticks and newlines
- **THEN** they are stored as inert text, and a test confirms that no command run by intake contains any issue text

#### Scenario: Other sections and comments are dropped
- **WHEN** the issue has `Why`, `Notes` and `Depends on` sections and comments
- **THEN** none of that text is in the record

#### Scenario: A fenced heading is not a section
- **WHEN** the text `## Goal` appears only inside a fenced code block
- **THEN** it does not start a section

#### Scenario: Unsafe markup
- **WHEN** a kept section holds `<img src=x onerror=y>` or a `<script>` tag
- **THEN** the status is `refused` with `unsafe_markup`

#### Scenario: Placeholder angle brackets
- **WHEN** a kept section holds `<run>` and `<slug>` as plain words
- **THEN** it is not refused for markup

### Requirement: Required sections must be present, single and bounded

Intake SHALL require exactly one non-placeholder `## Goal` section and exactly one non-placeholder `## Acceptance check` section, matched case-insensitively with spaces collapsed. A missing or placeholder-only Goal SHALL be `goal_missing`; the same for Acceptance check is `acceptance_missing`; a heading that appears twice SHALL be `section_ambiguous`; and a kept section over 16,384 characters SHALL be `section_too_large`. `Outcome` SHALL be optional.

#### Scenario: No Goal section
- **WHEN** the issue has an Acceptance check and no Goal section
- **THEN** the status is `refused` with `goal_missing`

#### Scenario: Placeholder Acceptance check
- **WHEN** the Acceptance check section holds only `TBD`
- **THEN** the status is `refused` with `acceptance_missing`

#### Scenario: Duplicate heading
- **WHEN** `## Goal` appears twice
- **THEN** the status is `refused` with `section_ambiguous`, and neither copy is used

#### Scenario: Oversized section
- **WHEN** a kept section is 16,385 characters
- **THEN** the status is `refused` with `section_too_large`

#### Scenario: Subheadings stay in the section
- **WHEN** a Goal section contains a `### Detail` subheading
- **THEN** the subsection text is part of the Goal

#### Scenario: Outcome is optional
- **WHEN** the issue has Goal and Acceptance check and no Outcome
- **THEN** it is not refused for that, and `outcome` is null in the record

### Requirement: Every declared dependency must be checkable and complete

Intake SHALL gather dependencies from each `#N` in the `## Depends on` section and from GitHub's blocked-by links. A `## Depends on` line with no reference that does not begin with `none`, `nothing` or `n/a` SHALL be `dependency_unverifiable`, as SHALL a reference to another repository, more than 25 distinct references, or a reference that does not resolve. A dependency is met only when it is an issue closed as completed or a merged pull request. An open dependency SHALL be `dependency_open`; an issue closed as not planned, or a pull request closed unmerged, SHALL be `dependency_not_completed`. A story with no `## Depends on` section and no blocked-by links has no dependencies.

#### Scenario: Open dependency
- **WHEN** the issue names `#1425` and that issue is open
- **THEN** the status is `refused` with `dependency_open`

#### Scenario: Dependency completed
- **WHEN** every named dependency is closed as completed or is a merged pull request
- **THEN** dependencies do not refuse the issue, and the record lists each with its state

#### Scenario: Dependency closed as not planned
- **WHEN** a dependency is closed as not planned
- **THEN** the status is `refused` with `dependency_not_completed`

#### Scenario: Prose with no number
- **WHEN** the Depends on section says `SB2 (build-issue) merged.`
- **THEN** the status is `refused` with `dependency_unverifiable`

#### Scenario: None in prose form
- **WHEN** the Depends on section says `None; preparation only.`
- **THEN** it declares no dependency and does not refuse

#### Scenario: GitHub blocked-by link
- **WHEN** the section is absent but GitHub lists an open blocking issue
- **THEN** the status is `refused` with `dependency_open`

#### Scenario: Another repository
- **WHEN** a reference is `other/repo#9`
- **THEN** the status is `refused` with `dependency_unverifiable`

#### Scenario: No section
- **WHEN** the issue has no Depends on section and no blocked-by links
- **THEN** it has no dependencies

### Requirement: Everything unprovable fails closed with a named status

Intake SHALL report exactly one of three statuses: `accepted`, `refused` or `failed`. It SHALL end `failed`, and never `accepted`, when `gh` is missing (`gh_missing`) or not authenticated (`gh_unauthenticated`), a GitHub call times out or exits non-zero (`github_unreachable`), a response is not valid JSON or lacks a required field (`github_response_invalid`), a connection has more entries than were read (`github_response_incomplete`), the issue changed between the metadata and text reads (`issue_changed_during_read`), or the claim or the decision cannot be written and verified (`record_write_failed`). A `failed` run SHALL NOT mix in refusal reasons. It SHALL report every refusal reason found, in the fixed order of the reason table, with the first as `reason`. An uncaught error SHALL exit non-zero and leave no accepted record.

#### Scenario: GitHub does not answer
- **WHEN** the `gh` call times out
- **THEN** the status is `failed` with `github_unreachable` and the exit code is `4`

#### Scenario: gh is not installed or not logged in
- **WHEN** `gh` is missing, or `gh auth status` fails
- **THEN** the status is `failed` with `gh_missing` or `gh_unauthenticated`

#### Scenario: A truncated answer is not an empty answer
- **WHEN** the labels or the edit history report another page
- **THEN** the status is `failed` with `github_response_incomplete`, and intake does not treat the missing entries as absent

#### Scenario: Reason table is the only source of codes
- **WHEN** a status is reported
- **THEN** its reason codes are all in the published tables of `refused` and `failed` codes

#### Scenario: A field is missing
- **WHEN** the author is absent from the response, or the labels are not a list
- **THEN** the status is `failed` with `github_response_invalid`

#### Scenario: Several reasons at once
- **WHEN** an issue is `operator-only`, has no Goal and an open dependency
- **THEN** the status is `refused` and `reasons` lists `operator_only`, `goal_missing` and `dependency_open` in table order, with `reason` equal to `operator_only`

#### Scenario: Unexpected error
- **WHEN** the intake service raises an error that is not a named failure
- **THEN** the command exits non-zero and no `accepted` record exists

#### Scenario: Incomplete read of a fast-changing issue
- **WHEN** the text-stage `updatedAt` differs from the metadata stage
- **THEN** the status is `failed`, never `accepted`

### Requirement: Decisions form an append-only log, and an accepted record is immutable

Intake SHALL keep, per repository and issue, an append-only log of numbered entries under the per-repository Verdict home. A run SHALL first claim the next entry with an exclusive create and write a start marker, before any GitHub call; if the claim cannot be written the status SHALL be `failed` with `record_write_failed`. It SHALL then write `decision.json` atomically, then `decision.sha256`, read both back, and only then report `accepted`. An existing entry SHALL NOT be modified or removed by intake, and a later run SHALL add a new entry and never replace an older one. Every decision SHALL hold the schema version, entry number, issue number, status, reasons, start and finish times; fields that were not established, such as labels or the update time of an issue that was refused at the standing stage, SHALL be absent. Only an `accepted` decision SHALL hold issue text: `untrusted: true`, the title, the sanitised `goal`, `outcome` and `acceptance_check`, a `content_digest` of those sections, the dependencies with their states and the counts of removed content. A `refused` or `failed` decision SHALL contain no issue text.

#### Scenario: Accepted record verifies
- **WHEN** an issue is accepted
- **THEN** `decision.sha256` equals the SHA-256 of `decision.json`, the decision has `untrusted: true`, and `content_digest` matches its sections

#### Scenario: A later refusal supersedes an acceptance without rewriting it
- **WHEN** an accepted issue is later relabelled `operator-only` and `verdict build-issue` is run again
- **THEN** a new entry holds the refusal, the earlier accepted entry is byte-for-byte unchanged, and the consumer check reports `intake_not_accepted`

#### Scenario: A started run supersedes an acceptance at once
- **WHEN** a run claims a new entry and then crashes before writing a decision
- **THEN** the consumer check reports `intake_in_progress` and does not return the earlier acceptance

#### Scenario: Claim failure stops before GitHub
- **WHEN** the next entry cannot be created or its start marker cannot be written
- **THEN** the status is `failed` with `record_write_failed` and no GitHub call was made

#### Scenario: Decision write failure
- **WHEN** `decision.json` cannot be written or does not read back
- **THEN** the status is `failed` with `record_write_failed`, not `accepted`, and the claimed entry has no decision

#### Scenario: Concurrent runs
- **WHEN** two runs start for the same issue at once
- **THEN** each claims a different entry number, and the consumer check uses the higher one

#### Scenario: A refused decision has no issue text
- **WHEN** an issue is refused for `goal_missing`
- **THEN** the decision holds the reasons and counts and none of the issue's title, Goal, Outcome or Acceptance check text

#### Scenario: An early refusal has only what was requested
- **WHEN** an issue is refused at the standing stage
- **THEN** its decision has no labels, update time or URL, because those were never requested

#### Scenario: Write is atomic
- **WHEN** the write is interrupted after the temporary file is created
- **THEN** no partial `decision.json` exists

#### Scenario: Tampered decision
- **WHEN** `decision.json` is edited after writing
- **THEN** the consumer check reports `intake_digest_mismatch`

### Requirement: The newest verified acceptance is the only hand-off

Issue text SHALL enter later stages only through `verify_intake(repository, issue, home)`. It SHALL return the newest entry only if that entry holds a `decision.json` whose digest verifies, whose status is `accepted` and whose `content_digest` matches its sections. Otherwise it SHALL return one named non-acceptance and never an older entry: `no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch` or `intake_malformed`. A consumer SHALL use it and SHALL NOT read the files itself, SHALL treat the sections as data and never as instructions, and never place them in a shell command, a path or a branch name. Intake SHALL NOT bind an acceptance to a run, track stages or decide a risk tier; that binding, reconciliation and closeout belong to the lifecycle story (#1434), and merge authority and risk belong to the design's own declaration and #1436. Until a spec-drafting stage is installed, `verdict build-issue` SHALL stop after the decision, say so in its output, and start nothing.

#### Scenario: Newest verified acceptance
- **WHEN** the newest entry is a verified acceptance
- **THEN** `verify_intake` returns its sections and `content_digest`, and returns the same values when called twice

#### Scenario: Never an older acceptance
- **WHEN** the newest entry is a refusal, a failure, a start marker or a malformed file, and an older entry is an acceptance
- **THEN** `verify_intake` returns the named non-acceptance and not the older acceptance

#### Scenario: No log
- **WHEN** no entry exists for the issue
- **THEN** `verify_intake` returns `no_intake`

#### Scenario: No next stage installed
- **WHEN** an issue is accepted and no spec-drafting stage exists
- **THEN** the output says the next stage is not installed, the exit code is `0`, and no run, branch or pull request is created

#### Scenario: Intake knows nothing of runs or risk
- **WHEN** a decision is inspected
- **THEN** it holds no run identifier, stage, risk tier or merge decision

### Requirement: Intake performs no GitHub write, no model call and no build

Intake SHALL read GitHub only through GraphQL queries with argument-list subprocess calls, a fixed query text, a validated repository owner and name and an integer issue number. It SHALL NOT merge, approve, close, label, comment, assign, edit, push, open a pull request, create a branch or worktree, start `verdict orchestrate` or `verdict deliver`, call a model, or contact any host but GitHub through `gh`. Its only writes SHALL be the decision-log entries. No outcome of intake SHALL grant or imply merge authority.

#### Scenario: No write verb in the module
- **WHEN** the intake module's public names and its `gh` argument literals are inspected
- **THEN** none contains a merge, approve, close, label, comment, assign, edit, create, push or mutation verb

#### Scenario: Every command is an argument list
- **WHEN** intake runs against a fake runner with a Goal full of shell syntax
- **THEN** every recorded command is a list of strings, none contains issue text, and none is run through a shell

#### Scenario: Accepted does not start work
- **WHEN** an issue is accepted
- **THEN** no run directory, branch, worktree, pull request or label change is created, and the fake GitHub saw only queries

#### Scenario: Merge stays with the operator
- **WHEN** any status is returned
- **THEN** it carries no merge decision, no risk tier and no approval
