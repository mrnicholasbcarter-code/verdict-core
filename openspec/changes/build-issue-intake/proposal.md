# Verdict takes a GitHub story only through a checked intake (`verdict build-issue`)

## Why

Today the goal for a Verdict-built story is hand-written by the controller. Story #1191 (2026-11-20) needed attempts 7 to 15 of hand-tuned goal text. The backlog already holds the real wording, in GitHub issues with `## Goal` and `## Acceptance check` sections, but nothing checks an issue before Verdict acts on it, and issue text is attacker-reachable input on a public repository.

On 2026-11-23 the operator decided that Verdict builds only an issue the operator names, and only after a checked intake ([ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md) decisions 1 and 5; epic #1432 lifecycle state INTAKE). This change is that intake. It advances the mission: it replaces hand-tuned goal text with a checked read of the real backlog, so accepted work needs fewer failed attempts, and it keeps untrusted text away from models and shells.

This is a slow-lane change. It sets who and what Verdict will act on, and it is the first place issue text enters the pipeline. The operator approves this design before anything is built.

## What Changes

- New `verdict build-issue N` command. `N` is one issue number in the repository of the current checkout. Verdict never picks an issue, lists issues or searches the backlog.
- A read-only, staged GitHub check (GraphQL queries through the existing `gh` login, argument lists only). Authorization comes before text: the operator's standing and the issue's provenance and scope are read first and the title and body are requested only after they pass, so the text of an issue the operator may not name is never retrieved. It accepts the issue only if all of these hold:
  - it exists, is an issue (not a pull request) and is open;
  - the `gh` login opened it, and that login has write access to the repository;
  - it is labelled `type/story`, and is not labelled `operator-only`, `epic`, `size:L` or `size:XL`;
  - no one other than the operator edited its body, and the operator applied the `type/story` label (new, see Approval points A);
  - it has one non-empty `## Goal` and one non-empty `## Acceptance check` section, within size limits;
  - every dependency it declares (`## Depends on` references and GitHub's own blocked-by links, each identified by repository and number; only this repository is supported) is a completed issue or a merged pull request, and every declared dependency can be checked.
- Issue text is data. Hidden content (HTML comments outside Markdown code, invisible and control characters, link-definition lines) is stripped before anything is parsed, and markup that cannot be classified safely is refused as `markup_ambiguous`. Other angle-bracket text such as `<run>` stays, as plain data. Only the `Goal`, `Outcome` and `Acceptance check` sections are kept. Nothing is placed in a shell command, a file name or a branch name. Comments on the issue are never read.
- Three named statuses: `accepted` (exit 0), `refused` (exit 3) and `failed` (exit 4). Every refusal and failure carries stable reason codes. Anything the check cannot prove ends `failed` or `refused`, never `accepted`.
- An append-only decision log per issue under the per-repository Verdict home (never the working directory). A run claims its entry before it calls GitHub, then writes a digest-bound `decision.json`. An accepted decision is immutable and can never be consumed once a newer entry exists: a later refusal, failure, crash or interrupted run supersedes it. Only an accepted decision holds issue text: the sanitised sections.
- A decision counts only once its completion marker has been staged, read back and renamed into place last (the rename is the commit point), after the decision and its checksum read back, and only if no newer entry exists; `verify_intake` returns only the newest entry, validates its identity, and never an older one. A shared `recheck_eligibility(expected, authorize)` checks the expected entry number and digest before any network call, runs the same reads and rules against GitHub again (permission, labels, blockers, dependencies reopened, text), and confirms the entry is still the newest under the lock before it authorizes; any newer entry, a newer acceptance included, refuses. The lock is never held across a network call. A matching timestamp or digest proves nothing about those.
- `verify_intake` is the one way a consumer reads the log. It is the hand-off to spec drafting (#1271) and to the lifecycle (#1434), which owns the `(repository, issue, content_digest)` to run binding, stages, reconciliation and closeout. Until spec drafting exists, the command stops after the decision and says so.
- Intake never builds, pushes, opens a PR, writes to GitHub (no label, comment, close or assignment), calls a model, approves or merges. It never reads, assigns or implies a risk tier: the merged design declares risk, and merge authority is #1436's.

## Capabilities

### New Capabilities

- `story-intake`: check one operator-named GitHub issue and hand a sanitised goal to the next stage, or refuse with a named reason.

## Impact

Affected:
- a new intake module under `verdict/orchestration/` and a `build-issue` subcommand (`verdict/commands/parsers_*.py`, `dispatch.py`, `cli.py`);
- a `build-issue` entry in `verdict/actions/registry.py`;
- reuse of the argument-list command runner from `verdict/orchestration/deliver_publish.py`, and of the shared origin resolver and per-repository Verdict home that delivery owns (`deliver-hands-off`). The build of intake waits for that resolver; intake writes no remote parser of its own;
- no `.gitignore` change: the log lives under the Verdict home, not in the checkout;
- docs/CLI_REFERENCE.md; a decision entry in docs/decisions/LOG.md after approval.

No change to orchestrate, receipts, deliver, vgate, eligibility, spend or merge policy. No new dependency, no model call, no service or timer, so no new `verdict setup` step. The existing `github_delivery` doctor row already checks the `gh` login and repository permission that intake needs.

Related stories, not designed here:
- #1271 (SB3, spec drafting) consumes the accepted intake record. Its depends-on line already names SB2.
- #1272 (SB4, red-CI loop) comes after delivery and does not touch intake.
- #1434 (S02, lifecycle) calls `verify_intake` as its INTAKE step, maps the three statuses to its states and owns the run binding.
- #1436 (S04, merge authority) is independent: intake never merges and never decides risk tier.

## Evidence boundary

- **KNOWN** (read on 2026-12-12 from the live repository):
  - ADR-052 decisions 1 and 5, and the issue text of #1270, fix the accept rules and the untrusted-text rule.
  - GitHub's GraphQL API returns, in one read, the author (with numeric id), labels, blocked-by links, body edit history (`userContentEdits`) and label events with their actors, and `viewerPermission`. A real query for #1270 and #1271 returned all of these, with no further pages.
  - The `gh` login is the repository operator: `viewer.databaseId` 243571768 equals the author id of #1214, #1270 and #1271, and permission is `ADMIN`.
  - The repository is public. Anyone can open an issue; any collaborator with write access can edit a body or a label.
  - Of 102 `type/story` issues (75 open), all 102 were opened by the operator; 0 have CR characters; 1 contains a zero-width joiner (#1301); 0 contain HTML comments; 5 are labelled `operator-only`; 0 are also labelled `epic`.
  - The longest Goal, Outcome or Acceptance check section is 3,077 characters.
  - Of the 75 open stories, 37 have no `## Depends on` section, 38 do, and 12 stories carry prose-only dependency text such as "SB2 (build-issue) merged" that names no issue number.
  - A throwaway prototype of these rules (not committed) classified the 75 open stories as 33 accepted and 42 refused. Counted by the first reason in table order: 12 `dependency_open`, 10 `dependency_unverifiable`, 7 `goal_missing`, 6 `needs_splitting`, 4 `operator_only`, 3 `acceptance_missing`. None failed the provenance check (12 open stories have edit history, all by the operator). #1214, the ADR-052 trial story, is accepted. #1248 is `operator_only`. #1461 has no Goal section. #1430 depends on #1425, which is open. #1270 itself is refused as `dependency_unverifiable`, because its line says "SB1 (deliver) merged" and names no number.
- **INFERRED:** an intake that refuses at this rate will mostly send the operator to fix issue text, not to override Verdict. The 12 stories with prose-only dependency lines (10 of them refused for nothing else) are real stories whose dependency prose names no number. Whether the operator wants those refused is Approval point C.
- **NOT AVAILABLE:** a measured reduction in failed attempts per story. That needs the proof runs in epic #1432 (three unscoped runs in a row to a ready PR).

## Acceptance criteria

- `verdict build-issue 1214` on installed main exits 0 with status `accepted`, and writes a decision whose digest verifies and which `verify_intake` returns.
- An `operator-only` issue, an issue missing its Goal section and an issue with an open dependency are each refused with exit 3 and the named reason `operator_only`, `goal_missing` and `dependency_open`.
- An issue whose Goal hides an instruction in an HTML comment or in zero-width characters is accepted or refused on its visible text only, and the hidden text appears nowhere in the record, the output or any command.
- When GitHub cannot be read, or its answer is incomplete or changes mid-read, the status is `failed` with exit 4. It is never `accepted`. Text read under a changed state is discarded unparsed.
- A refused, failed or interrupted later run leaves the earlier acceptance unchanged on disk, but `verify_intake` no longer returns it.
- For a foreign, `operator-only`, epic, oversized or foreign-edited issue, no query ever selects the issue's title or body.
- No GitHub write, no model call and no push happens in any outcome. A test pins this on the code, and the live checks confirm it on the real account.
- `openspec validate build-issue-intake --strict` and the vendored validator both pass.

## Approval points

The operator is asked to approve the design as a whole, and in particular these points that go beyond the wording of ADR-052 decision 1. Each one only makes intake stricter:

- **A. Provenance beyond "the operator opened it".** Opening an issue does not mean the operator wrote its current text: a collaborator can edit the body or apply a label later. Intake refuses when anyone but the operator edited the body, or applied `type/story`. Cost on the live backlog: 0 of 75 open stories.
- **B. Scope.** Intake also refuses issues labelled `epic`, `size:L` or `size:XL` (`epic_issue`, `needs_splitting`), because the way of working sizes a story at one pull request of about 400 changed lines and epic #1432 says to split `size:L`. Cost on the live backlog: 7 open `size:L` stories would be refused, 3 of them for nothing else.
- **C. Dependencies must be checkable.** A `## Depends on` section whose lines name no `#N` and say "none" in no form is refused as `dependency_unverifiable`, because "SB2 merged" cannot be checked. The alternative is to ignore such prose, which would let an unmet dependency through. Cost on the live backlog: 12 of 75 open stories, 10 of them for nothing else, among them #1270 itself and its siblings #1271 and #1272, until their lines name the story they wait for.
