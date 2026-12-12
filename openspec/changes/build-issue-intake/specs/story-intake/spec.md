# Spec Delta

## ADDED Requirements

### Requirement: Intake takes one issue, named by the operator, and never chooses

`verdict build-issue N` SHALL check exactly one issue: number `N` in the repository that the shared origin resolver names for the current checkout. It SHALL NOT parse remotes of its own, SHALL NOT list, search, rank or choose issues, and SHALL NOT accept a repository flag, a flag that selects or moves the record directory, or any flag that turns a refusal into an acceptance. The record directory SHALL be derived only from the shared resolver's per-repository Verdict home, so each issue has exactly one authoritative log. It SHALL exit `0` for `accepted`, `3` for `refused` and `4` for `failed`. A number that is not a positive integer SHALL be `refused` with `invalid_request`, with no GitHub call and no record. A checkout for which the resolver finds no usable `github.com` repository SHALL end `failed` with `repository_unknown`, with no GitHub call and no record, and the output SHALL say that no record was written.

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
- **THEN** it has no repository, force, skip-check, accept or `--intake-dir` option

#### Scenario: A log location cannot be chosen on the command line
- **WHEN** `verdict build-issue 1214 --intake-dir /tmp/other` is run
- **THEN** it exits `2` with a usage error, makes no GitHub call and writes no record in any directory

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

Intake SHALL read GitHub in stages and SHALL make each stage only if the one before it passed. The first stage (standing) SHALL request only the viewer, the viewer's repository permission and, for the number, its type, state and author; the second (metadata) SHALL request only the viewer, permission, author and state again, labels, label events, blocked-by links, the edit history's editors and deletion marks, `updatedAt` and the state reason; only the third (text) SHALL request the title and body. No stage SHALL request issue comments or the text of any body revision. Intake SHALL reach the text stage only when the standing and metadata stages produced no refusal. Rules SHALL be evaluated in the tiers standing, metadata and text-with-dependencies; reasons of one tier SHALL be reported together in the fixed table order, and a tier with any reason SHALL end the run as `refused` before the next tier is read. Before it applies any provenance or scope rule, intake SHALL compare the metadata stage with the standing stage (the viewer's login and id, the viewer's permission, the author and the state) and re-apply the standing rules to it, so that write authorization is revalidated before the text is requested and not only compared afterwards; a difference SHALL be `failed` with `issue_changed_during_read`, not a refusal. The text stage SHALL be one query that returns the title and body together with a fresh copy of what the earlier stages decided on: the viewer's login and id, the viewer's permission, the author, the state and state reason, `updatedAt`, labels, label events, blockers and edit history; the metadata stage SHALL itself request the viewer, permission, author and state again so both sides of the comparison exist, and intake SHALL compare that copy with the metadata stage and with the standing stage, re-applying the standing rules (write access, authorship, state), before it looks at the text. If anything differs the status SHALL be `failed` with `issue_changed_during_read`, naming only the kinds of change (`operator`, `permission`, `author`, `state`, `body_edit`, `labels`, `blockers`); the retrieved text SHALL be discarded unparsed and SHALL NOT be sanitised, recorded, logged or retained, whoever made the change. A change by someone other than the operator that appears only after the metadata stage SHALL be `failed`, not `refused`; a foreign edit already present at the metadata stage SHALL be `refused` with `body_edited_by_other`.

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
- **WHEN** `updatedAt` or the edit count at the text stage differs from the metadata stage
- **THEN** the status is `failed` with `issue_changed_during_read`, and no text is recorded

#### Scenario: A foreign edit lands after the metadata read
- **WHEN** the metadata stage showed only operator edits and the text stage shows a revision by another login
- **THEN** the status is `failed` with `issue_changed_during_read` and `changed` is `["body_edit"]`, the text is discarded before the sanitiser runs, and no part of it is in the decision, the output or a log

#### Scenario: A known foreign edit is a refusal, not a failure
- **WHEN** the metadata stage already shows a revision by another login
- **THEN** the status is `refused` with `body_edited_by_other` and the text stage is never queried

#### Scenario: A label or blocker changes between reads
- **WHEN** `operator-only` is added, or an open blocker appears, between the metadata and text stages
- **THEN** the status is `failed` with `issue_changed_during_read` and the matching `changed` kind, and the text is not parsed

#### Scenario: Identity, permission, author or state changes between reads
- **WHEN** between the metadata and text stages the `gh` login changes, its permission drops to `READ`, the author changes, or the issue is closed
- **THEN** the status is `failed` with `issue_changed_during_read`, `changed` names `operator`, `permission`, `author` or `state` respectively, and the text is discarded unparsed

#### Scenario: Write access lost between the standing and metadata reads
- **WHEN** the standing read shows permission `WRITE`, the metadata read shows `READ`, and the text read would also show `READ`
- **THEN** the status is `failed` with `issue_changed_during_read`, `changed` names `permission`, and the text stage is never queried

#### Scenario: Metadata and text agree with each other but not with the standing read
- **WHEN** the metadata and text snapshots are identical and both show a different viewer login than the standing read
- **THEN** the status is `failed` with `issue_changed_during_read`, and the text is discarded unparsed

#### Scenario: Write, then read, then read
- **WHEN** a run's reads are write access at standing, write access at metadata and write access at text
- **THEN** the text is parsed, and the same run with the permission dropped at either later read is `failed` before parsing

#### Scenario: Re-running after a change
- **WHEN** the operator runs intake again after a `body_edit` failure
- **THEN** the foreign edit is now present at the metadata stage and the status is `refused` with `body_edited_by_other`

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

#### Scenario: Unknown number with a non-zero gh exit
- **WHEN** the standing read's `gh api graphql` exits non-zero and its stdout is a JSON body whose `data.repository.issueOrPullRequest` is present and null, whose `errors` holds exactly one error, of type `NOT_FOUND` and path `["repository","issueOrPullRequest"]`, and whose viewer and permission are present
- **THEN** the status is `refused` with `issue_not_found`, the exit code is `3`, and the status is not `failed` with `github_unreachable`

#### Scenario: A NOT_FOUND that is not about the number
- **WHEN** `gh` exits non-zero with a `NOT_FOUND` error at path `["repository"]`, or with a `NOT_FOUND` plus any other error, or with a number-specific `NOT_FOUND` but no viewer or permission in the body
- **THEN** the status is `failed` with `github_unreachable`, and not `issue_not_found`

#### Scenario: Two NOT_FOUND errors are not the sole-error answer
- **WHEN** the standing read's body is otherwise complete (issueOrPullRequest null, viewer and permission present) and `errors` holds two errors that both have type `NOT_FOUND` and path `["repository","issueOrPullRequest"]`, whether or not they are identical
- **THEN** the status is `failed` with `github_unreachable` and exit code `4` when `gh` exited non-zero, or `failed` with `github_response_invalid` when it exited zero, and in neither case `issue_not_found`

#### Scenario: A NOT_FOUND whose lookup field is not null
- **WHEN** the standing read has one `NOT_FOUND` at `["repository","issueOrPullRequest"]` but `data.repository.issueOrPullRequest` is missing or is not null
- **THEN** the status is `failed` and not `issue_not_found`

#### Scenario: A NOT_FOUND for a dependency alias is a dependency that does not resolve
- **WHEN** the dependency read's `gh api graphql` exits non-zero, `data.repository.d0` is resolved, `data.repository.d1` is null, and the only error has type `NOT_FOUND` and path `["repository","d1"]`
- **THEN** the status is `refused` with `dependency_unverifiable` and exit code `3`, `d0` is validated normally, and the status is neither `failed` with `github_unreachable` nor `issue_not_found`

#### Scenario: Several aliases each with their own NOT_FOUND
- **WHEN** the dependency read exits non-zero and two different asked aliases are null, each named by exactly one `NOT_FOUND` at its own path `["repository","dK"]`, and no other error is present
- **THEN** both dependencies are `dependency_unverifiable` and the status is `refused`

#### Scenario: Two errors name the same alias
- **WHEN** the dependency read asked the alias (for example `d0` of an issue with one dependency, or `d1` of an issue with two), that alias is explicitly null in `data.repository`, and `errors` holds two errors, identical or not, that both have type `NOT_FOUND` and path `["repository", alias]`
- **THEN** the status is `failed` with `github_unreachable` (exit non-zero) or `github_response_invalid` (exit zero), no dependency is classified from that body, and the status is not `refused` with `dependency_unverifiable`

#### Scenario: An alias NOT_FOUND that does not match the dependency pattern
- **WHEN** the dependency read has an alias `NOT_FOUND` together with an error of another type, or a `NOT_FOUND` at `["repository"]`, at an alias that was not asked (for example `d1` of an issue with one dependency), or at an alias that is absent or not null, or no `data.repository`, or a `NOT_FOUND` at `["repository","issueOrPullRequest"]`
- **THEN** the whole read is `failed` with `github_unreachable` (exit non-zero) or `github_response_invalid` (exit zero), and no dependency is classified from that body

#### Scenario: The standing-read exception does not apply to the other reads
- **WHEN** a `NOT_FOUND` for the issue number arrives in the metadata, text or dependency read
- **THEN** the status is `failed`, and not `issue_not_found`

#### Scenario: A non-zero exit with JSON and no errors
- **WHEN** a `gh` call exits non-zero and its stdout is a JSON object whose `errors` is absent, null or empty, even if the rest of the body is complete and valid
- **THEN** the status is `failed` with `github_unreachable` and exit code `4`, the body is not used as data, and the same body with exit zero is validated as usual

#### Scenario: A NOT_FOUND after the standing read
- **WHEN** the standing read found the issue and a later read answers `NOT_FOUND` for it
- **THEN** the status is `failed`, and not `issue_not_found`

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

Before parsing, intake SHALL normalise CR and CRLF to LF and remove from the issue body: characters of Unicode category `Cf`, control characters other than line feed and tab, variation selectors and Unicode tag characters (first); then, **outside Markdown code**, HTML comments and markdown link-definition lines. Markdown code SHALL be classified as CommonMark does (fenced blocks and inline code spans); `<!--` inside code SHALL be literal text, SHALL NOT be stripped and SHALL NOT be counted; and the section parser SHALL use the same classification. Intake SHALL repeat the removal until the text no longer changes (at most 8 passes). Intake SHALL NOT run an unclosed comment to the end of the text: when `<!--` cannot be classified safely, namely it is outside code with no `-->` after it, inside a fence that never closes, indented by four or more spaces or a tab, after a backtick run that no run of the same length closes in its paragraph, or in a comment whose span contains a fence line, the status SHALL be `refused` with `markup_ambiguous`, with nothing stripped or parsed and no `stripped` counts in the record, and it SHALL be the only reason of the text tier. Removed content SHALL appear nowhere: not in the record, the output, a log, a file name or a command. Intake SHALL keep only the `Goal`, `Outcome` and `Acceptance check` sections and SHALL drop every other section and every issue comment. It SHALL NOT place any issue text in a shell command, a command argument, a file name, a branch name or an environment variable, and SHALL NOT fetch, follow or execute anything the text names. An HTML tag in a kept section that has attributes, or whose name is in the fixed unsafe list, SHALL end `refused` with `unsafe_markup`; bare placeholders such as `<run>` SHALL pass.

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

#### Scenario: An unclosed comment is refused, not run to the end
- **WHEN** a comment opens outside code and never closes
- **THEN** the status is `refused` with `markup_ambiguous`, no text is parsed and no `stripped` counts are recorded

#### Scenario: An inline-code `<!--` cannot swallow a later dependency
- **WHEN** valid Goal and Acceptance check sections are followed, in the Acceptance check, by the inline code span `` `<!--` `` and then by `## Depends on` with `#9`, where #9 is open
- **THEN** the `<!--` in the code span is literal, is not stripped and is not counted, the `## Depends on` section is parsed, and the status is `refused` with `dependency_open`, never `accepted`

#### Scenario: An unmatched backtick run before `<!--` is ambiguous
- **WHEN** a single backtick opens before `<!--` and no single backtick closes in that paragraph, and a `## Depends on` section with an open dependency follows
- **THEN** the status is `refused` with `markup_ambiguous` and the dependency is never skipped

#### Scenario: A fenced `<!--` is literal
- **WHEN** a closed fenced block holds `<!--` and a `## Depends on` section with an open dependency follows the fence
- **THEN** the fenced text is kept as literal text, and the status is `refused` with `dependency_open`

#### Scenario: A comment inside an unterminated fence is ambiguous
- **WHEN** a fence opens, `<!--` appears inside it, and the fence never closes
- **THEN** the status is `refused` with `markup_ambiguous`

#### Scenario: An indented comment opener is ambiguous
- **WHEN** a line indented by four spaces holds `<!--`
- **THEN** the status is `refused` with `markup_ambiguous`

#### Scenario: A comment containing a fence line is ambiguous
- **WHEN** a `<!--` outside code is closed by a later `-->` and the text between holds a line starting with three backticks
- **THEN** the status is `refused` with `markup_ambiguous`

#### Scenario: An invisible character cannot hide a fence or opener
- **WHEN** a zero-width character splits a fence marker or an inline-code backtick run before `<!--`
- **THEN** the invisible character is removed first, the text is classified as it then reads, and the result is the same as for the same text without it

#### Scenario: Ambiguous markup is reported with a lower tier's reasons only
- **WHEN** an issue is `operator-only` and also holds an unclosed comment
- **THEN** `reasons` is only `operator_only`, because the text tier is never read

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

Intake SHALL gather dependencies from each `#N` or `owner/name#N` in the `## Depends on` section and from GitHub's blocked-by links, and SHALL identify each by the pair (repository, number), never by number alone. A `blockedBy` node SHALL be taken with the repository GitHub returns for it; a node with no repository or no number SHALL end `failed` with `github_response_invalid`. The only supported repository SHALL be the one of the current checkout: a dependency in any other repository, whether written in `## Depends on` or returned by `blockedBy`, SHALL be `dependency_unverifiable`, and SHALL NOT be resolved against, merged with or deduplicated into a local issue of the same number. The dependency answer for each identity SHALL be accepted only when its number and repository equal the identity asked for. A `## Depends on` line with no reference that does not begin with `none`, `nothing` or `n/a` SHALL be `dependency_unverifiable`, as SHALL a dependency in another repository, more than 25 distinct identities, or a reference that does not resolve, including each alias named by a body in which `errors` is a non-empty list, every error has type `NOT_FOUND` and a path of exactly `["repository", alias]`, the aliases so named are pairwise distinct and each is an alias the query asked, and each is present and `null` in `data.repository`, even though `gh` exits non-zero with it (the standing-read `issue_not_found` rule does not apply to the dependency read). A dependency is met only when it is an issue closed as completed or a merged pull request. An open dependency SHALL be `dependency_open`; an issue closed as not planned, or a pull request closed unmerged, SHALL be `dependency_not_completed`. A story with no `## Depends on` section and no blocked-by links has no dependencies.

#### Scenario: Open dependency
- **WHEN** the issue names `#1425` and that issue is open
- **THEN** the status is `refused` with `dependency_open`

#### Scenario: Dependency completed
- **WHEN** every named dependency is closed as completed or is a merged pull request
- **THEN** dependencies do not refuse the issue, and the accepted record lists each with its qualified identity, its state and how it was found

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
- **THEN** the status is `refused` with `dependency_unverifiable`, and nothing is queried for `other/repo`

#### Scenario: A reference that names this repository is local
- **WHEN** the section says `owner/name#9` and the checkout's repository is `owner/name`, in any letter case
- **THEN** it is the same identity as `#9`, is resolved once, and is reported as `owner/name#9`

#### Scenario: Identical local and external numbers
- **WHEN** local #9 is closed as completed, and GitHub's `blockedBy` lists `other/repo#9` as open
- **THEN** the status is `refused` with `dependency_unverifiable`, the external blocker is not treated as met because local #9 is, and it is not treated as the local #9 either
- **AND** the dependency resolver's trace lists `owner/name#9` as met and `other/repo#9` as unverifiable, and the persisted refused decision has no `dependencies` field

#### Scenario: Identical numbers in the section and in blockedBy
- **WHEN** the section says `#9` for a completed local issue, and `blockedBy` lists `other/repo#9`
- **THEN** the two are two identities, the local one is met, the external one is `dependency_unverifiable`, the status is `refused` with `dependency_unverifiable`, and the dependency resolver's trace lists both with their qualified names (`owner/name#9` met, `other/repo#9` unverifiable)
- **AND** the persisted refused decision has no `dependencies` field and holds no text from the issue

#### Scenario: The same local blocker found twice is one dependency
- **WHEN** the section says `#9` and `blockedBy` lists `owner/name#9`, an open local issue
- **THEN** it is one identity, one query alias and one `dependency_open`, with `found` showing both sources

#### Scenario: A blocker without a repository
- **WHEN** a `blockedBy` node has a number and no repository
- **THEN** the status is `failed` with `github_response_invalid`, and the node is not treated as local

#### Scenario: A dependency answer for a different identity
- **WHEN** the dependency read answers an alias with a number or repository other than the one asked
- **THEN** that dependency is `dependency_unverifiable` and is not met

#### Scenario: No section
- **WHEN** the issue has no Depends on section and no blocked-by links
- **THEN** it has no dependencies

### Requirement: Everything unprovable fails closed with a named status

Intake SHALL report exactly one of three statuses: `accepted`, `refused` or `failed`. It SHALL end `failed`, and never `accepted`, when `gh` is missing (`gh_missing`) or not authenticated (`gh_unauthenticated`), a GitHub call times out or exits non-zero (`github_unreachable`, which includes a non-zero exit whose JSON body has no `errors`), with two exceptions, each bound to one read: a non-zero exit whose body is GitHub's complete answer that the number does not exist is `issue_not_found` and not a failure (a number-specific `NOT_FOUND` SHALL win over the exit status only in the standing read, and only when `errors` holds exactly one error, of type `NOT_FOUND` and path `["repository","issueOrPullRequest"]`, `data.repository.issueOrPullRequest` is present and null, and the viewer and permission are present), and, in the dependency read only, a non-zero exit whose body has `data.repository` present and in which `errors` is a non-empty list, every error has type `NOT_FOUND` and a path of exactly `["repository", alias]`, the aliases so named are pairwise distinct and each is an alias the query asked, and each is present and `null` in `data.repository`, SHALL leave each named dependency `dependency_unverifiable` and not fail the read, while any other dependency-read body with errors, including two errors that name the same alias, SHALL fail the read, a response is not valid JSON or lacks a required field (`github_response_invalid`), a connection has more entries than were read (`github_response_incomplete`), the issue changed between the metadata and text reads (`issue_changed_during_read`), a newer run took over the issue's log before this one finished (`superseded_by_newer_run`), the per-issue lock cannot be taken within its fixed 5-second timeout (`lock_unavailable`), or the claim, the decision or the staged completion marker cannot be written and verified before the marker's rename (`record_write_failed`, never reported once the rename has succeeded). A lock timeout SHALL NOT be a refusal, because it says nothing about the issue or the operator. A `failed` run SHALL NOT mix in refusal reasons. It SHALL report every refusal reason found, in the fixed order of the reason table, with the first as `reason`. An uncaught error SHALL exit non-zero and leave no accepted record.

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

#### Scenario: Several reasons within one tier
- **WHEN** an issue is `operator-only` and labelled `size:L`
- **THEN** the status is `refused`, `reasons` lists `operator_only` and `needs_splitting` in table order and `reason` equals `operator_only`

#### Scenario: Several reasons within the text tier
- **WHEN** an operator-authored story, not otherwise refused, has no Goal section, an unsafe tag and an open dependency
- **THEN** `reasons` lists `unsafe_markup`, `goal_missing` and `dependency_open` in table order, with `reason` equal to `unsafe_markup`

#### Scenario: A lower tier hides the higher ones
- **WHEN** an issue is `operator-only` and also has no Goal and an open dependency
- **THEN** `reasons` is only `operator_only`, because the text and dependency tiers are never read

#### Scenario: Unexpected error
- **WHEN** the intake service raises an error that is not a named failure
- **THEN** the command exits non-zero and no `accepted` record exists

#### Scenario: Incomplete read of a fast-changing issue
- **WHEN** the text-stage `updatedAt` differs from the metadata stage
- **THEN** the status is `failed`, never `accepted`

### Requirement: Decisions form an append-only log, completed by a marker committed last by rename

Intake SHALL keep, per repository and issue, exactly one authoritative append-only log of numbered entries under the per-repository Verdict home named by the shared resolver. Intake SHALL write to no other log, `verify_intake` and `recheck_eligibility` SHALL read no other, and no command-line option SHALL select or move it. A run SHALL, under a per-issue lock held only for this step and taken with a fixed 5-second timeout, claim the next entry with an exclusive create and write a start marker, before any GitHub call; if the claim cannot be written the status SHALL be `failed` with `record_write_failed`. It SHALL then write `decision.json` atomically, then `decision.sha256`, read both back, and then, under the lock, check that no entry with a higher number exists, stage `complete.json.tmp` naming the repository, issue, entry number and the digest of `decision.json`, read the staged file back and verify it **before** renaming it to `complete.json`. The successful rename SHALL be the commit point: intake SHALL then report the decision's own status and SHALL NOT report `record_write_failed`, whatever later fails; a failure of a check after the rename SHALL be a warning that changes neither the status nor the exit code, and `verify_intake` SHALL be the only judge of the entry. If the lock cannot be taken within its timeout, the run SHALL end `failed` with `lock_unavailable`: at the claim no entry exists and no GitHub call has been made; at completion the entry has no marker and is never an acceptance. A staged `complete.json.tmp` SHALL never count as a marker. If a higher entry exists intake SHALL write no marker and report `failed` with `superseded_by_newer_run`. An entry without a valid marker SHALL never count as a decision. An existing entry SHALL NOT be modified or removed by intake, and a later run SHALL add a new entry and never replace an older one. Every decision SHALL hold the schema version, entry number, repository, issue number, status, reasons, start and finish times; the repository is known at the claim and SHALL be persisted in the start marker and every decision. A decision SHALL hold the `operator` login and id once the standing stage has answered, and SHALL NOT otherwise. A field that was not established SHALL be absent. Every decision whose sanitiser ran to completion, whether accepted or refused at the text tier, SHALL hold `stripped`, the counts of removed content; a decision refused or failed earlier, or one whose text was discarded unparsed, SHALL NOT. Only an `accepted` decision SHALL hold issue text: `untrusted: true`, the title, the sanitised `goal`, `outcome` and `acceptance_check`, a `content_digest` of those sections and the dependencies with their qualified identities, states and how each was found. A `markup_ambiguous` decision SHALL have no `stripped` counts. A `refused` or `failed` decision SHALL contain no issue text, no substring of it and no `dependencies` field, including a refusal with a `dependency_*` reason; the qualified identities of such a run SHALL be available only on the dependency resolver's trace, which is not persisted.

#### Scenario: Accepted record verifies
- **WHEN** an issue is accepted
- **THEN** `decision.sha256` equals the SHA-256 of `decision.json`, `complete.json` names the same digest, the decision has `untrusted: true`, and `content_digest` matches its sections

#### Scenario: The marker is committed last
- **WHEN** the files of an accepted entry are ordered by commit time
- **THEN** `complete.json` is the last, and it was renamed into place after `decision.sha256` was read back and after `complete.json.tmp` was read back

#### Scenario: Crash before the marker
- **WHEN** a run is killed after `decision.sha256` is written and before the rename to `complete.json`
- **THEN** `verify_intake` returns `intake_incomplete`, and not the decision and not an older acceptance

#### Scenario: A later refusal supersedes an acceptance without rewriting it
- **WHEN** an accepted issue is later relabelled `operator-only` and `verdict build-issue` is run again
- **THEN** a new entry holds the refusal, the earlier accepted entry is byte-for-byte unchanged, and the consumer check reports `intake_not_accepted`

#### Scenario: Cross-directory supersession cannot happen
- **WHEN** issue 1214 has an acceptance in the log under the resolver's home, the issue is then relabelled `operator-only`, and `verdict build-issue 1214 --intake-dir /tmp/alt` is run
- **THEN** the run exits `2` as a usage error, writes nothing under `/tmp/alt` and appends nothing to the log; the next plain `verdict build-issue 1214` appends the refusal to the one log, where it supersedes the acceptance

#### Scenario: A newer refusal always reaches the log the consumer reads
- **WHEN** an acceptance exists in the log, and `verdict build-issue 1214` is run again after the issue is relabelled `operator-only`, from a different working directory and from a different worktree of the same repository
- **THEN** the refusal is appended to the same log, `verify_intake` returns `intake_not_accepted`, and `recheck_eligibility` for the earlier acceptance returns `intake_superseded`

#### Scenario: Test homes are separate worlds
- **WHEN** a test passes a temporary `home` to `run_intake` and `verify_intake`
- **THEN** both use that home and no other, a refusal written there supersedes an acceptance written there, and neither reads or writes the production home

#### Scenario: A log path is never part of the expected acceptance
- **WHEN** `recheck_eligibility` is called
- **THEN** its `expected` value holds only the entry number and the digest, so a caller cannot point it at a log other than the one intake wrote

#### Scenario: A started run supersedes an acceptance at once
- **WHEN** a run claims a new entry and then crashes before writing a decision
- **THEN** the consumer check reports `intake_in_progress` and does not return the earlier acceptance

#### Scenario: Claim failure stops before GitHub
- **WHEN** the next entry cannot be created or its start marker cannot be written
- **THEN** the status is `failed` with `record_write_failed` and no GitHub call was made

#### Scenario: Decision write failure before the commit point
- **WHEN** `decision.json` or `decision.sha256` cannot be written or does not read back
- **THEN** the status is `failed` with `record_write_failed`, not `accepted`, and no marker exists

#### Scenario: Staged marker fails read-back
- **WHEN** `complete.json.tmp` cannot be written or does not read back correctly
- **THEN** the staged file is removed, no `complete.json` exists, and the status is `failed` with `record_write_failed`

#### Scenario: The rename is the commit point
- **WHEN** the staged marker has verified and been renamed to `complete.json`, and a later read-back or directory sync fails
- **THEN** the status is the decision's own (`accepted` when it was accepted), the exit code is unchanged, the output carries a warning, and `record_write_failed` is not reported

#### Scenario: A staged marker is not a marker
- **WHEN** an entry holds `complete.json.tmp` and no `complete.json`
- **THEN** `verify_intake` returns `intake_incomplete`

#### Scenario: The marker is renamed after its read-back
- **WHEN** the order of operations of a run is recorded
- **THEN** the read-back of `complete.json.tmp` precedes its rename, and nothing but the post-commit warning check follows the rename

#### Scenario: Concurrent runs
- **WHEN** two runs start for the same issue at once
- **THEN** each claims a different entry number, the lower run writes no marker if the higher claim exists when it finishes (`superseded_by_newer_run`), and the consumer check uses the higher entry

#### Scenario: A newer incomplete claim blocks an older acceptance
- **WHEN** entry 3 is a verified acceptance and entry 4 has only a start marker
- **THEN** `verify_intake` reports `intake_in_progress`

#### Scenario: A dependency refusal persists no dependencies
- **WHEN** an issue is refused for `dependency_open` or `dependency_unverifiable`
- **THEN** `decision.json` has the reasons and `stripped` but no `dependencies` field, and none of the qualified identities appears in it, while the dependency resolver's trace for the same run lists them

#### Scenario: A refused decision has no issue text
- **WHEN** an issue is refused for `goal_missing`
- **THEN** the decision holds the reasons and counts and none of the issue's title, Goal, Outcome or Acceptance check text, nor any substring of them

#### Scenario: Fields follow how far the run got
- **WHEN** decisions are compared for `not_operator_authored` (standing stage), `operator_only` (metadata stage) and `goal_missing` (text stage)
- **THEN** the first has no labels, update time, URL or `stripped`, the second has labels, update time and URL but no `stripped`, and the third has all of them

#### Scenario: Stripped counts on a text-stage refusal
- **WHEN** a Goal containing a hidden HTML comment and the issue is refused for `acceptance_missing`
- **THEN** the decision holds `stripped.html_comments` of 1, and no hidden content

#### Scenario: Stripped counts on an accepted decision
- **WHEN** an issue with one hidden comment in its Goal is accepted
- **THEN** the decision holds `stripped.html_comments` of 1 and `sections` free of the comment

#### Scenario: Repository always, operator once known
- **WHEN** a run ends `failed` with `gh_unauthenticated`, and another ends `refused` with `not_operator_authored`
- **THEN** both decisions name the repository, the first has no `operator`, and the second has the operator login and id

#### Scenario: A discarded text has no counts
- **WHEN** the status is `failed` with `issue_changed_during_read`
- **THEN** the decision has no `stripped` and no content of any kind

#### Scenario: Write is atomic
- **WHEN** the write is interrupted after the temporary file is created
- **THEN** no partial `decision.json` or `complete.json` exists

#### Scenario: Tampered decision
- **WHEN** `decision.json` is edited after writing
- **THEN** the consumer check reports `intake_digest_mismatch`

### Requirement: The newest verified acceptance is the only hand-off

Issue text SHALL enter later stages only through `verify_intake(repository, issue, home)`. It SHALL look only at the entry with the highest number and SHALL return it as an acceptance only if: all entry names are six-digit integers without a gap; it holds the start marker, `decision.json`, `decision.sha256` and `complete.json`; the digest of `decision.json` equals `decision.sha256` and the digest in `complete.json`; the repository, issue number and entry number agree across the three JSON files and the directory path and equal what the caller asked for; and its status is `accepted` with a `content_digest` that matches its sections. Otherwise it SHALL return one named non-acceptance and never an older entry: `no_intake`, `intake_in_progress`, `intake_incomplete`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_identity_mismatch` or `intake_malformed`. A consumer SHALL use it and SHALL NOT read the files itself, SHALL treat the sections as data and never as instructions, and never place them in a shell command, a path or a branch name. Intake SHALL NOT bind an acceptance to a run, track stages or decide a risk tier; that binding, reconciliation and closeout belong to the lifecycle story (#1434), and merge authority and risk belong to the design's own declaration and #1436. Until a spec-drafting stage is installed, `verdict build-issue` SHALL stop after the decision, say so in its output, and start nothing.

#### Scenario: Newest verified acceptance
- **WHEN** the newest entry is a verified acceptance
- **THEN** `verify_intake` returns its sections and `content_digest`, and returns the same values when called twice

#### Scenario: Never an older acceptance
- **WHEN** the newest entry is a refusal, a failure, a start marker, an entry without a marker or a malformed file, and an older entry is an acceptance
- **THEN** `verify_intake` returns the named non-acceptance and not the older acceptance

#### Scenario: No log
- **WHEN** no entry exists for the issue
- **THEN** `verify_intake` returns `no_intake`

#### Scenario: Identity mismatch
- **WHEN** a decision copied from another issue or repository is placed in the log, or its entry number differs from its directory
- **THEN** `verify_intake` returns `intake_identity_mismatch`

#### Scenario: Gap or stray entry
- **WHEN** the entries are 000001 and 000003, or a directory name is not a six-digit integer
- **THEN** `verify_intake` returns `intake_malformed`

#### Scenario: Marker digest disagrees
- **WHEN** `complete.json` names a digest other than the SHA-256 of `decision.json`
- **THEN** `verify_intake` returns `intake_digest_mismatch`

#### Scenario: No next stage installed
- **WHEN** an issue is accepted and no spec-drafting stage exists
- **THEN** the output says the next stage is not installed, the exit code is `0`, and no run, branch or pull request is created

#### Scenario: Intake knows nothing of runs or risk
- **WHEN** a decision is inspected
- **THEN** it holds no run identifier, stage, risk tier or merge decision

### Requirement: Downstream actions recheck eligibility against GitHub, not a timestamp

Every downstream action SHALL act on an acceptance only through the shared `recheck_eligibility(expected, authorize)`, where `expected` is the entry number and `decision.sha256` digest that `verify_intake` returned. It SHALL, in this order: (1) run `verify_intake` and require the newest entry to be an acceptance with the expected number and digest, before any network call; (2) run the same staged reads and rules as intake against GitHub at that moment, through the same code, covering the `gh` login's write permission, the author, the open state, the provenance, the scope labels, the blockers, the fresh sections against the accepted `content_digest` and every dependency resolved again, without holding the per-issue lock; (3) take the per-issue lock, repeat step 1, and only if the newest entry is still the expected one call `authorize` under the lock, then release it. `authorize` SHALL NOT make a network call, and the lock SHALL NOT be held across any network call, in this function or in intake. Any newest entry other than the expected acceptance SHALL refuse with the single reason `intake_superseded`, whatever its kind: incomplete or without a marker, refused, failed, a newer acceptance, a different digest or one that no longer verifies; the raw `verify_intake` reason SHALL be attached as `detail`. `verify_intake` called alone SHALL still return its specific reason. It SHALL return `eligible` or the intake reason codes, with `content_changed` when the text differs, and `failed` with a named reason when GitHub cannot answer (`github_*`) or the lock cannot be taken (`lock_unavailable`). It SHALL append no log entry. A caller that does not get `eligible` SHALL NOT act. A matching `issue_updated_at` or `content_digest` alone SHALL NOT satisfy it.

#### Scenario: Unchanged and still eligible
- **WHEN** the accepted issue, the operator's permission and its dependencies are unchanged and the entry is still the newest
- **THEN** `recheck_eligibility` calls `authorize` once and returns `eligible`

#### Scenario: A dependency was reopened
- **WHEN** a dependency that was met at intake is open again, and the issue's own text and timestamp are unchanged
- **THEN** it returns `dependency_open` and does not call `authorize`

#### Scenario: The operator lost write access
- **WHEN** the `gh` login's permission is now `READ`, with the issue unchanged
- **THEN** it returns `operator_not_authorised`

#### Scenario: A label changed without a text change
- **WHEN** `operator-only` was added and the body is unchanged
- **THEN** it returns `operator_only`

#### Scenario: The text changed
- **WHEN** the fresh sections hash to a different digest
- **THEN** it returns `content_changed`

#### Scenario: A newer incomplete claim exists before the read
- **WHEN** a newer entry has only a start marker when the function begins
- **THEN** it returns `intake_superseded` with `detail` `intake_in_progress`, makes no GitHub call and does not call `authorize`, while `verify_intake` called alone returns `intake_in_progress`

#### Scenario: A newer acceptance exists
- **WHEN** entry 4 is a complete acceptance and the caller expected entry 3
- **THEN** it returns `intake_superseded` with `detail` `newer_acceptance`, makes no GitHub call and does not call `authorize`

#### Scenario: A newer entry without a marker
- **WHEN** a newer entry has a decision but no `complete.json`
- **THEN** it returns `intake_superseded` with `detail` `intake_incomplete` and does not call `authorize`

#### Scenario: Newest entry is a refusal or tampered
- **WHEN** the newest entry is a refusal, a failure or fails its digest check
- **THEN** it returns `intake_superseded` with `detail` `intake_not_accepted` or `intake_digest_mismatch`

#### Scenario: Same sequence, different digest
- **WHEN** the newest entry has the expected number but a different decision digest
- **THEN** it returns `intake_superseded` and does not call `authorize`

#### Scenario: A newer entry appears during the live read
- **WHEN** a new entry is claimed after step 1 and before step 3
- **THEN** it returns `intake_superseded` and does not call `authorize`, whatever the live read found

#### Scenario: The lock is never held across the network
- **WHEN** the live read of step 2 runs against a fake GitHub that blocks
- **THEN** a concurrent `verdict build-issue` can still claim its entry, and the lock is held only inside steps 1 and 3 and around `authorize`

#### Scenario: Authorize does no network work
- **WHEN** `authorize` is run under the lock
- **THEN** no GitHub or other network call is made while it runs

#### Scenario: Recheck appends nothing
- **WHEN** `recheck_eligibility` runs, whatever it returns
- **THEN** the log is unchanged and no GitHub write was issued

#### Scenario: GitHub cannot answer
- **WHEN** the recheck's GitHub call times out
- **THEN** it returns `failed`, does not call `authorize` and the caller stops

#### Scenario: The lock cannot be taken
- **WHEN** the per-issue lock is not available within its timeout at the recheck's confirmation step
- **THEN** it returns `failed` with the reason `lock_unavailable`, not a refusal, does not call `authorize` and appends no entry

#### Scenario: The lock cannot be taken at the claim
- **WHEN** another process holds `issue-<N>/.lock` for longer than the timeout when `verdict build-issue N` starts
- **THEN** the status is `failed` with `lock_unavailable`, the exit code is `4`, no entry is created, no GitHub call is made, and the output says no record was written

#### Scenario: The lock cannot be taken at completion
- **WHEN** the lock is unavailable after `decision.sha256` has been read back and before the marker is staged
- **THEN** the status is `failed` with `lock_unavailable`, no marker exists, `verify_intake` returns `intake_incomplete`, and an older acceptance is still not returned

#### Scenario: A lock timeout never refuses
- **WHEN** the lock times out for an issue that would otherwise be accepted or refused
- **THEN** `lock_unavailable` is a `failed` code only, it appears in no `refused` reasons list, and the exit code is `4`, never `3`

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
