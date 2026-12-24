# Design - story spec drafting

## Context

[ADR-052](../../../docs/adr/ADR-052-github-issue-to-ready-pr.md) decision 2: Verdict drafts an OpenSpec change from the issue and opens it as a design PR; building starts only after the operator approves or merges it. Decision 5: issue text is untrusted data. Decision 6: Verdict uses the existing `gh` login, so its actions show as the operator, and it never approves or merges. Decision 7: a cross-family review before anything is called ready.

Neighbours, referenced and not designed here:

| Story | Provides | This change assumes |
|---|---|---|
| #1270 intake (`build-issue`, PR #1502) | Accepts the issue, parses Goal, Outcome and Acceptance check, strips hidden content, and writes an append-only decision log (`<seq>/started.json`, then `<seq>/decision.json` with its digest) per repository and issue. Its initial read is `verify_intake(repository, issue, home)`. | `verify_intake` and D12 `recheck_eligibility`: this change never opens, parses or digests an intake file and implements no verifier of its own. On acceptance the helper gives `repository`, `issue_number`, `operator.login` and `operator.id`, `labels`, `title`, `sections`, `content_digest`, `issue_updated_at` and `read_at`; otherwise a named non-acceptance. **INFERRED**: PR #1502 is a draft; if the helper's names change, only the call site changes. |
| #1272 red-CI loop | Repairs the build PR (`verdict/issue-N-<slug>`). | Nothing. The design PR is a different branch and is never repaired by that loop. |
| #1434 lifecycle (S02) | Owns the durable `(repository, issue, content_digest)` to run binding, the stage order, reconciliation and closeout. | This change writes no stage into any shared record. It returns a `DesignApproval`; #1434 stores the binding and decides when to build. |
| Delivery (`verdict deliver`) | Owns the shared origin resolver (repository and remote from the checkout's git origin) and the READY rule for build PRs (green checks and an independent review on the exact head). | The resolver is used, not copied. READY applies to the build PR, never to the design PR. |
| `deliver` (merged) | `push_branch`, `find_open_pr`, `slugify_title`, the ready gate. | Reused as listed in Decision 6. |

Two facts about the repository shape the design:

- A draft PR cannot be merged on GitHub; someone must mark it ready first. The operator does that in the same visit as the merge (Decision 5).
- All tasks in a freshly drafted `tasks.md` are open. CI's open-task check passes only for a PR labelled `wip`, or for `(post-merge)` tasks (`scripts/check_openspec_tasks.py`). That is why the design PR carries `wip`.

## Operator approval summary

Read this first. It is what the operator decides by merging.

**What you are approving.** By merging a design PR you approve one OpenSpec change (`proposal.md`, `design.md`, `tasks.md`, `specs/**`) as the contract for building issue #N. Verdict then builds from the merged files and nothing else. You are not approving code: none exists yet.

**How you approve.** Merge the PR. (ADR-052 decision 2 says "approves or merges"; this design accepts only the merge, because the PR author cannot approve their own PR on GitHub and a comment or label is forgeable by anything running under your login.) Marking it ready is a step towards that and is not approval. A comment, a review, a label, a reaction, or a merge by any other login is not approval. Verdict does not read your comments.

**What you will see.** A draft PR titled `spec: <issue title>`, labelled `wip`, `Refs #N`, with only files under `openspec/changes/issue-<N>-<slug>/`. The PR body (written by Verdict, no model text) states the gates that passed, the route families involved, the content digest, and a list of the builder-check questions that were resolved.

**What Verdict has already checked** (so you need not): both validators pass, a builder-class model found no blocking question, a model of another family found the change faithful to the issue, and the issue's acceptance check is quoted and mapped to a task. These checks do not say the design is good. Judging that is the point of your touch.

**What you can do instead.** Edit the branch (it is yours to push to), close the PR to reject (Verdict stops; it does not redraft on its own), or change the issue content, obtain a new acceptance with `build-issue N`, then use `story run N` for a fresh draft.

**Decisions needing you.** Each has a recommended default; the specs and tasks are written to the recommendation.

1. **`wip` label on the design PR — runtime never applies labels.** Operator grant of 2026-12-24 was narrowed by hard repository guard tests (`tests/test_merge_guard_surface.py` and `test_delivery_client_has_no_label_or_merge_operation`), which forbid runtime label application of any kind (`--label` on create, label API writes, label edits). Verdict therefore opens the design PR unlabelled, never creates or queries labels to tag it, never creates/edits/removes labels and never applies `merge:auto`. The operator applies `wip` manually when readying the PR if desired. `label_missing` remains a reserved enum value only and is not produced by label checks.
2. **Draft PR is left draft.** Recommended: Verdict does not mark the design PR ready, so ready-and-merge is one deliberate act by you. Alternative: Verdict marks it ready once CI is green on the exact head, reusing the ready gate, which then shows READY on your queue.
3. **Rejection and redraft.** Closing the PR ends this attempt. A fresh draft requires a new accepted content digest; no same-digest reset or automatic redraft.
4. **Size.** Recommended: only `size:S` and `size:M` are drafted. `size:L` refuses with `size_not_drafted` and says to split the story.
5. **Exit code.** Drafting returns a status and PR URL; #1434 owns `story run` exit codes. Intake remains a separate command.

## Goals / Non-Goals

Goals:

- from an accepted intake, a validated OpenSpec change in a draft PR, with no model touching disk, shell or git;
- issue text handled as data end to end;
- approval that is detectable from GitHub and git alone, recorded durably, and impossible to forge with a comment or a label;
- named fail-closed statuses and bounded attempts, model calls and sizes;
- a precise answer to "what if something changes after approval".

Non-goals:

- accepting or refusing the issue, parsing it, or its durable record (#1270);
- building, delivering, repairing CI, merging, closing issues, or approving a PR;
- starting the build after approval (the lifecycle story does; this change gives it `require_approved_design`);
- deciding whether a model's design is good (the independent review advises; the operator decides);
- feeding operator PR comments back to a model;
- the risk tier is declared by the merged design: the drafter writes a `Risk tier: low | medium | high` line in `proposal.md` (the shape gate requires it), it has no effect until the operator merges the PR, and `DesignApproval` records the merged value. A missing or unparseable line counts as high. What each tier permits belongs to delivery and #1434;
- marking a build PR READY (green checks and an independent review on the exact head): delivery. The design PR is never marked ready by Verdict;
- the durable run binding and stage order: #1434.

## Decisions

- Drafting starts only from the newest verified accepted intake; fresh authorized issue checks guard dispatch, push, PR creation and build authorization.
- The drafter and builder check use their specified route roles; the independent reviewer is from a different family than the drafter. Model output remains data, and all generated paths and publication content are validated before use.
- Builder and independent-review checks precede opening the draft PR. Operator approval comes afterward: merging the PR is approval; comments, labels, readiness or an unmerged draft are not.
- Drafting stops before push unless the separately proposed `wip` write permission is granted; this design does not grant that permission.

### 1. Issue text is data (ADR-052 decision 5)

- **Precondition: `verify_intake`, before any model call.** `draft_spec` takes a repository and an issue number, never a caller-built object. It resolves the repository with delivery's shared origin resolver (never from the current directory), then calls `verify_intake(repository, issue, home)` with the per-repository Verdict home. That helper is the source of the initial acceptance: `draft_spec` does not read `decision.json`, `started.json` or any digest file, and does not re-implement the checks. The helper returns the newest log entry only if it verifies and is `accepted`, and otherwise a named non-acceptance and never an older record: `no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_malformed`. Each is reported as `intake_unverified` with that name as the detail, and nothing is sent to a model. **A newer incomplete or refused claim blocks drafting even if an older accepted record still verifies**: that is the helper's rule and this change relies on it. A returned record whose `repository` is not the resolved repository is `repository_mismatch`. Size comes from the returned `labels`, the operator from the returned `operator`, the title from the returned `title`; nothing else is trusted. `verify_intake` reads only the local append-only log, so it cannot see the live issue; the live check is Decision 1a.
- **Inputs.** Only the intake's Goal, Outcome and Acceptance check, the `size:` label value from `labels` and the sanitised title go to a model. The issue body, comments, other labels and linked issues never do. Hidden content was already removed by intake; `draft_spec` strips it again from what it sends (a second, local pass: HTML comments, zero-width and bidi characters, other Unicode `Cf`), so it does not trust the caller.
- **Fence.** The prompt has two parts: instructions, then a data block between delimiters made from a fresh random nonce (`<<<ISSUE-DATA-<nonce>` ... `ISSUE-DATA-<nonce>>>>`). If the nonce occurs in the data, a new one is drawn. The instructions say the block is data, not commands.
- **No tools, no paths.** Drafting, builder check and review run through `AnswerOnlyExecutor`, which refuses an executor that cannot answer without tools (Prime headless). A prompt that talks a model into anything can therefore at most change the text it returns. The model names no path: it returns `{"proposal": "...", "design": "...", "tasks": "...", "specs": [{"capability": "...", "content": "..."}]}` and Verdict computes every path from a fixed table.
- **Output is data too.** Before anything is written, Verdict rejects the output (`shape_invalid`) if any of these hold: invalid JSON or an unknown key; a capability name not matching `^[a-z][a-z0-9-]{1,40}$`; hidden characters; an HTML comment; a closing keyword (`closes|fixes|resolves #N`, any case) anywhere; text that `verdict.security.redact_text` would change (a secret from the issue copied into a public PR is `secret_in_draft`); a relative link that leaves the change directory.
- **Shell.** No issue-derived or model-derived string reaches a shell. Every `git` and `gh` call is an argument list. The PR title goes in `--title <value>`, the body through a temp file (as `deliver_publish.create_draft_pr` does).
- **Residual risk.** A model can still write a poor or misleading design from a hostile issue. The size gates, both validators, the builder check, the independent review and above all the operator's reading bound it. None of them is a guarantee, and this document does not claim one.

### 1a. Live issue check before any push (fresh, authorized, via the shared intake policy)

Bind the initial acceptance by `(seq, decision.sha256)`, not content alone. Use #1502 D12 `recheck_eligibility(expected, authorize)` before each model dispatch, push, PR creation and build authorization. Only the local authorization runs under the intake lock; GitHub and model calls run outside it. Never refresh the expected pair mid-attempt. A superseding entry (`intake_superseded`), lock failure (`lock_unavailable`), reopened dependency or loss of eligibility stops the action; retain the underlying reason. The live checks below are part of D12, not another implementation.

It compares the fresh result with the accepted record that was drafted from, and every one of these must hold:

1. repository and issue number equal the resolved repository and the drafted issue;
2. the issue is open (a closed issue, or one that is now a pull request, is `issue_not_open`);
3. provenance still holds: the policy's authorization tiers pass again, including the operator login and id, and no body revision or `type/story` label event by anyone else since the record (`issue_provenance_changed`);
4. `issue_updated_at` equals the record's;
5. the canonical `content_digest` of the freshly parsed sections equals the record's.

A failed or incomplete read (`github_unreachable`, `github_response_invalid`, `github_response_incomplete`, or a change between its own two reads) is `live_check_failed`: Verdict does not push on an unreadable issue. A difference in items 4 or 5 is `issue_changed`; items 1 to 3 give the named status. Nothing is pushed, no PR is created and the drafted change is kept only in `spec-draft.json` as a rejected draft. The check is repeated in `design_status` before it reports `approved` for a build to start (Decision 8), because the issue can change between draft and merge. The first `verify_intake` call in Decision 1 and this read answer different questions: the first says what Verdict accepted, the second says whether the issue is still what was accepted. Both must pass, and the newest-entry guard of Decision 1 still applies at both points.

### 2. Which route drafts

- **Drafter:** one route from the frontier planner band (ADR-051): the same selection call `orchestrate` uses for a planner (`arena_role="planner"`, `role_ordering="strongest_first"`, band-narrowed, no metered route, no route name in code or config). If the band is empty, `route_unavailable`; Verdict does not fall back to a weaker model.
- **Builder check:** a worker-class route (`implement` role, cheapest sufficient first). It is given only the drafted change and the same issue data block, and returns `{"blocking": [str, ...]}`: questions it could not answer and would need answered to build.
- **Reviewer:** a route whose `route_family` differs from the drafter's (reuse of `ready_gate`'s family exclusion). If no other family is admitted, `no_independent_reviewer`: nothing is published. (Decision 7 of ADR-052 keeps a PR draft when no reviewer exists; here there is not yet a PR to keep, and publishing an unreviewed design would put it in front of the operator looking finished.) It returns `{"verdict": "pass"|"fail", "findings": [{"blocking": bool, "text": str}]}` and checks fidelity: every line of the acceptance check is quoted in the change and mapped to a task or a requirement, nothing is added that the issue does not ask for, and no requirement is left without a scenario.
- Each call is recorded in `spec-draft.json` as `{kind: spec_drafting | spec_builder_check | spec_review, route, family, status, seconds}`. These are call kinds in Verdict's own record, not new ledger schemas. Model calls use the existing selection and admission, so a route that fails admission is not used.

### 3. Gates, in order, and revision rounds

Each gate failing sends the draft back to the drafter with the failure text (validator output, blocking questions, findings; all treated as data in the same fence). The total is at most **2 revision rounds** per attempt, counted across gates: a draft that passes gate 2 and fails gate 4 twice has used both. After that the attempt ends with the last gate's status.

1. **Size and shape** (`oversize`, `shape_invalid`). Ceilings, chosen from the sizes of the 126 existing changes (p90 proposal 5.5 KB, design 14.7 KB, spec 10.8 KB, 24 tasks) with headroom:

   | Item | Ceiling |
   |---|---|
   | `proposal.md` | 12 KB |
   | `design.md` | 30 KB |
   | `tasks.md` | 16 KB, at most 30 task lines |
   | one `spec.md` | 20 KB; at most 3 capabilities |
   | whole change | 80 KB |
   | `design.md` outside the issue's Goal | no more than 12 decisions |

   Shape also requires the headings both validators need, the intake's `acceptance_check` quoted verbatim in `proposal.md`, a `Risk tier: low|medium|high` line in `proposal.md`, and at least one task marked `(post-merge)` that runs that check. A story with no live check can say so under `NOT AVAILABLE`, but not omit it.
2. **Validators** (`validate_failed`), run on the change written into the scratch checkout (Decision 6): `npx --yes @fission-ai/openspec@<pin> validate --all --strict --no-interactive` (the pin is read from `scripts/check_lint_gates.py`; a test asserts the two stay equal), `verdict/openspec_vendor/validate_openspec_change.py <dir>`, and `scripts/check_openspec_tasks.py --base origin/main --wip`. These are the checks CI's `lint` runs on this change.
3. **Builder check** (`builder_blocked`). Any blocking question, other than ones the drafter answers in the next revision, ends the attempt.
4. **Independent review** (`review_failed`). Any blocking finding.

**Model-call ceiling:** 8 per attempt (drafter at most 3, builder check at most 3, reviewer at most 3, total capped at 8), each with a 600-second timeout, and a 40-minute wall clock for the attempt (`budget_exhausted`). Paid routes follow the existing cost policy; none is requested.

### 4. Attempts and state

- State is `spec-draft.json`, a file of this stage's own in the per-repository Verdict home (resolved from the repository, never from the current directory), outside the append-only intake log and never inside it. It is written atomically with a sha256 file, schema `verdict.spec_draft/1`, and holds attempts, calls, intents, published drafts, outcome and (once found) the `DesignApproval`. It is keyed by `(repository, issue, content_digest)`, the same key #1434 binds a run to. Stage changes go here and never into the intake log; #1434 reads this file and owns the durable binding.
- An attempt is recorded `started`, with the content digest, **before** the first model call. A crash, kill or re-run finds it spent. Nothing resets the count except a changed `content_digest`.
- **At most 3 attempts per `content_digest`.** The fourth call returns `attempts_exhausted` without a model call, until the issue's parsed sections change. (A sequence of three failures tells the operator more than a fourth identical one.)
- One drafter at a time per issue: an advisory `flock` on `spec-draft.lock`; a second caller returns `already_running`. The kernel releases the lock if the holder dies.
- `draft_spec` is idempotent: if a published draft exists for this `content_digest` whose PR is open, it returns that PR (`awaiting_approval`) with no model call; if it was merged and valid, `approved`.

### 5. Publish: the design PR

- **Branch.** `verdict/spec-issue-<N>-<slug>` for the first published draft, `...-r<k>` for the k-th. The slug is `deliver.slugify_title` (at most 40 characters). Only published drafts consume a revision number, so pre-push failures never burn a name.
- **Change id.** `issue-<N>-<slug>`, computed by Verdict. Refuses `change_exists` if `openspec/changes/<id>` (or an archive entry for it) is already on `origin/main`.
- **Scratch checkout.** Verdict fetches `origin/main`, creates a detached `git worktree` of it under a scratch directory in the per-repository Verdict home, writes the files there, runs the gates there, and commits with a fixed message (`spec: draft OpenSpec change for #N`) and a `git add` of that one directory. The working tree the operator works in is never used and never changed. The worktree is removed on every exit path.
- **Scope check.** Before the push, `git diff --name-only origin/main..HEAD` must be a non-empty subset of `openspec/changes/<id>/**`, else `scope_violation`. After the PR exists, `gh pr view --json files,isDraft,baseRefName,headRefOid` must show the same files, draft true, base `main` and the head Verdict pushed (else `pr_unexpected`; Verdict reports it and changes nothing). Labels are never checked by runtime because Verdict applies none.
- **Intent before push.** Immediately before the push, `spec-draft.json` gets a `push_intent` entry: branch, commit SHA, content digest and a create token. After a crash, a later call that finds an intent with no recorded outcome looks the remote branch and PR up read-only: a branch at the intended SHA and a PR carrying the token are adopted; anything else is reported (`creation_unconfirmed`) and nothing is pushed again. A stored draft is reused only when the record verifies (checksum) and the PR's head SHA equals the recorded one; a recorded chain that does not verify is never trusted.
- **Repository.** Every `git` and `gh` call names the repository and remote the shared origin resolver returned (`gh -R <owner/repo>`), never the working directory's guess.
- **Label boundary.** Verdict performs no label check and no label write: `gh label list` gating and `--label` flags are omitted because repository merge-guard tests forbid label operations in runtime code. The operator applies `wip` by hand when readying the draft PR.
- **Push.** `deliver_publish.push_branch` (create-only through `--force-with-lease=refs/heads/B:`, pre-push hook never skipped, so vgate runs). Its reasons (`branch_exists`, `vgate_rejected`, `push_failed`) pass through. The adapter builds the `DeliverPlan` that function needs; `validate_request` reads only the branch names and the commit SHA, so the receipt fields are fixed empty values. If that proves brittle in the build, the push helper is extracted, not copied.
- **PR.** Publication delegates `gh` argv to allowlisted `deliver_publish` (never spawning `gh` from `spec_publish.py`, which passes the gh-spawn allowlist guard): `deliver_publish.push_branch` (create-only `--force-with-lease`, pre-push vgate hook intact, expected origin verified) and `deliver_publish.create_draft_pr` (`gh pr create --draft` with **no `--label` flag**, `--title "spec: <title>" --body-file <tmp>`). No code creates, edits or removes a label, and `merge:auto` is never applied. The Verdict-written body carries a visible `Create token: <content_digest[:24]>` line (body tests forbid HTML comments) and the change id, with read-only lookup so a crash between create and record cannot make a second PR; an unconfirmed creation is `creation_unconfirmed`, reported, never retried blind.
- **Body (Verdict-written).** Title; `Refs #N` (never a closing keyword); the change id; the content digest; the gates passed and their counts; the drafter and reviewer route families; the builder-check questions and how they were resolved; the approval instruction in one line. No model-written text and nothing from the issue beyond the sanitised title.
- **Not done.** No ready mark, no label application of any kind (operator applies `wip` manually if desired), no comment, no assignee, no issue edit, no merge.

### 6. What is reused

delivery's shared origin resolver (repository and remote); the shared intake policy and its read-only staged GitHub reads (Decision 1a); `deliver_publish.push_branch` and `find_open_pr` (push, lookup); `deliver.slugify_title`; `planner`'s answer-only executor and repo map (so the drafter sees the real layout, as AGENTS.md "Where things live" gives it); `contracts.route_family` and the ready gate's family-exclusion rule; `openspec_lifecycle.spec_revision_digest`; `verdict.security.redact_text`. No change to `deliver`, `orchestrate`, vgate, CI or the vendored validator.

### 7. Approval: detection, record, and what counts

**What counts.** All of these hold on one read of GitHub and git (`design_status`):

1. a pull request with head `verdict/spec-issue-<N>-<slug>[-r<k>]` is `MERGED` into `main`;
2. `mergedBy.login` equals `operator.login` from the verified intake (the login that opened the issue; the same `gh` login that opened the PR);
3. `mergeCommit.oid` exists locally after `git fetch origin main` and is an ancestor of `origin/main`;
4. at that commit, `openspec/changes/<id>/` exists and passes both validators, run in a detached worktree at that commit;
5. the PR was opened by Verdict for this issue (the create token and change id are in its body).

Anything unreadable (a failed `gh` call, a timeout, a missing field, a shallow clone) is `unknown`, which is not approval. **Not approval:** a comment ("approved", "lgtm"), a review of any state, a reaction, a label (including `merge:auto`), marking the PR ready, a merge by another login (including a bot or Verdict's own identity if it ever differs), a push to the branch, a closed unmerged PR. GitHub does not allow a PR's author to approve it, and Verdict's PR is authored under the operator's login (ADR-052 decision 6), so a review approval cannot exist; merging is the one act that does.

**The record.** On first sight of a valid merge, Verdict writes the `DesignApproval` to `spec-draft.json` (not to the immutable intake log) and returns it. #1434 stores the `(repository, issue, content_digest)` binding and the stage change from it:

| Field | Meaning |
|---|---|
| `change_id`, `issue`, `pr_number`, `pr_url` | Which change, issue and PR |
| `merge_sha` | `mergeCommit.oid`; the build runs from a checkout at this SHA |
| `merged_by`, `merged_at` | From GitHub |
| `spec_revision_digest` | `openspec_lifecycle.spec_revision_digest` of the change at `merge_sha` (what `orchestrate --openspec-change` will compute from that checkout) |
| `design_digest` | sha256 over `proposal.md`, `design.md` and `specs/**` (sorted POSIX paths and bytes) |
| `tasks_fingerprint` | the ordered list of `(task number, (post-merge) flag, sha256 of the task's substantive text)`. Substantive text is the task line after the number with the checkbox state, a trailing `Evidence:` clause and surrounding whitespace removed, and any continuation lines of that task included. A checkbox tick or an added evidence line leaves it unchanged; any change to what the task says changes it, even under the same number |
| `risk_tier` | the `Risk tier:` line of the merged `proposal.md`, or `high` if missing or unparseable |
| `content_digest` | the digest the draft was made from |
| `extra_files` | Any file in the PR outside the change directory (normally empty; shown to the operator, not a failure, because the operator merged it) |

The record is written once per `merge_sha`; a second call with the same inputs returns it unchanged.

**Why three digests.** The build PR legitimately ticks `tasks.md` and adds `Evidence:` lines; it must leave proposal, design and spec files as approved (ADR-052 merge condition 3). `design_digest` and `tasks_fingerprint` therefore ignore only what a build is allowed to change (checkbox state and evidence text), and hash everything else, including task wording; the full `spec_revision_digest` is recorded because that is the value the run itself will compute.

### 8. Edits and changes after approval

The principle: only an operator-merged change counts, and the last operator-merged state is what is approved.

| What happened | `design_status` | Why |
|---|---|---|
| Commits pushed to the open design PR before merge | n/a until merged | They are part of what the operator merged; Decision 7 step 4 re-validates the merged result. If it no longer validates, `approval_invalid`: not approved, the build refuses, the operator fixes it with a new PR. |
| Closed unmerged | `rejected` | No approval. Nothing is redrafted on its own. |
| Operator merges another PR that changes `proposal.md`, `design.md` or `specs/**` of the change, before the build starts | `approved` with a new record that supersedes the old one (the old stays in the history list) | The operator merged a change to the design, which is the same act as approving it. The new `merge_sha` and digests are recorded. It must still validate, else `approval_invalid`. |
| Any other change to those files on `main` (a push that was not through a merged PR by the operator) | `design_changed`: not approved | Main is protected in normal operation, so this means something bypassed the PR path; the build refuses and names the commit. |
| Changes to `tasks.md` that keep `tasks_fingerprint` (checkbox state, evidence lines only) | `approved` unchanged | That is what a build does. |
| Tasks added, removed, renumbered or reworded (including a same-number rewrite) | handled as the design-file row above | The fingerprint hashes task text, so these change it. |
| The issue's parsed sections change after the draft was published (`verify_intake` returns a different `content_digest` or a newer claim that is not accepted, or the fresh live read of Decision 1a finds a different `issue_updated_at` or `content_digest`) | `issue_changed` | The approval, or the open draft, was for other text. Verdict refuses to build from it. The operator closes or merges the old PR and obtains acceptance for the new digest and runs `story run N`, which uses a new attempt budget and the next `-r<k>` branch. If the old design was already merged, redraft is refused with `change_exists`: the operator edits the change by hand in a new PR, which is the row above. |
| The merged design is later archived or deleted | `design_missing` | The build has nothing to read. |

`require_approved_design(intake)` is the one function the code that starts a build calls. It returns the current `DesignApproval` only if `design_status` is `approved`, `verify_intake` still returns an accepted newest entry whose `content_digest` equals the approved one, **and** a fresh live read under Decision 1a passes (open issue, provenance, `issue_updated_at` and `content_digest` unchanged). A failed read is `live_check_failed` and refuses. Otherwise it returns a refusal naming the status. The build entry has no other way to a design, and a test fails if `orchestrate` can be reached from `story run` without passing through it. Re-running `design_status` is cheap (a handful of read-only `gh`/`git` calls, plus the live read of Decision 1a, which `require_approved_design` adds); the caller runs it right before the build starts and the build runs from a checkout at `merge_sha`, so a later edit cannot slip in mid-run.

### 9. Statuses (all fail closed)

`DraftOutcome.status` is one of:

| Status | Meaning | Pushed? |
|---|---|---|
| `awaiting_approval` | Draft PR open (new or reused) | yes |
| `approved` | Design merged and valid; `DesignApproval` returned | yes |
| `intake_unverified` | `verify_intake` returned a non-acceptance (`no_intake`, `intake_in_progress`, `intake_not_accepted`, `intake_digest_mismatch`, `intake_malformed`); the name is the detail. A newer incomplete or refused claim is included | no |
| `intake_superseded` | Expected sequence or decision digest no longer current; preserve intake detail | no |
| `live_check_failed` | D12 failed or eligibility was lost without a more specific outcome; retain the reason including `lock_unavailable` | no |
| `issue_not_open` | The live issue is closed or is not an issue | no |
| `issue_provenance_changed` | The live issue no longer passes the policy's authorization or history tiers | no |
| `repository_mismatch` | The record `verify_intake` returned names another repository than the shared resolver | no |
| `label_missing` | Reserved compatibility status only; runtime performs no label existence checks because labels are operator-applied | no |
| `size_not_drafted` | `size:L` or no size label | no |
| `already_running` | Another drafter holds the lock | no |
| `attempts_exhausted` | 3 attempts used for this content digest | no |
| `route_unavailable` | No frontier-band drafter, no builder-class route, or a failed drafter call whose detail names a bounded failure class and optional HTTP status, with no prompt, response body or credential | no |
| `no_independent_reviewer` | No admitted route of another family | no |
| `draft_unparseable`, `shape_invalid`, `oversize`, `secret_in_draft` | Output rejected (Decision 1, 3) | no |
| `validate_failed`, `builder_blocked`, `review_failed` | A gate failed after the 2 revision rounds | no |
| `budget_exhausted` | Call or time ceiling | no |
| `change_exists` | The change id is already on `main` | no |
| `scope_violation` | Diff outside the change directory | no |
| `branch_exists`, `vgate_rejected`, `push_failed` | From `push_branch` | no |
| `pr_create_failed`, `creation_unconfirmed`, `pr_unexpected` | After the push | yes (branch) |
| `rejected`, `issue_changed`, `design_changed`, `approval_invalid`, `design_missing`, `unknown` | From `design_status` | n/a |

Every failure is written to `spec-draft.json` with its reason and a one-line detail (redacted, at most 500 characters). Nothing is pushed unless the status table says so. The command never prints a token. An outcome after the push names the branch and PR (if any) so the operator can find it.

## Risks / Trade-offs

- **A model drafts a plausible but wrong design.** The gates cut some failures; they do not prove quality. The operator's reading is the control. The independent review is advice and it is recorded in the PR body, not hidden.
- **A hostile issue.** Contained by Decision 1: no tools, fixed paths, shaped output, scope check, and the operator reading a PR that only touches the change directory. A convincing but harmful design the operator merges is the residual risk; it is the same one as a human-written design from a hostile source.
- **Operator login is also the PR author.** A review approval cannot exist, so merge is the only signal. The cost: marking ready and merging are two clicks. Decision 2 in the summary offers the alternative.
- **"Merged by operator" is a login match.** The `gh` login is the operator's own (ADR-052 decision 6), so another process on this host using the same login would pass. That risk is the same one decision 6 accepted; vgate on every push and the draft state remain.
- **Attempt cost.** Up to 24 model calls over 3 attempts on a frontier route. The call ceilings, the issue-digest reset and the `size_not_drafted` refusal bound it; real cost per story is measured in the post-merge task, not guessed.
- **Ceilings are guesses from existing changes.** They are constants with tests, and are tuned from real drafts, not assumed right.
- **State drifts from GitHub.** `design_status` re-reads GitHub every call and treats the stored record as a cache of an earlier read, never as authority.

## Security / trust implications

- The issue is untrusted: Decision 1. The operator opened it (intake checks this), so the realistic threat is text pasted from elsewhere into a story, or a later edit by a collaborator, not a stranger. The edit case is covered by `content_digest`.
- The model has no tool, shell, git or disk access. Verdict computes every path, writes every file, and runs every command from a fixed table.
- Writes are limited to a scratch worktree, `spec-draft.json` and one remote branch (`verdict/spec-issue-*`), pushed create-only through vgate. No force-push, no push to `main`.
- GitHub verbs used: `pr create` (draft, **no label flag**), `pr list`, `pr view`, `issue view`. No `pr merge`, `pr review`, `pr ready`, `pr edit`, `issue edit`, or any label verb or label flag. A test asserts the module has no forbidden verbs and no `--label` literal, like `tests/test_deliver_github_surface.py`.
- Secrets: `redact_text` on everything stored or printed; a draft that it would alter is rejected (`secret_in_draft`) rather than redacted and published.
- The credential is the existing `gh` login. No token is read, stored or printed.

## Routing / context / memory implications

- Routing: three selections per attempt through the existing selector (planner band, `implement`, reviewer family exclusion). No new route class, no hardcoded model, no metered route unless the cost policy already allows it. Selection evidence is stored in `spec-draft.json`.
- Context: the drafter sees the sanitised issue sections and a repo map (AGENTS.md "Where things live" and the list of existing capabilities), bounded to 60 KB, as `planner.repo_map` already bounds it. It does not see other issues, prior drafts of other stories, or Hindsight.
- Memory: nothing is written to Hindsight or any advisory store. `spec-draft.json` is workflow state in the per-repository Verdict home, outside the intake log; GitHub and the repo stay authoritative (epic #1432).

## Migration / rollback

- Additive: new modules, new state file, one new branch prefix. No schema or contract change, no config key.
- `build-issue` remains intake-only. Wire drafting through the #1434 design stage after #1270 and the lifecycle port are available.
- Rollback: remove the call from the #1434 design stage; the state files and open design PRs are inert. A design PR already merged stays valid; it is an ordinary OpenSpec change and the operator can build it with `orchestrate --openspec-change` by hand, as today.

## ADR impact

No ADR is changed. This change implements ADR-052 decision 2 and uses decisions 5, 6 and 7 as written. ADR-051 supplies the planner band. Amendment 1 (#1501) grants no label writes; runtime applies none and the operator applies `wip` manually when readying. Neither is permission to apply `merge:auto`.
