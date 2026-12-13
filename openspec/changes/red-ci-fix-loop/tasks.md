# Tasks — bounded red-CI fix loop and pr-watch on GitHub

Spec PR only: nothing below is started. Implementation begins after the operator approves the design (ADR-052 decision 12 builds it with `verdict orchestrate --openspec-change`). Every build task names the requirement it satisfies and how it is verified. Build tasks use the trailer `Verify:`; checks that need merged main use `(post-merge)`.

## 1. Operator approval

- [ ] 1.1 The operator answers the open questions (exit code 5, the two-attempt bound and the exclusion of every fixer family are already decided) in `design.md` ("Decisions needing the operator"), or accepts the recommended defaults. Verify: operator comment on the spec PR; this change is updated to match.
- [ ] 1.2 If question 3 is approved, the operator adds the `ci.repair` rule to `verdict/operator_policy/v1/rules.json` and the manifest digest in its own PR. Verify: `evaluate_action` allows `ci.repair` with that rule and denies it without (`no_rule_authorizes_action`).

## 1b. Dependencies

- [ ] 1.3 #1434 provides the durable `(repository, issue, content_digest)` run binding and the delivery module exposes the shared origin resolver. This change consumes both and adds neither. Verify: the loop and the watcher call them; with no binding the loop does not start (tests in 3.1 and 7.2).

## 2. Evidence and classification (spec: ci-repair-loop, "A red required check is read…", "Only test, lint and type failures…")

- [ ] 2.1 Read failing check runs of the exact head and fetch, redact, sanitise and cap each failing job log (`ci_repair_evidence.py`). Verify: unit tests with a stub runner for aggregate red, expired logs, injected instruction, token-shaped string.
- [ ] 2.2 Ruff, mypy and pytest location parsers that fail closed (`ci_repair_classify.py`). Verify: unit tests on captured real log excerpts, plus an unparseable log.
- [ ] 2.3 Deterministic classification table with protected paths, touched set, base-red check and `config/known_flaky_checks.json` seeded with #1475. Verify: one test per row and the mixed-failure test.

## 3. Bounded loop (spec: "Attempts are bounded…", "A failure is reproduced locally…", "Only one loop runs per delivery", "admitted through operator policy")

- [ ] 3.1 `ci_repair.json` in the bound repository's Verdict home (never the cwd) with digest, attempt counted before launch, durable across a crash, rerun and fix budgets, deadline, `--ci-repair-attempts` capped at 2. Verify: crash-resume test, tamper test, bound-raise refusal, property test that no input yields more than 2 pushes and 2 reruns.
- [ ] 3.2 Rerun of failed infra and flake jobs on the same head. Verify: unit tests for green-after-rerun, `rerun_exhausted`, and that no review repeats on an unchanged head.
- [ ] 3.3 Local reproduction on the unmodified head before an attempt is recorded. Verify: a flake that passes locally causes one rerun, no model call and attempt count 0; `not_reproducible` for a red rerun and for an unrunnable id.
- [ ] 3.4 Exclusive non-blocking lock on `ci_repair.lock`. Verify: a second loop exits `loop_locked` and changes no file; a killed holder releases the lock and the spent attempts still count.
- [ ] 3.5 Separate repair worktree at the recorded head, removed at the end and swept after a crash. Repair run with with fenced prompt template, constraints and routed selection; `ci.repair` policy admission. Verify: tests for `policy_denied` (no rule and explicit deny), `budget_exhausted`, and that no model id is hardcoded.

## 4. Fence (spec: "A fix is verified locally and fenced before it is pushed")

- [ ] 4.1 `ci_repair_fence.py`: `check_fence(base_tree, fix_tree)`, a pure function; protected paths with symlink, rename and mode handling; AST-based assertion and test-deletion detection; collected-test-count comparison. Verify: the mutation corpus in `design.md` Test strategy, one fixture per forbidden form, each expecting `fence_violation` with the rule named.
- [ ] 4.2 Fail-closed behaviour. Verify: unparseable file and checker exception are `fence_violation`; an honest production fix and an assertion-preserving test edit pass.
- [ ] 4.3 Local verification of the fix and `check_lint_gates.py`. Verify: tests for `local_repro_failed` and `empty_fix`.

## 5. Push and review (spec: "Fixes are pushed…", "Every fix head is reviewed again…", "Pipeline autofix commits are re-entered…")

- [ ] 5.1 `push_fix` (never `push_branch`, which stays create-only) and the head lineage (`ci_repair_lineage.py`): record `intended` before the push; push a direct child with `--force-with-lease=refs/heads/<branch>:<C>` only (explicit expected old SHA, checked at receive), never on an absent branch, require the real hook to verify the advertised remote OID equals `C` alongside unchanged vgate; test rewind, deletion, malformed input and absent guard, refuse on `VERDICT_PREPUSH_SKIP`; fail closed with `push_cas_unavailable` if the lease is prohibited or the race test fails; classify the remote head with the single Decision 7 table (`classify_remote_head`). Verify: argv test (exactly the lease, no other force-like option); race test on a bare repository (branch advanced between read and push is refused, nothing overwritten, `branch_moved`); kill before the push (abandoned, attempt spent) and after it (recovered, not repeated); rollback to a superseded head and a late abandoned head are `head_not_current`; an unrecorded non-descendant of `C` with the loop's author, subject and trailer is `head_unrecorded`; `branch_missing` for a deletion before the push and after a refused lease, `branch_moved` for a changed extant tip; a copied loop trailer on a descendant is `head_moved` (adoption off, and on with a failed proof) and on a non-descendant is `head_unrecorded`; `vgate_rejected` leaves the remote unchanged; `push_branch` tests unchanged.
- [ ] 5.2 `review_required` keyword on `run_pr_ready_gate`; each repair route and fallback, with its family, is saved to `ci_repair.json` before it is dispatched, and the excluded families are the implementers plus every dispatched route (fallback, failed, rejected and abandoned too); READY needs green checks and an approval of the same exact head. Verify: a family-level in-run review still reviews a fix head; both fixer families excluded; `no_cross_family_reviewer`; a stale approval or stale green never readies a later head; no review repeated on an unchanged head.
- [ ] 5.2b Ready sequence: precheck the PR head and draft state against the evidence, save the exact-head evidence, call `gh pr ready` (not a compare-and-set), re-read immediately and project READY only if the PR is ready on the evidenced head; a changed, unreadable or unknown head is `ready_unproven` with no un-ready and no merge authority; the evidence is reconciled after an interruption, sharing one reconcile function with #1503 (`delivery-pending.json`, `adopted_ready`); until #1503 lands the loop carries the same check. Verify: a concurrent push between the precheck and the call, and one between the call and the read-back, each give `ready_unproven` with no READY, no set-back-to-draft and no repair of the newer head; a failed read-back is `ready_unproven`; kill after the evidence and before ready; kill after ready and before the projection (adopted, no second repair, no attempt, no review); ready on another head or without evidence is `ready_unproven`; an already-ready PR is never repaired; a contract test that a merge check refuses `ready_unproven` or a head differing from the confirmed evidence and pins the SHA (the guard itself is #1436).
- [ ] 5.3 Adoption of a pipeline autofix ships **disabled**. Task: find or specify a trusted source that names the SHA the pipeline pushed (a `github-actions` app check run from the `lint` job, an operator-owned workflow change in its own story) and verify its API fields on a real run; enabling adoption is a separate follow-up. Build `classify_remote_head` with the precedence of Decision 7. Verify: a test asserts adoption is off and every moved head is `head_moved`; with adoption forced on in the test, same tree with a different authority, wrong app, wrong kind of record, wrong SHA, two commits and a human commit each stop; the precedence table has one row per (R, chain, adoption) case.

## 6. Ending and GitHub writes from the loop (spec: "The loop ends in READY…", "The loop writes to GitHub only a bounded set of things")

- [ ] 6.1 One evidence comment per delivery, marker `<!-- verdict-ci-repair:<run_id> -->`, created once and edited in place at the terminal state; `delivery.json` mirror; stderr and `--json` stop line; `EXIT_CI_STOPPED` = 5. Verify: 2 attempts and 2 reruns leave one comment; a re-run edits it; none on the issue; hostile log text is absent; a failed comment write keeps the stop and the exit code.
- [ ] 6.2a `delivery.json` projection by compare-and-set on `ready` and `ready_reason` only. Verify: all other fields byte-identical and the digest matches; `ready` already true, a different reason and a record of another run each yield `delivery_record_conflict` with no write; a stale stop never overwrites a later READY.
- [ ] 6.2 Wire the loop into `deliver_run` and `verdict deliver`. Verify: `tests/test_deliver_ready_wiring.py` extended; `--ci-repair-attempts 0` reproduces today's `ci_red` stop byte for byte.
- [ ] 6.3 Static test that the loop and the watcher contain no merge, approve, close, label, label-create, `merge:auto`, request-review or `--admin` call. Verify: the test.

## 7. pr-watch on GitHub (spec: pr-watch-github, all requirements)

- [ ] 7.1 `upsert_comment` on the watcher client, bound to the watcher marker; repository and `Refs #N` from the delivery resolver and checked against the #1434 binding; state in the repository's Verdict home. Verify also: no second parser (grep test), mismatched `Refs` goes to the PR only, same state from another cwd. Verify: tests for create, edit in place, refusal to edit a foreign comment, no other write method (enumeration test), hostile check name.
- [ ] 7.2 Comment events from the existing transitions, one write per PR per run, handover on the issue once per blocked head with the marker `<!-- verdict-pr-watch:<repo>#<pr>:<head>:handover -->` (full head SHA), looked up among the issue's comments (watcher's own identity only) before every create, nothing on an idle run. Verify: tests for first, later, repeated and double transitions; blocked once per head; the marker names the head; a kill after GitHub accepts the comment and before the queue acknowledgement creates no second comment; a marker from another author does not count; RETRY and REPAIR never reach the issue; no `Refs #N`.
- [ ] 7.3 Durable queue with retry count and cap, kept after the cap. Verify: fail-once, cap-reached, killed-before-send and GitHub-unreachable tests; the digest file has each event once.
- [ ] 7.4 Remove Linear from the watcher modules, keep `--linear-team` as a deprecated no-op, discard stored Linear events on load. Verify: warning test, old-state-file test, a grep test that no Linear client, import or environment variable remains; update `tests/test_pr_watch_cli.py` and the watcher tests that set `linear_team_keys`.
- [ ] 7.5 pr-watch yields while `ci_repair.json` is active, and a `REPAIR` never pushes. Verify: the two scenarios in the spec.
- [ ] 7.6 The installed `verdict-pr-watch.service` command line never passes `--linear-team` (today it is `pr-watch --json` plus `--repo`), and a test keeps it so. Verify: a test on the rendered unit in `tests/test_setup_host.py`; `verdict doctor` still checks the timer.

## 8. Definition of done (AGENTS.md)

- [ ] 8.0 The merged design declares its risk (design.md Decision 16) and the PR says so. Verify: the section exists and matches the diff.
- [ ] 8.1 Wired: every new symbol has a production caller. Verify: `python scripts/check_reachability.py --ratchet-base origin/main` shows nothing new.
- [ ] 8.2 Docs match: `docs/CONFIGURATION.md` pr-watch section (around `pr-watch.env`) gains what the watcher writes to GitHub and how often, `CHANGELOG.md` records the Linear removal and the deprecation, `docs/` describes only what runs. Verify: `python scripts/check_doc_links.py`.
- [ ] 8.3 Gates and suite. Verify: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy verdict --strict`, `python scripts/check_lint_gates.py`, `python scripts/verify_proof_matrix.py`, full suite green on CI.
- [ ] 8.4 `docs/proof/dod/<story>.json` written from the post-merge runs below and passing `python scripts/check_dod.py --all`.
- [ ] 8.5 Archive the change (carrying `pr-watch-github` with the bod358 requirement it narrows) once the post-merge checks are ticked. Verify: `openspec validate --strict` passes and `scripts/check_openspec_tasks.py` shows no open task.

## 9. Acceptance on installed main

- [ ] (post-merge) 9.1 Seeded lint failure in a delivered PR is repaired and READY is confirmed by the read-back on the evidenced head (#1272 acceptance check). Verify: proof bundle with both heads, reviewer route, CI result and the one PR comment.
- [ ] (post-merge) 9.2 Seeded unfixable test failure stops after 2 attempts, the loop does not mark the PR ready, the command exits `EXIT_CI_STOPPED`, and one evidence comment is on the PR. Verify: proof bundle with the comment link and `ci_repair.json`.
- [ ] (post-merge) 9.3 Seeded flaky failure that passes locally gets one rerun and no model spend. Verify: `ci_repair.json` with attempts 0 and one rerun.
- [ ] (post-merge) 9.4 Seeded weakening repair (delete or skip the failing test) is stopped by the fence and nothing is pushed. Verify: the stop code and the unchanged remote head in the proof bundle.
- [ ] (post-merge) 9.4b With adoption off, a lookalike head (autofix author and subject) and a human push of the identical autofix tree on a seeded PR each stop the loop with `head_moved`, and a real pipeline autofix also stops it. Verify: `ci_repair.json` lineage and the workflow run link in the proof bundle.
- [ ] (post-merge) 9.5 `verdict pr-watch` on the real repo against a red delivered PR writes one comment on the PR, a second run on the same head writes nothing, and a blocked PR gets one handover comment on its issue. Verify: comment links and two raw run outputs.
- [ ] (post-merge) 9.6 The installed `verdict-pr-watch.timer` fires and `verdict doctor` is green. Verify: `systemctl --user cat verdict-pr-watch.service` and the doctor output.
- [ ] (post-merge) 9.7 Stays true: the next scheduled pr-watch run after the freshness window is idle and writes no comment, with no manual action. Verify: digest file and run log.
- [ ] (post-merge) 9.8 Cross-reference the merge amendment (#1436) and the first end-to-end trial #1214. Verify: links in both issues.
