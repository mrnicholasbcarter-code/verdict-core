# Spec Delta: pr-watch reports to GitHub

This narrows the bod358 `pr-watcher` requirement "Watcher capability excludes mutations" by one marker-bound comment write. That change is not archived, so the narrowing is stated here and archiving carries both.

## ADDED Requirements

### Requirement: pr-watch reports transitions as GitHub comments

`verdict pr-watch` SHALL report each transition it already emits (a new failure that is RETRY or REPAIR, and BLOCKED) as a comment on the watched pull request. The comment SHALL carry the hidden marker `<!-- verdict-pr-watch:<repo>#<pr> -->`, SHALL be created once per pull request and edited in place afterwards, and SHALL list the latest classification per head. The watcher SHALL make at most one comment write per pull request per run. It SHALL write nothing for READY, NO_ACTION, PENDING or an idle run.

#### Scenario: First transition on a PR
- **WHEN** a watched PR first becomes RETRY, REPAIR or BLOCKED on a head
- **THEN** one comment with the marker is created on that PR

#### Scenario: Later transition on the same PR
- **WHEN** the same PR has a new transition on the same or a new head
- **THEN** the existing marker comment is edited and no second comment is created

#### Scenario: Same transition seen again
- **WHEN** a run observes a transition whose idempotency key (repo, PR, head, classification) is already recorded
- **THEN** it writes nothing

#### Scenario: Idle run
- **WHEN** every watched PR is green, pending or unchanged
- **THEN** the run writes no comment and calls no model

#### Scenario: Two transitions in one run
- **WHEN** one PR has two new transitions in a single run
- **THEN** exactly one write is made for that PR

### Requirement: A blocked pull request is handed over on its issue once per head

When a transition is BLOCKED, the watcher SHALL also post one comment on the issue named by the single `Refs #N` line of the PR body, with the marker `<!-- verdict-pr-watch:<repo>#<pr>:<head>:handover -->` where `<head>` is the full head SHA, at most once per (PR, head). The watcher SHALL look for that exact marker among the issue's comments, written by the watcher's own identity, before it creates one. Later transitions SHALL NOT edit it. A PR body without exactly one `Refs #N` SHALL get the PR comment only.

#### Scenario: Blocked on a delivered PR
- **WHEN** a PR whose body says `Refs #1272` becomes BLOCKED on head H
- **THEN** one handover comment is posted on issue 1272 and none again for H

#### Scenario: Marker names the head
- **WHEN** a handover comment is created
- **THEN** its marker contains the exact head SHA

#### Scenario: Killed after GitHub accepts the comment
- **WHEN** the process dies after the comment is created and before the queue entry is acknowledged
- **THEN** the next run finds the marker on the issue, records the entry as sent and creates no second comment

#### Scenario: Marker from another author
- **WHEN** a comment carries the handover marker but was written by another identity
- **THEN** it does not count as the handover and the watcher still posts its own

#### Scenario: Blocked on a new head
- **WHEN** the same PR is BLOCKED again on a new head
- **THEN** one further handover comment is posted for that head

#### Scenario: No issue reference
- **WHEN** a BLOCKED PR body has no `Refs #N`, or more than one
- **THEN** only the PR comment is written

#### Scenario: Retry and repair do not reach the issue
- **WHEN** a transition is RETRY or REPAIR
- **THEN** no issue comment is posted

### Requirement: pr-watch takes the issue and repository from the delivery resolver and keeps its state per repository

The watcher SHALL take the repository and the `Refs #N` issue from the shared origin resolver owned by the delivery module, and SHALL NOT parse remotes or PR bodies itself. A `Refs #N` that does not match the issue bound to the PR by #1434's durable `(repository, issue, content_digest)` binding SHALL be ignored, and the report SHALL go to the PR only. Its state and digest SHALL live in the Verdict home of the watched repository, never in a location derived from the current directory.

#### Scenario: Resolver is shared
- **WHEN** the watcher modules are searched for their own remote-URL or `Refs` parsing
- **THEN** none exists and a test enforces it

#### Scenario: Reference does not match the binding
- **WHEN** a PR body says `Refs #99` and the binding names issue 1272
- **THEN** no issue comment is written and the PR comment is

#### Scenario: Run from another directory
- **WHEN** `verdict pr-watch` runs from a directory outside the repository
- **THEN** it reads and writes the same state and digest as from inside it

### Requirement: The watcher creates no labels and applies no merge authority

The watcher SHALL NOT create or edit a label, apply any label (including `merge:auto`), merge, approve or close. The only labels this work may touch are the fixed ones the operator allows, `wip` on a design PR it opens itself and `acceptance-red` on an alert it creates itself, and the watcher creates no such alert.

#### Scenario: No label call
- **WHEN** the watcher's client methods and call sites are enumerated
- **THEN** no label, `merge:auto` or merge call exists and a test enforces it

### Requirement: The watcher's only added write is a marker-bound comment

The watcher's GitHub client SHALL remain an allow-list. It SHALL gain exactly one write capability, `upsert_comment`, which creates or edits a comment carrying the watcher's own marker and SHALL refuse to edit any comment that lacks the marker. It SHALL have no method to merge, approve, close, label, push, request review or change draft state. The existing bounded rerun is unchanged. Comment text SHALL be built only from escaped fields (names, classification, counts, a link to the failing job): no raw log, no `@mention`, no closing keyword.

#### Scenario: Mutation methods
- **WHEN** the client's methods are enumerated
- **THEN** only the read methods, the bounded rerun and `upsert_comment` exist, and a test fails if another write is added

#### Scenario: Foreign comment
- **WHEN** `upsert_comment` is asked to edit a comment without the watcher's marker
- **THEN** it refuses and changes nothing

#### Scenario: Hostile PR title or check name
- **WHEN** a check name contains `@owner` or `Closes #1`
- **THEN** the posted comment contains neither as active text

### Requirement: Comments are sent from a durable queue and never dropped

The watcher SHALL record each comment event in durable state before the first write. A failed write SHALL stay queued with a raised retry count and be retried by the next run until a cap, after which it SHALL be kept, no longer attempted, and shown in the `--json` result and the digest file. The local digest file SHALL remain written whether or not GitHub is reachable.

#### Scenario: GitHub fails once
- **WHEN** a comment write fails
- **THEN** the event stays queued with its retry count raised and the next run retries it

#### Scenario: Retry cap reached
- **WHEN** an event has failed the maximum number of times
- **THEN** it is not attempted again, is not removed, and is reported in the result

#### Scenario: Interrupted run
- **WHEN** a run is killed after queueing and before sending
- **THEN** the next run sends the queued comment once

#### Scenario: GitHub unreachable
- **WHEN** every write fails
- **THEN** the digest file still has each event once

### Requirement: Linear is removed from pr-watch

`verdict pr-watch` SHALL NOT contain a Linear client, import, queue or environment variable. `--linear-team` SHALL be accepted for one release as a deprecated no-op that prints one warning line on stderr, and SHALL be removed after. Stored `pending_events` that name a Linear issue SHALL be discarded on load, counted in the result and sent nowhere. The installed timer unit SHALL NOT pass `--linear-team`.

#### Scenario: Deprecated flag
- **WHEN** `verdict pr-watch --linear-team ENG` runs
- **THEN** it warns once on stderr, behaves as if the flag were absent and exits as it otherwise would

#### Scenario: Old state file
- **WHEN** the state file contains Linear `pending_events`
- **THEN** it loads, the events are discarded and counted, and nothing is sent

#### Scenario: No Linear remains
- **WHEN** the source tree is searched for the Linear client and its configuration in the watcher modules
- **THEN** none is found, and a test enforces this

### Requirement: pr-watch yields to an active repair loop

While a pull request's `ci_repair.json` is `active`, pr-watch SHALL only report on it and SHALL NOT rerun its checks. A `REPAIR` classification SHALL never cause a push.

#### Scenario: Loop active
- **WHEN** pr-watch sees a red PR whose repair loop is active
- **THEN** it records and reports the classification and requests no rerun

#### Scenario: Repair classification
- **WHEN** pr-watch classifies a PR as REPAIR
- **THEN** no push, commit or branch write happens
