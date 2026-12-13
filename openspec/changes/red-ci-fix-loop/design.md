# Design — bounded red-CI fix loop

## Context

ADR-052 decision 4: "Red CI gets a bounded fix loop, 2 tries. Verdict reruns known-flaky jobs. For a real failure, it feeds the failing log to a repair run and pushes the fix. It stops after 2 fix attempts and hands over with the evidence." Decisions 3, 6 and 7 still apply to every push and every ready mark: push through vgate, existing `gh` login, cross-family review before ready. Verdict never merges.

What exists today, and what this change adds:

| Piece | Today | This change |
|---|---|---|
| `run_pr_ready_gate` (`ready_gate.py`) | Optional extra cross-family review, poll check runs on the exact head, `gh pr ready`. A red check stops with `ci_red`. | Unchanged on red. One new keyword, `review_required`, so a fix head is always reviewed. |
| `deliver_run` (`deliver_service.py`) | Publishes the draft, runs the gate once, records the outcome in `delivery.json`. | Calls the loop when the gate stopped with `ci_red`. |
| `push_branch` (`deliver_publish.py`) | Create-only push (`--force-with-lease=refs/heads/B:`), so an existing remote branch is never moved. `vgate_rejected` is classified. | Reused for classification. A fix is a new fast-forward push, so it gets its own `push_fix` beside it. |
| `ci_policy.py` | `classify_ci` and `ci_recovery_action` (infra retry, corrective work, `BLOCKED` when exhausted). Used by `prime_state` and `pr_watcher`. | Reused for the infra/code split. The loop owns its own, stricter counters. |
| `pr_watcher*.py` | Reruns infra failures, reports `REPAIR`, never pushes. | Linear removed, comments to GitHub (Decision 14). |
| `ci.yml` | Single required check `ci-ok` aggregating the jobs. The `lint` job auto-commits `ruff` fixes to same-repo PR branches as `verdict-autofix`. | Read-only. No workflow changes. |

## Goals / Non-Goals

Goals:
- A red PR reaches READY within 2 fix attempts, or the loop stops without marking it ready and attaches the evidence.
- Every attempt, push and review is bounded, durable and attributable to an exact SHA.
- The loop can only make CI pass by making the code pass, never by weakening the check.

Non-goals: see `proposal.md` (no merge, approve, close or label; no repair of review findings; no repair of a PR Verdict did not open; no change to vgate, workflows or branch protection).

## Decisions

### 1. Where it runs and what it may touch

The loop is a function in installed Verdict (`run_ci_repair_loop`), called by `deliver_run` after the gate returns `ci_red`, or by `verdict deliver` re-entry on a run whose `delivery.json` records `ready_reason == "ci_red"`. It takes a `DeliveryRecord` and a `DeliverPlan`, so it can only act on a PR Verdict opened (`verdict/issue-N-<slug>`, create-intent marker in the body). It never runs against an arbitrary PR number.

It executes from the installed Verdict checkout, not from the candidate branch. A story that edits the loop, the gate or the policy cannot change how its own CI is judged (S04: "trusted runtime outside candidate checkout").

### 2. Detecting a red required check and fetching logs

Trigger. `run_pr_ready_gate` returns `PrReadyOutcome(ready=False, reason=CI_RED)` for head `H` (the delivery head `H0`, which becomes the current head `C`). The gate already reads every check run on `H` (`_read_check_runs`, paged) plus legacy statuses. The loop does not re-implement detection. It re-reads the same endpoint once and keeps the runs whose conclusion is not in `_CHECK_GREEN`.

Branch protection on `main` requires two checks: `ci-ok` and `osv-security / osv-scan`. `ci-ok` only aggregates, so its failure carries no log worth reading. The loop therefore takes the failing underlying job runs (`test`, `test-shard`, `shard-union`, `coverage`, `lint`, `security`, `type-check`, ...) from the same list. A red `ci-ok` with no failing underlying run is `gh_failed` ("red aggregate without evidence"), a stop.

Logs. For each failing job run, by check-run id (equal to the Actions job id):

```
gh api repos/{owner}/{repo}/actions/jobs/{id}/logs      # argv list, no shell
```

- Capped at the last 256 KiB per job, then reduced to the failing steps using the job's step list (`gh api .../actions/jobs/{id}` gives each step's conclusion).
- Passed through `redact_text`, then stripped of control and zero-width/format (`Cf`) characters. Same rule ADR-052 decision 5 sets for issue text.
- Log text is untrusted data. It reaches the repair run only inside a fenced data block of a fixed prompt template, and is never interpolated into a shell command, argv, branch name or commit subject. Any text derived from a log (paths, test ids) is validated against a strict allowlist regex before it is used as an argument.
- Unavailable or expired logs (404/410) stop the loop with `log_unavailable`, not a guess.

### 3. Classification: what is in scope

Deterministic code, no model. For each failing job, the first matching rule wins. The loop then combines the per-job verdicts: **any stop-class job stops the whole loop** (no half-repairs); otherwise any repair-class job means repair; otherwise rerun.

| Order | Class | Rule | Action |
|---|---|---|---|
| 1 | Secret or permission | Job is `security`, the required `osv-security / osv-scan` check (dependency advisories are not fixable by editing touched code; fixing them means `uv.lock`, a protected path), or the log matches secret-scan, credential, token or `Resource not accessible by integration`/403/401 patterns, or a required secret is empty. | STOP `secret_class`. The log is not fetched into the evidence, not shown to a model, and not quoted in the PR comment; only the job name and conclusion are. |
| 2 | Protected path | The failure locations or the needed edit fall in a protected path (below). | STOP `protected_path` |
| 3 | Infra or known flake | `ci_policy` infra conclusion (`TIMED_OUT`, `STARTUP_FAILURE`, infra name pattern), or the failure signature matches `config/known_flaky_checks.json` (job + test id + issue ref, e.g. #1475). | RERUN (Decision 4) |
| 4 | Base is red | The latest completed `ci.yml` push run on the base branch has the same job red. | STOP `base_red` ("unrelated `main` breakage") |
| 5 | Repairable | Job kind is **lint** (ruff steps in `lint`), **type** (`type-check`, mypy), or **test** (`test`, `test-shard`, pytest steps), AND every parsed failure location is in the story's touched set. | REPAIR |
| 6 | Anything else | Process gates in `lint` (definition of done, OpenSpec, proof-path, reachability, claims), `coverage`/`shard-union` arithmetic, `build`, `install-smoke`, TypeScript jobs, `uv lock --check`, conflicts, BEHIND/DIRTY, unparseable logs. | STOP `out_of_scope` or `unattributable` |

Touched set. `git diff --name-only <base>...<H>` for the PR, taken from the API (`gh pr view --json files`) and cross-checked against the local worktree. It is the files the story changed, including the fix commits already pushed by this loop.

Failure locations. Parsed from logs with three small, tested parsers: ruff (`path:line:col: CODE`), mypy (`path:line: error:`), pytest (`FAILED path::test` and short-traceback `path:line:` frames). A test failure is attributable if any reported frame, or the test file, is in the touched set. That covers a touched source file that breaks an untouched test; the repair may then edit the touched source file. A failure with no parseable location is `unattributable`, a stop. The parsers fail closed: they never guess a path.

Protected paths (never repairable, never editable by a repair):
`.github/**`, `scripts/check_*`, `scripts/ci_*`, the vgate and hook files, `pyproject.toml`, `uv.lock`, `config/**` (including baselines and the flaky registry), `verdict/openspec_vendor/**`, `docs/proof/**`, `openspec/**`, `verdict/operator_policy/**`, `verdict/orchestration/ready_gate.py`, `deliver_*.py`, `ci_repair*.py`, `verdict/ci_policy.py`.

### 4. Reruns of infra failures and known flakes

- Only on the **same head**, only the failed jobs: `POST repos/{owner}/{repo}/actions/jobs/{id}/rerun` (the call `pr_watcher_github.rerun_check` already uses), never a new commit.
- Budget: 2 reruns per delivery, counted in `ci_repair.json` before the call. Separate from the 2 fix attempts, because a rerun changes nothing and costs nothing in model spend.
- If the same job goes red a third time on infra or flake grounds, STOP `rerun_exhausted`. A "flake" that fails three times is not treated as one.
- A rerun that turns green proceeds to the normal gate on the same head. No review is repeated, because the head did not change.

### 5. The attempt bound and the stop conditions

Constants, not configuration beyond lowering:

```python
MAX_FIX_ATTEMPTS = 2  # ADR-052 decision 4; --ci-repair-attempts may lower it (0..2), never raise it
MAX_RERUNS = 2
MAX_HEAD_REENTRIES = 2  # Decision 9
DEFAULT_LOOP_DEADLINE_S = 10800.0  # 3 h wall clock for the whole loop
```

Durable counting. `ci_repair.json` sits beside `delivery.json` in the run directory, written atomically with a digest, like the delivery record. An attempt is recorded as `started` **before** the repair run is launched and before any model spend. A crash, a kill or a re-run of `verdict deliver` therefore finds the attempt already spent, and cannot restart the count. Nothing resets the count. Only the operator can delete the record, deliberately.

Each attempt is: classify, reproduce on `C` (Decision 11, not counted), record `started`, repair run, local reproduction of the failing command, fence check, commit, push, review, CI wait on the new head. An attempt ends `green`, `red_again`, or a stop.

Stop codes (`CiRepairReason`, all leave the PR draft):

| Code | When |
|---|---|
| `attempts_exhausted` | 2 attempts spent and CI is still red |
| `rerun_exhausted` | 2 reruns spent and CI is still red on infra/flake grounds |
| `secret_class`, `protected_path`, `base_red`, `out_of_scope`, `unattributable` | Decision 3 |
| `log_unavailable`, `gh_failed` | Evidence cannot be read |
| `empty_fix` | The repair run produced no diff |
| `fence_violation` | The fix edits outside the touched set, edits a protected path, or weakens a check (Decision 6) |
| `local_repro_failed` | The failing command still fails locally on the fix; nothing is pushed |
| `not_reproducible` | The failure does not fail locally on the unmodified head and the one allowed rerun was red again, or it cannot be run (Decision 11). No attempt is spent |
| `loop_locked` | Another `verdict deliver` holds the run's lock (Decision 12). Nothing is changed |
| `vgate_rejected` | The pre-push gate refused the push |
| `branch_moved` | The branch was not exactly the current head when the remote received the push (the lease was refused and a re-read finds the branch at a changed tip; a deleted branch is `branch_missing`) |
| `branch_missing`, `push_cas_unavailable` | The remote branch is absent (never created), or the compare-and-set on push cannot be relied on (Decision 7) |
| `head_unrecorded`, `head_not_current`, `head_moved` | The remote head is not explained by the recorded chain, is a historic (superseded or abandoned) head, or advanced from the current head and was not adopted (Decision 7 table) |
| `ready_unproven` | The PR reads as ready but the exact-head ready evidence does not match, or the head changed or could not be read after `gh pr ready` (Decision 8). Nothing is merged, un-readied or repaired |
| `delivery_record_conflict` | The `delivery.json` compare-and-set found other values (Decision 10) |
| `review_failed`, `no_cross_family_reviewer` | Decision 8; passed through from the gate |
| `policy_denied`, `policy_unavailable` | `admit_action` for `ci.repair` refused, or could not be read |
| `budget_exhausted` | Route budget or quota for the repair run is spent, or no route is admissible |
| `deadline` | The loop deadline passed |
| `prepush_skip_set` | `VERDICT_PREPUSH_SKIP` is set in the environment at start |
| `record_invalid` | `ci_repair.json` fails its digest |

Every stop, and READY, is a terminal state. There is no state in which the loop waits without a deadline.

### 6. The repair run and its fence

The repair is one orchestrate-style node, run in the separate repair worktree (Decision 17) at exactly the current head `C`. The loop checks that the worktree is clean and at `C`, using the same check delivery uses (`check_worktree_at_commit`). Its goal text is a fixed template. Its data block holds the redacted, fenced log excerpt, the failing locations, the touched-file list and, on attempt 2, the attempt-1 diff and its outcome. Its execution constraints allow edits only to the touched set, and its verification command is the reproducible failing command: `ruff check <files>`, `mypy <files> --strict`, or `pytest -q <node ids>`. It selects its route through the existing selector and budget. No model is hardcoded.

Before anything is committed, deterministic checks on the repair's diff. They are code, not a prompt, and any hit is `fence_violation` with the rule named. The attempt is spent and nothing is pushed.

**Fence (paths).** Every changed path is in the touched set and none is protected. Protected paths, always, regardless of the touched set: `.github/**` (workflow files), the gate and lint tooling (`scripts/check_*`, `scripts/verify_*`, `config/**`, `verdict/operator_policy/**`), the project's test and lint configuration (`pyproject.toml`, `pytest.ini`, `tox.ini`, `setup.cfg`, `ruff.toml`, `mypy.ini`, `conftest.py` and `tests/conftest*.py`), lockfiles, and everything the delivery push gate already protects. New files are allowed only under `tests/` and only for a failing test's own module (operator question 2). Renames and mode changes count as changes to both paths. Symlinks are resolved before the check.

**No weakening (content).** Computed on the parsed diff (Python AST for `.py`, line rules otherwise), so reformatting does not hide a hit. The diff must not:
- delete or rename a test function, test class or test file, or reduce the number of collected tests (the loop compares `pytest --collect-only -q` counts on `C` and on the fix);
- delete, comment out or weaken an assertion (an `assert`, `pytest.raises`, `assertEqual` family or a `mock.assert_*` call), or turn one into a bare `pass`, or widen an expected value to a wildcard or `ANY`;
- add `pytest.mark.skip`, `skipif`, `xfail`, `pytest.skip(...)`, `importorskip`, `# pragma: no cover`, `# noqa`, `# type: ignore`, `# fmt: off`, `# ruff: noqa`, `typing.TYPE_CHECKING` guards that hide a symbol, or per-file or global lint/type ignores;
- add `--no-verify`, `continue-on-error`, `|| true`, `-k`/`--deselect`/`--ignore` selection, or lower a threshold or a retry count of a check;
- raise a timeout or add a retry to hide a failing test (the failure must be fixed, not outwaited).

Reading the rule from the other side: a fix may change production code, or change a test so that it states the same requirement correctly. When the honest fix is "the test is wrong", the fence cannot tell, so that case is the operator's: the loop ends `fence_violation` or `out_of_scope` and says so, and does not decide it.

**Fail-closed.** An unparseable file, a diff the checker cannot classify and a checker exception are all `fence_violation`. There is no "unknown, allow" branch. The checker is a pure function of (base tree, fix tree) and is tested with a mutation corpus (tasks 3.x): every weakening above must be caught.

**Local reproduction.** The failing command passes locally on the fix. If not, `local_repro_failed` and nothing is pushed. The attempt is still spent.

### 7. Pushing a fix: a repair push, separate from the create-only delivery push

`push_branch` in `deliver_publish.py` is create-only: it refuses a branch that already exists. It is **not** changed and not reused. The loop has its own function, `push_fix`, with its own tests, because "update a branch the delivery created" is a different authority from "create a branch".

**Intent before push, recorded chain only.** The head lineage lives in `ci_repair.json` as an append-only list of records, each `{head, parent, origin, tree_digest, attempt, state}` with `origin` one of `delivery`, `loop_fix`, `pipeline_autofix` and `state` one of `intended`, `pushed`, `observed`, `superseded`, `abandoned`. The first record is the head the delivery pushed (`H0`, from `delivery.json`).

Three words are used with one meaning throughout this change and in the specs:
- **Current head `C`**: the single most recent record in state `pushed` or `observed` (initially `H0`). The loop only ever builds on `C`.
- **Intended head `I`**: at most one record in state `intended`, whose parent is `C`. It is the push in flight.
- **Historic head**: every other record: older `observed` heads (once a newer head is current they become `superseded`) and `abandoned` heads. A historic head is **never** a valid remote head.

1. The fix is built as **one new commit on top of `C`**, in the separate repair worktree (Decision 17). Subject `fix(ci): <check> on #N (attempt k/2)`, with a trailer naming the loop and the repair run id.
2. **Before any network write**, the loop appends `{head: <fix sha>, parent: C, origin: loop_fix, tree_digest, attempt: k, state: intended}` and saves the file atomically. Only then does it push.
3. **Compare-and-set against the exact old SHA.** The push names the expected old value explicitly:
   `git push --force-with-lease=refs/heads/<branch>:<C> origin <sha>:refs/heads/<branch>`
   so the remote applies the update only if the branch is still at exactly `C` at the moment it receives the push, not merely when the loop last looked. This is the same explicit-expected form `push_branch` already uses (there with an empty expected value, create-only). It is not a force-push, because the loop also checks, before the push and in the repair worktree, that `<sha>` is a **direct child** of `C` (`git rev-parse <sha>^ == C`, exactly one parent) and that `C` is an ancestor of `<sha>`, so the update can only be a fast-forward. The loop also reads the remote branch first: if it does not exist the loop stops with `branch_missing` and never creates it (a lease with a non-empty expectation also fails on an absent ref, so a creation cannot happen even if the branch vanishes after the check). A refused lease is then reconciled by reading the remote again: the branch is gone -> `branch_missing`; it exists at a tip other than `C` -> `branch_moved`; the read fails -> `branch_moved` is not assumed and the result is `head_unrecorded`. A deletion is therefore never reported as `branch_moved`.
4. Require a trusted pre-push check on the actual push advertisement: exactly the intended destination ref, intended local SHA and nonzero remote OID `C`. Refuse missing, malformed or different input before transfer. A preflight read cannot substitute for this check. If the installed hook cannot enforce it alongside unchanged vgate, stop with `push_cas_unavailable`. The lease still guards movement after advertisement. The push goes through the real pre-push hook, so vgate runs, **unchanged**: the loop neither edits nor wraps vgate and sets no skip variable. It refuses to start when `VERDICT_PREPUSH_SKIP` is set. The loop treats the lease as the only force-like option and refuses any other (`--force`, `+refspec`, `--no-verify`, `--mirror`, `--delete`).
5. On success the record becomes `pushed`; when the PR's head is read back as that sha it becomes `observed`, and the previous current head becomes `superseded`.

**Policy and fail-closed.** The operator policy has no rule against `--force-with-lease` (it has no rule on push flags at all), and the delivery already depends on it. But if the operator policy or the hook environment of an installation prohibits any `--force*` option, the loop does **not** fall back to a plain push: a plain push cannot assert the remote's old value at receive time, so the loop stops with `push_cas_unavailable` and pushes nothing until an equivalent compare-and-set exists. Question 8 records this.

**What the lease does and does not prove.** It proves the remote branch was exactly `C` when the remote applied the update. Whether `git` sends the expected value as the old value in the update command (so the check is made on the remote and not only on the client's earlier advertisement) is the documented git behaviour, but it is NOT verified here: build task 5.1 proves it against a bare repository whose branch is moved between the loop's read and its push, and fails closed (`push_cas_unavailable`) if the race is not caught.

**Recovery after an interruption: one table, one answer.** `classify_remote_head(R, chain)` decides from the remote head `R` and the recorded chain only. Rows are evaluated top to bottom and the first match wins. `R` is "absent" when the branch does not exist; "descendant of X" means X is a proper ancestor of R; an ancestry check that fails (fetch error, shallow, unknown object) counts as "unknown".

| # | `R` | Result |
|---|---|---|
| 1 | absent | `branch_missing`: stop, nothing created |
| 2 | equals `C`, and no `intended` record | continue from `C` |
| 3 | equals `C`, and an `intended` record exists | the push never landed: mark it `abandoned`, the attempt stays spent, no blind retry of that commit |
| 4 | equals `I` | the push landed and the process died before recording: mark `I` `pushed`, make it current, continue; the attempt stays spent |
| 5 | equals any other recorded head: `superseded`, `abandoned`, or an `intended` record that is not the single current `I` | `head_not_current`: stop. This is a rollback (a force-push back to an old head) or an abandoned push that landed late. It is never "recovered", and a commit that is recorded but historic is never adopted |
| 6 | `R` exists but ancestry between `R` and `C` cannot be determined | `head_unrecorded`: stop |
| 7 | `R` exists, is in no record and is **not** a descendant of `C` (unrelated or rewritten history) | `head_unrecorded`: stop |
| 8 | `R` descends from `I` (the in-flight push landed and then the branch advanced) | mark `I` `pushed`, make it current, then evaluate `R` against it as row 9 or 10 |
| 9 | `R` is in no record and **descends from `C`**, whoever wrote it and whatever its author, subject or trailer say (a copied loop trailer included), and adoption is disabled (the shipped state, Decision 9) **or enabled but any adoption proof fails or cannot be obtained** | `head_moved`: stop |
| 10 | `R` descends from `C`, adoption is enabled, and Decision 9's trusted source and all content checks hold for a single commit | adopted as `pipeline_autofix`, recorded as current |

A commit's text never changes its row: only graph position (row 7 versus 9) and, for row 10, the Decision 9 proofs do. A deletion is decided by row 1 and by the push-refusal reconciliation in step 3, never by `head_moved`.

**Examples, one per outcome.** With chain `H0 (C) -> F1 (superseded) -> F2 (C, current)` and an `intended` record `F3` whose parent is `F2`:

| Remote branch | Row | Result |
|---|---|---|
| (deleted) | 1 | `branch_missing` |
| `F2` | 3 | `F3` abandoned, continue |
| `F3` | 4 | recovered as pushed |
| `F1` (rollback) | 5 | `head_not_current` |
| `X`, one commit on `F2`, any author, with the loop's trailer copied, adoption off | 9 | `head_moved` |
| `X`, one commit on `F2`, identical tree to the autofix, adoption on but no trusted source | 9 | `head_moved` |
| `X` on `F3` (the in-flight push landed, then someone advanced it) | 8 then 9 | `F3` pushed, then `head_moved` |
| `X` forked from `H0`, not containing `F2` | 7 | `head_unrecorded` |
| the object cannot be fetched or the ancestry check errors | 6 | `head_unrecorded` |
| one pipeline-autofix commit on `F2` with a trusted source, adoption on | 10 | adopted |

Every row stops the loop, pushes nothing and spends no attempt unless it says otherwise. The sets are disjoint and exhaustive: a test table pins one row per case, including a rollback to each kind of historic head and a late-landing abandoned head, and asserts no input matches two rows with different results. `branch_missing`, `branch_moved`, `head_unrecorded`, `head_not_current` and `head_moved` differ in the advice the evidence comment gives and are never interchanged.

Other rules:
- Before the push the loop runs `scripts/check_lint_gates.py` locally (vgate does not run the CI `lint` job's gates). A failure is `local_repro_failed`, with no push.
- A `vgate_rejected` push leaves nothing on the remote. It consumes the attempt. Its redacted output goes to the next attempt, if one is left.
- The base and default branch are never pushed to. The loop reuses the `PROTECTED_BRANCHES` check of `push_branch`.

### 8. Every fix head needs green checks and an independent review of that exact head

The in-run review (`plan.review`) judged the integration commit, not this fix. After a push the gate is entered for the new head `H'` with a new keyword:

```python
run_pr_ready_gate(plan, pr_ref=..., head_sha=H', reviewer=..., review_required=True, excluded_families=...)
```

`review_required=True` makes the gate run the cross-family review whatever `plan.review.level` says. Today it skips the review when the in-run level was already `family`.

**READY needs both, on the same head.** Verdict READY means: every required check is green on `H'`, an independent review approved `H'` (read back from the recorded review, not from a review of an earlier head), and the PR was read back as ready on `H'` after the `gh pr ready` call. A stale green or a stale approval never counts.

**GitHub's draft flag is not Verdict READY.** `gh pr ready` flips only the draft flag. It takes no expected head, so it is **not** a compare-and-set: between the loop's last head check and the flip, someone can push, and the flag then marks a head nobody reviewed as ready. Verdict therefore treats the flag as a request and READY as a later, separate fact the loop proves by reading, and it does not claim the PR is "always draft" or "ready only on `H'`" because of the call. The ready-gate reuse in the build keeps its exact-head wording for what Verdict records, not for what GitHub's flag guarantees.

**All fixer families are excluded, and are recorded before they can run.** The reviewer's excluded set is the plan's implementer families plus the family of **every route the loop dispatched for a repair**, read from `ci_repair.json`. A route is written to `fixer_routes` (`{attempt, route, family, state: dispatching}`) and saved atomically **before** the repair run is dispatched to it, so a crash during or right after the dispatch cannot lose it. The same holds for a **fallback**: when the routed selection falls back to another route inside an attempt (unavailable, rate limited, policy retry), each fallback route is appended and saved before it is dispatched, and every one stays in the set whether it produced a diff, failed, was rejected by the fence or was abandoned. A route's family is resolved from the inventory when it is recorded; if the family cannot be resolved the loop does **not** invent a family for it, and it is not treated as a distinct family that could satisfy the exclusion. An unresolved family blocks readiness: the loop stops with `no_cross_family_reviewer` unless the family is independently established (an operator-owned inventory entry or the route's own recorded model-family fact) before the review is chosen. If nothing is left for the reviewer, STOP `no_cross_family_reviewer`. The pipeline autofix is deterministic tooling, not a model, and adds no family.

**Ready sequence, with the exact SHA at every step.**
1. **Precheck.** Read the PR head `P`. `P` must equal `H'`, the PR must be open and a draft, and the loop must hold the green checks and the approval for `H'`.
2. **Persist.** Save `ready_evidence` to `ci_repair.json`: `{head: H', checks: [{name, conclusion, run_id}], review: {route, family, verdict, reviewed_head}, recorded_at, state: requested}`. Only then call `gh pr ready`.
3. **Call.** `gh pr ready <pr>` (no SHA can be passed).
4. **Re-read immediately.** Read the PR head `P2` and the draft flag. Only if the PR is ready **and** `P2 == H'` does the evidence become `confirmed`, and only then is READY projected into `delivery.json` (Decision 10). The projection never rests on the call having returned success.
5. **Changed or unknown head.** If `P2 != H'`, or the head cannot be read, or the read is stale or fails, the result is `ready_unproven`: READY is not projected and nothing authorizes a merge. The loop does **not** try to put the PR back to draft: the PR may by now carry a newer head that someone else pushed for their own reasons, and flipping it back would act on a commit the loop never reviewed or owned. It records `ready_unproven` with `P2`, prints it, and says in the evidence comment that the PR is marked ready in GitHub on a head Verdict did not approve and must not be merged on Verdict's say-so.

**The UI toggle is not atomic and Verdict does not pretend it is.** A person can mark the PR ready or draft in the GitHub UI at any moment, and a push can land in the gap in step 3. After such a race the draft flag can be anything. What Verdict guarantees is narrower and checkable: it records READY only for a head it saw both approved and green and read back as ready, and it records `ready_unproven` otherwise.

**The merge guard checks the head on its own.** Nothing in this change authorizes a merge, and a PR that shows as ready is not thereby mergeable. The merge authority tracked in #1436 must, independently of this loop and of the draft flag, read the PR head at merge time, require it to equal the head in a `confirmed` ready evidence, and pin the merge to that SHA (`--match-head-commit`, as AGENTS.md already requires). A `ready_unproven` record, or a head that differs from the evidence, is a refusal there. This design states the contract; it does not implement the guard.

**Interrupted after `gh pr ready` and before the projection.** The next run does not repair again. It reads the PR: if it is open and ready, its head equals `ready_evidence.head`, and the evidence is `requested` or `confirmed` for that head, the loop confirms it with the same re-read as step 4, projects READY into `delivery.json`, and spends no attempt and no review. This reuses the exact-head ready evidence and adoption pattern of #1503 (`deliver-hands-off`, `delivery-pending.json` with an `adopted_ready` outcome); the two share one reconcile function, and until #1503 lands the loop carries the same check as its own stage. If the PR is ready but its head differs from the evidence, or no evidence exists, the loop stops with `ready_unproven` and changes nothing: it never marks a PR ready, never un-readies one, and never repairs a PR that is already ready.

Outcomes:
- review passes and required checks green on `H'` -> ready sequence above; READY only after the read-back confirms `H'`.
- `review_failed` or `no_cross_family_reviewer` -> STOP. A failing review of a fix is not a CI failure and is not repaired by the loop. The fix commit stays on the branch, the loop does not call `gh pr ready`, and the evidence comment says the head is unreviewed or rejected.
- A rerun with no new commit does not repeat the review, because the head is the same.

### 9. Heads that move without the loop: adoption of a pipeline autofix is disabled until the workflow can prove its output SHA

The `lint` job commits `style: ruff autofix (pipeline)` as `verdict-autofix` onto same-repo PR branches. That moves the head under the loop. A tree that equals what the autofix would produce shows only that the content is right. It does not show that the pipeline pushed it: a person can push the identical tree, and the autofix step for the parent head reports success even when it changed nothing. The author, subject and trailers are free text. **None of these proves who pushed commit `A`.**

**Rule.** A moved head is adopted as `pipeline_autofix` only when a trusted source links an authorized workflow run to the exact output SHA `A`, **and** the content checks below pass. With no such source the loop does not adopt: every moved head stops with `head_moved` (precedence in Decision 7). **Adoption is disabled in this change** because that source does not exist today (see Evidence below). Question 6 asks the operator to fund the prerequisite.

**Trusted source (the contract a future workflow must meet).** Evidence is trusted only if the GitHub-side author of it cannot be a person with push access, and it names `A`. Concretely, a check run created by the `github-actions` app (a person's token cannot create check runs) belonging to a `ci.yml` run of the parent head `C`, whose output records `A` as the SHA it pushed, and `A`'s parent is `C`. A commit status, a PR comment, a commit message or a trailer does not qualify: a person with write access can create or copy each. The loop reads the check run through the API, matches the app, the workflow run id, `head_sha == C` and the recorded `A` byte for byte.

**Content checks (all required, in addition, never instead).**
1. `A` is a single commit whose parent is the current head `C`.
2. In the separate repair worktree at `C`, the pinned autofix commands (`ruff check --fix-only --exit-zero .` then `ruff format .`, from the loop's own constants, not the branch's workflow file) produce a tree identical to `A`'s.
3. No changed path is protected (Decision 6).
4. At most `MAX_HEAD_REENTRIES` (2) adoptions, none spending a fix attempt; each re-enters the gate for `A` (new review, new green run).

**Same tree, different authority.** A commit whose tree passes check 2 but for which no trusted source names `A` (a person pushed it, or the step was a no-op and someone else pushed) is `head_moved`. The tree match never substitutes for the source.

**Evidence today.** What the `lint` job does is known from the workflow at the base commit: it runs the two pinned commands and commits with `-a` as `verdict-autofix` on same-repository PRs. Nothing in it records the SHA it pushed, and the push uses the job token. Whether the repository activity API's push events (ref, before, after, actor) could serve as the source is NOT verified; the actor would be the token's identity, which a person's token or a bot of the same identity might share. So build task 5.3 is research plus a prerequisite: find or add a source meeting the contract (most likely a workflow step that creates a check run naming the pushed SHA, an operator-owned workflow change in its own story), and only then enable adoption. Until then the loop ships with adoption off and a test that asserts it.

### 10. How it ends

Exactly one of two outcomes, recorded in `ci_repair.json` (the source of truth for the repair) and projected into `delivery.json` (`ready`, `ready_reason`) under the compare-and-set rule below:

**READY.** Verdict READY holds only when review on the final head and every required check on that exact head are green and the PR is read back as ready on that head (Decision 8); the `gh pr ready` flag alone is not READY. `ci_repair.json` records, for each attempt, the old and new head, the commit, the repair route, the reviewer route and review status, and the CI result. Nothing merges, approves, closes or labels.

**STOP and tell the operator.**
1. The loop does not mark the PR ready. It stays a draft unless someone else changed that.
2. One evidence comment on the PR, created or edited in place through a hidden marker `<!-- verdict-ci-repair:<run_id> -->`, so a re-run never posts twice. It contains: the stop code and one-line reason, the attempts used (n/2) and reruns used, the failing jobs with links to their check runs, a redacted excerpt of at most 4 KiB per failing job (omitted for `secret_class`), each fix commit and its review status, and what the operator can do next.
3. `verdict deliver` prints the same stop line on stderr, includes it in `--json`, and exits with `EXIT_CI_STOPPED = 5`. The gate's stop is exit 0 today. See the operator list.

**The `delivery.json` projection never overwrites other evidence.** `delivery.json` is the delivery's digest-bound record and carries unrelated final evidence (receipt and event digests, `delivered_at`, review fields, the PR URL). The loop changes **only** `ready` and `ready_reason`, as one compare-and-set under the run lock:
1. Read the record and check that it belongs to this run (run id, issue, PR URL and branch match the #1434 binding, as `_record_mismatches` does today). Otherwise `delivery_record_conflict`, no write.
2. The write is allowed only if the record still holds the values the loop saw when it started: `ready == false` and `ready_reason` equal to the delivery's own `ci_red` stop. If `ready` is already true, or the reason is anything else (an operator, `verdict deliver` or another path recorded a later outcome), the loop does not write: it records `delivery_record_conflict` in `ci_repair.json`, prints it, and leaves the record as it is. A stale loop therefore cannot turn a later READY back into a stop, nor a stop into a READY.
3. Every other field is copied through unchanged, and the digest file and JSON are rewritten atomically by the existing `write_delivery_record`, digest first. No new field is added to the record in this change.
4. READY is projected only when `ci_repair.json` holds the exact-head green and review evidence of Decision 8 for the PR's current head.

### 11. Reproduce before spending: the failure must fail locally on the unmodified head

Before an attempt is recorded as started, the loop runs the failing command (`ruff check <files>`, `mypy <files> --strict`, `pytest -q <node ids>`) in a clean worktree at the current head `C`, with no model call. The ids and paths come from the validated parsers only.

- Fails locally: a real failure, go on to the attempt.
- Passes locally: CI saw something this machine does not (a flake, an environment slip). One rerun of the failed job on the same head, from the rerun budget. If it is red again the loop stops with `not_reproducible`. **No fix attempt is spent and no model is called**, because a repair of a failure nobody can see would only invent a diff.
- Cannot be run (missing dependency, unparseable id): `not_reproducible`, a stop.

This is what keeps a flake from being "repaired" into a weaker test, and it is the cheap half of the flaky-versus-real split. The other half is the registry (Decision 3 row 3) and the third-red rule (Decision 4).

### 12. One writer per delivery

`run_ci_repair_loop` takes an exclusive, non-blocking `flock` on `ci_repair.lock` in the run directory before it reads `ci_repair.json`, and holds it until the loop ends. A second `verdict deliver` on the same run exits at once with `loop_locked` and changes nothing. The lock is advisory, local, and released by the kernel on a crash; the durable counters (Decision 5) are what survive it.

### 13. What the loop writes to GitHub, and how often

The loop writes to GitHub in exactly three ways, all through `gh` with an argument list.

| Write | When | How often |
|---|---|---|
| `git push` of one fix commit | After the fence and local reproduction pass | At most 2 per delivery, via the pre-push gate |
| `POST .../actions/jobs/{id}/rerun` | Infra failure, registry flake, or a failure that does not reproduce locally | At most 2 per delivery, same head |
| One PR comment, marker `<!-- verdict-ci-repair:<run_id> -->`, created once and edited in place | When the loop reaches a terminal state: READY after at least one fix or rerun, or any stop | One comment per delivery. A re-run edits it. No per-attempt, per-poll or per-rerun comment |

It never comments on the issue (the PR body already says `Refs #N`; the operator reads the PR). It never merges, approves, closes, labels, requests reviewers, or changes the draft state except through `gh pr ready` in the gate, and never sets a PR back to draft (Decision 8). The comment is built from the same escaping helpers as the PR body (`deliver_render`: no `@mentions`, no closing keywords, issue references only as `Refs #N`), is length-bounded, and for `secret_class` names only the job and conclusion.

### 14. pr-watch reports to GitHub, not Linear (second half of #1272, ADR-052 decision 11)

Today `verdict pr-watch` extracts a Linear story from the branch or PR body (`linear_issue_for`, `--linear-team`), queues a Linear comment per transition (`pending_events`, `deliver_linear_events`) and its CLI always passes `linear=None`, so in practice it writes only to the local digest file. This change moves the report to GitHub and removes the Linear path.

**Where.** The target is the PR itself, and for a hand-over also its issue. The issue number is the single `Refs #N` in the PR body that `deliver` wrote (`deliver_render`); a PR without one gets the PR comment only.

**What and how often.** Only transitions the watcher already emits (`new_failure` for RETRY and REPAIR, `blocked` for BLOCKED), keyed as today by `repo`, PR, exact head and classification, so the durable idempotency key still makes it transition-only.

| Write | When | How often |
|---|---|---|
| PR comment, marker `<!-- verdict-pr-watch:<repo>#<pr> -->`, edited in place | A new transition on a head | One comment per PR for its whole life. It lists the latest status per head and is edited, never appended to. At most one write per PR per run |
| Issue comment, marker `<!-- verdict-pr-watch:<repo>#<pr>:<head>:handover -->` where `<head>` is the full 40-character head SHA | Only on `blocked`, once per (PR, head) | At most one per head, never edited by a later transition. Gives the operator the hand-over where the backlog lives |
| Nothing | READY, NO_ACTION, PENDING, an idle run | Idle runs write nothing and call no model |

**Capability.** The watcher's GitHub client stays an allow-list (`assert_no_mutation`). It gains exactly one write capability, `upsert_comment(repo, number, marker, body)`, which can create or edit a comment carrying the watcher's own marker and nothing else: no merge, approve, close, label, push, or edit of a comment that lacks the marker. The existing rerun call stays as it is. The `LinearClient` Protocol, `build_linear_event`, `deliver_linear_events`, `assert_no_mutation` for Linear, `MAX_LINEAR_RETRY`, `linear_issue_for`, `--linear-team` and the `linear_*` result keys are removed.

**The marker carries the head, so one head is handed over exactly once.** The handover marker names the exact head, and the watcher searches the issue's comments for that exact marker before it creates one: a head that already has its handover comment is never given a second, and a new head gets its own. The PR comment marker stays per PR (it is edited in place). A marker is looked up, never trusted for content: a comment carrying a marker is the watcher's only if its author is the watcher's own identity.

**Interruption after GitHub accepts the comment and before the queue records it.** The queue entry is acknowledged only after the send, so a crash between the two leaves an entry that looks unsent. The next run therefore does a **lookup before every create**: it lists the target's comments, and if one already carries the entry's marker it records the entry as sent (with that comment's id) and creates nothing. The PR comment is edited in place, so repeating the edit is idempotent, and the handover is created only after the lookup finds no marker for that head. The result is that a crash at any point yields at most one handover comment per head.

**Durability.** A comment is sent only from a durable queue written before the call, as the Linear one was: a failed send stays queued with a raised retry count and is retried by the next run, up to a cap, and is kept (never dropped) after the cap, visible in the `--json` result and the digest file. The local digest file stays the source of truth if GitHub is unreachable.

**`--linear-team`.** Accepted for one release as a deprecated no-op that prints a one-line warning on stderr, so a unit file or script that passes it does not break; the installed timer unit does not pass it. It is removed in the release after (see operator question 5). The state file keeps loading: stored `pending_events` with a `linear_issue_id` are discarded with a recorded count, not sent anywhere.

**Interaction with the repair loop.** While `ci_repair.json` is `active` for a PR, the loop is the only actor on it: pr-watch may report but must not rerun. A test also checks that no `REPAIR` action pushes. Text in the comments is built from escaped fields only (names, classification, counts, a link to the failing job), never from raw logs.

### 15. Run binding, Verdict home and origin: owned elsewhere, consumed here

This change does not own how a pull request is tied to its issue and run. #1434 owns the durable `(repository, issue, content_digest)` to run binding, its stages, reconciliation and closeout. The repair loop is a stage under that binding and reads its run through it. It never finds a run by the current directory, the branch name or the PR title. The build of this change depends on #1434 providing that lookup: until it exists the loop does not start and `verdict deliver` keeps today's `ci_red` stop.

- **Verdict home is per repository, never the cwd.** `ci_repair.json`, `ci_repair.lock` and the pr-watch state are resolved from the Verdict home of the bound repository (as the delivery record is), so the same command run from another directory touches the same files.
- **One origin resolver, owned by delivery.** The `owner/repo` of the origin and the `Refs #N` issue come from the shared resolver in the delivery module. The loop and pr-watch call it; they add no second parser of remote URLs or PR bodies. A PR body whose `Refs #N` does not match the binding is a hint that is ignored, and the report goes to the PR only.

### 16. Risk declaration

Risk class: **slow lane** (AGENTS.md: spend, account risk, an invariant).

| Risk | Worst case | Bound |
|---|---|---|
| Spend | Model calls on a PR that cannot be fixed | At most 2 attempts, each admitted through policy and the budget; a local reproduction gate spends none on flakes |
| Account / repository | A bad commit pushed to a delivery branch | Draft PR branch only, never the base branch, fast-forward only, through vgate, behind the fence, reviewed by an independent family before READY; no merge |
| Account / repository | Comment noise on a PR or an issue | One comment per delivery, one per PR for pr-watch plus one per blocked head, all edited in place |
| Invariant | An unbounded loop or a weakened review | Durable counters before work, a deadline, a lock, and a review of the exact head by a family that never ran a repair |
| Integrity | A weakened test or gate turns CI green | The fail-closed fence and the mutation corpus |
| Integrity | A foreign or lookalike commit treated as ours | Recorded head lineage and a proven autofix origin; text metadata is never provenance |

**Labels.** The loop and pr-watch create, edit and apply no labels, and never apply `merge:auto`. The only labels this work touches are the fixed ones the operator allowed: `wip` on a design PR this work opens itself, and `acceptance-red` on an alert this work creates itself. Neither the loop nor pr-watch creates such an alert in this design.

### 17. A separate repair worktree

The repair never runs in the delivery worktree or the operator's checkout. The loop creates a dedicated worktree for the run under the repository's Verdict home, at exactly the recorded head, with a clean-and-at-head check (`check_worktree_at_commit`) before every attempt and a fresh one for each new head. It is removed when the loop ends and swept by the next run if a crash left it. The autofix reproduction (Decision 9) and the local reproduction (Decision 11) use the same worktree.

### Code structure

```
verdict/orchestration/ci_repair.py          run_ci_repair_loop(), CiRepairReason, CiRepairRecord, counters
verdict/orchestration/ci_repair_classify.py classify_failures(), parsers (ruff, mypy, pytest), protected paths
verdict/orchestration/ci_repair_evidence.py fetch_failure_logs(), sanitise(), evidence comment render/post
verdict/orchestration/ready_gate.py         + review_required keyword (only change)
verdict/orchestration/deliver_publish.py    + push_fix() (fast-forward, no force, no skip)
verdict/orchestration/deliver_service.py    call the loop after a ci_red stop; mirror result in delivery.json
verdict/commands/parsers_deliver.py         + --ci-repair-attempts N, + EXIT_CI_STOPPED
config/known_flaky_checks.json              [{job, test, issue, added}]
verdict/orchestration/ci_repair_lineage.py    head lineage records (intended/pushed/observed/abandoned), recovery from the remote head, autofix proof
verdict/orchestration/ci_repair_fence.py    check_fence(base_tree, fix_tree) pure; mutation corpus in tests
verdict/pr_watcher_github.py                - linear_issue_for, + issue_for_pr (Refs #N), + upsert_comment (marker only)
verdict/pr_watcher_notifications.py         - Linear client/queue; + github comment events, durable queue, retry cap
verdict/pr_watcher.py, pr_watcher_state.py  - linear_* keys and MAX_LINEAR_RETRY; discard stored Linear events on load
verdict/commands/parsers_pr_watcher.py      --linear-team kept one release as a deprecated no-op
docs/CONFIGURATION.md, CHANGELOG.md         pr-watch section, removal notice
```

Everything external goes through the existing injectable `CommandRunner`, `clock` and `sleep`, so tests run no process, network or model call.

## Test strategy

- **Unit, classification:** one test per row of the Decision 3 table, including a mixed set (one repair job plus one secret job stops the whole loop), the unparseable-log case, and a touched source file breaking an untouched test.
- **Unit, counters:** the attempt is durable before launch; a simulated crash mid-attempt resumes with the attempt spent; `--ci-repair-attempts 3` is rejected; a tampered `ci_repair.json` is `record_invalid`.
- **Unit, push:** the argv of every push is exactly `--force-with-lease=refs/heads/<branch>:<C>` plus `<sha>:refs/heads/<branch>` and no other force-like option (`--force`, `+`, `--no-verify`, `--mirror`, `--delete`); the fix is a direct child of `C`; the environment has no `VERDICT_PREPUSH_SKIP` and start is refused when it is set; an absent branch is `branch_missing` and is never created; a prohibited lease is `push_cas_unavailable` with no plain-push fallback; a hook rejection is `vgate_rejected` and the remote is unchanged. **Race test against a real bare repository:** the branch is advanced between the loop's read and its push, the push is refused by the remote, nothing is overwritten and the result is `branch_moved`; if the remote accepts it the build fails (this proves the lease is checked at receive time).
- **Unit, review:** with `plan.review.level == "family"`, a fix head still triggers the reviewer; the fixer's family is excluded; a pass on `H'` cannot ready head `H''`.
- **Unit, fence (mutation corpus):** one fixture per forbidden form in Decision 6, each a pair (base, fix) that must be `fence_violation` with the rule named: deleted test function, deleted test file, deleted `assert`, assertion turned into `pass`, expected value widened to `ANY`, added `skip`/`skipif`/`xfail`/`importorskip`, `noqa`, `type: ignore`, `pragma: no cover`, `fmt: off`, a per-file ignore in `pyproject.toml`, `continue-on-error` in a workflow, a touched `.github/**`, `conftest.py`, `uv.lock`, `config/**`, a rename of a test file, a symlink pointing into a protected path, and a drop in the collected-test count. Plus the allowed side: an honest production fix and a test edit that keeps every assertion pass. An unparseable file and a checker exception are `fence_violation`.
- **Unit, reproduction:** a failure that passes on `C` causes one rerun and no model call, then `not_reproducible` with no attempt spent; a failure that fails on `H` proceeds.
- **Unit, push and lineage (interrupted pushes):** kill after `intended` and before the push (remote at `C`: attempt stays spent, record `abandoned`, no blind retry); kill after the push and before `pushed` (remote at the intended head: recovered, not repeated); a remote head in no record with unknown ancestry or proven not to descend from `C` stops with `head_unrecorded`; a rollback to a superseded head and a late-landing abandoned head are `head_not_current`; `push_fix` never uses `push_branch` and `push_branch` stays create-only (existing tests unchanged); no `--force`, `+refspec` or `--no-verify`.
- **Unit, lookalike and adoption:** with adoption off (the shipped state) every moved head is `head_moved`, asserted by a test. With adoption forced on in a test: a commit with the autofix author and subject but a different tree; **the identical tree pushed by a person while the step for the parent was a no-op (same tree, different authority)**; a check run from a non-`github-actions` app; a check run naming a different SHA or a different parent; a commit status or a comment naming `A`; two commits; and a parent that is not the recorded head are each `head_moved`. Only a commit that passes the trusted-source match and every content check is adopted. Provenance is never read from author, subject or trailer.
- **Unit, remote-head table:** one test row per row of the Decision 7 table and one per worked example (a copied trailer on a descendant is `head_moved` with adoption off and with adoption on but failed proof; a non-descendant is `head_unrecorded` whatever its trailer; a deletion is `branch_missing` before the push and after a refused lease, a changed extant tip is `branch_moved`), plus a generated cross product of (R in {absent, current, intended, superseded, abandoned, descendant of current, descendant of intended, unrelated, ancestry unknown, loop lookalike}) x (adoption off, on); each combination yields exactly one result and the results match the table.
- **Unit, delivery.json projection:** only `ready` and `ready_reason` change and every other field is byte-identical; a record whose `ready` is already true, whose reason differs, or that belongs to another run is not written and yields `delivery_record_conflict`; a stale stop never overwrites a later READY; the digest file matches after the write.
- **Unit, fixer families persisted first:** a crash injected after a route is dispatched and before it returns leaves the route and its family in `ci_repair.json`; each fallback route is saved before its dispatch; the reviewer exclusion on resume includes every dispatched route (diff-producing, failed, rejected, abandoned and fallback); an unresolvable family is never replaced by an artificial one and blocks readiness with `no_cross_family_reviewer` unless independently established.
- **Unit, ready sequence and the gap:** a push landing between the precheck and `gh pr ready`, and one between `gh pr ready` and the read-back, each give `ready_unproven` with the new head recorded, no READY projected, no call to set the PR back to draft, and no repair of the newer head; a read-back that fails or returns an unknown head is `ready_unproven`; a precheck on a head that differs from the evidence stops before `gh pr ready`; the read-back must be after the call in the call log. **Merge guard contract test:** with `ready_unproven` or a head differing from the confirmed evidence, a merge check refuses; a merge is pinned to the evidenced SHA.
- **Unit, interrupted ready:** kill after the evidence save and before `gh pr ready` (re-checks and proceeds, no second repair); kill after `gh pr ready` and before the projection (adopted, READY projected, no attempt, no review, no repair); a PR ready on another head or with no evidence is `ready_unproven` with nothing changed; a PR already ready at start is never repaired.
- **Unit, review families:** the excluded set contains the family of every recorded repair route, including an abandoned attempt; with none left the stop is `no_cross_family_reviewer`; a review or a green run of an earlier head never readies a later one.
- **Unit, binding and home:** the loop finds its run only through the #1434 binding; from another cwd it reads and writes the same files in the repository's Verdict home; a missing binding means no loop and today's `ci_red` stop; pr-watch and the loop call the delivery resolver (no second remote or `Refs` parser; a grep test).
- **Unit, labels:** no label or `merge:auto` call exists in the loop or watcher modules (static test).
- **Unit, lock:** a second loop on the same run exits `loop_locked` and changes no file.
- **Unit, GitHub writes (loop):** exactly one evidence comment per delivery however many attempts, reruns and re-runs happen; the second run edits it; no write to the issue; the body has no `@mention`, no closing keyword and no raw log text.
- **Unit, pr-watch:** a transition writes one PR comment and edits it on the next transition; `blocked` writes one issue comment per head and no more; an idle run writes nothing; a failed send is queued and retried, and kept after the cap; a PR with no `Refs #N` gets the PR comment only; the writer cannot create or edit a comment without its marker and has no merge, approve, close, label or push method; `--linear-team` warns and does nothing; a state file with Linear `pending_events` loads and the events are discarded and counted; no Linear client, import or environment variable remains (grep test).
- **Unit, safety:** a log with an injected instruction and a log with a token-shaped string; the instruction stays inside the data block, the token is redacted, the log reaches no shell, branch name or commit subject.
- **Property:** from any starting state, the sequence of loop actions has at most 2 fix pushes and 2 reruns, and always ends in READY or a named stop.
- **Static:** no code path in the loop calls merge, approve, close, label or `--admin` (the same enforced-by-test rule the gate has).
- **Acceptance (from #1272), on installed main, recorded as proof:** (a) a PR with a seeded ruff error that `ruff --fix` cannot fix is repaired and READY is confirmed by the read-back; (b) a PR with a seeded test failure that cannot be fixed stops after 2 attempts with the evidence comment on the PR. Both need a live run and are the first gate of the #1214 trial; the unit tests above run first.

## Risks / Trade-offs

- A repair that satisfies CI by changing what the test asserts. The fence and the no-weakening check catch the mechanical forms; the cross-family review of the whole diff is the backstop for the rest. This is the main reason review is mandatory per head.
- Log parsing is brittle. It fails closed (`unattributable`), which costs a repair, never safety.
- A repair run spends model quota. The bound is 2 attempts per delivery, inside the existing route budget, with `budget_exhausted` as a stop.
- Two actors on one PR (loop and pr-watch). Handled by the active-state rule in Decision 14, and tested.
- Comment noise. Bounded by construction: one loop comment per delivery, one pr-watch comment per PR plus one issue comment per blocked head; all edited in place.
- A loop-written or watcher-written comment is untrusted input on the next read. Neither reads its own comments back as instructions; the markers are used only to find the comment to edit.
- Removing the Linear path loses a notification channel for operators who relied on it. It never worked from the CLI (`linear=None`), the digest file is unchanged, and the one-release deprecation covers scripts.

## Security / trust implications

- CI logs, check names, PR titles and PR bodies are untrusted. Logs are redacted, sanitised, fenced and capped before any model sees them, and are never copied raw into a comment. A `secret_class` failure names the job and conclusion only and is a stop.
- The repair is a model run whose output is untrusted code. It runs in a clean worktree at the failing head, with no network beyond the routed model call, and nothing leaves it except a diff that has passed the deterministic fence, local reproduction, the lint gates, the pre-push gate and a cross-family review of the exact head.
- No shell interpolation: every `gh` and `git` call takes an argument list. No token is read, printed or stored by this code.
- The loop never has merge, approve, close, label, request-review or `--admin` authority, and a static test enforces it. The watcher's only added write is a comment that carries its own marker; it cannot edit anyone else's comment.
- Comments are built from escaped fields: no `@mention`, no closing keyword, issue references only as `Refs #N`. The markers are used to find a comment to edit, and neither the loop nor the watcher reads a comment back as an instruction.
- Admission is fail-closed: with no operator policy rule for `ci.repair`, the loop does not run.

## Routing / context / memory implications

Each attempt makes one routed repair call, with the existing selector and budget, plus one cross-family review call (decision 8). Nothing else in the loop calls a model. Repair context is the fenced log excerpt and touched files only. It reads no Hindsight or memory, and writes none.

## Migration / rollback

Additive. `--ci-repair-attempts 0` restores today's behaviour exactly (a `ci_red` stop). Removing the call in `deliver_service.py` removes the loop. Existing runs, records and receipts are unaffected. `delivery.json` gains optional fields only.

## ADR impact

Implements ADR-052 decision 4 and applies decisions 3, 6 and 7 to each fix push. No ADR text changes. Implements ADR-052 decision 11 (pr-watch reports to GitHub, Linear removed). It does not enable merge authority; that stays with the merge amendment tracked in #1436.

The bod358 pr-watcher change is not archived, so its requirement "Watcher capability excludes mutations" is narrowed here by a new spec (`pr-watch-github`) rather than a MODIFIED delta: the watcher still cannot merge, approve, close, label or push, and gains one marker-bound comment write. Archiving must carry both.

## Decisions needing the operator

Each has a recommended default; the specs and tasks are written to the recommendation. Decision 1 is already made by the operator; the attempt bound of two and the exclusion of every fixer family are fixed, not open.

1. **Exit code on a stop. Decided:** exit 5 (`EXIT_CI_STOPPED`) when the loop ran and stopped. Recorded here so the build does not reopen it.
2. **Fix scope.** Recommended: edits only to files the story touched, plus new files under `tests/` matching a failing test module. Stricter: no new files. Looser: any file outside the protected paths. The looser option invites the repair to "fix" an unrelated area.
3. **Policy action.** The loop admits each attempt through `admit_action` with a new action `ci.repair`. `evaluate_action` already denies an action no rule authorizes (`no_rule_authorizes_action`), so until the operator adds a rule to `verdict/operator_policy/v1/rules.json` (and the manifest digest) the loop fails closed with `policy_denied`. That file is operator-owned, so the build PR proposes the rule and the operator must approve it. Approve adding it, scoped to `ci.repair` only?
4. **Flaky registry.** Recommended: `config/known_flaky_checks.json`, a protected path, seeded with #1475 only, edited by the operator in its own PR. Without an entry, a flake is just a failure; the local reproduction check (Decision 11) then sends it to one rerun and `not_reproducible`, with no model spend.
5. **pr-watch to GitHub (second half of #1272).** This change now includes it (Decision 14), because #1272 and ADR-052 decision 11 name it in this story and the draft split left #1272 unclosable. This makes the build larger than the loop alone. Open points: (a) report on the PR and, for `blocked` only, on the issue: approve? Alternative: PR only. (b) keep `--linear-team` as a deprecated no-op for one release (recommended) or remove it now. (c) discard stored Linear `pending_events` on load (recommended) rather than try to send them.
6. **Autofix head re-entry (Decision 9).** Recommended: ship with adoption **off**, so every moved head stops with `head_moved`, and open a separate operator-owned story that makes the `lint` job emit a check run naming the SHA it pushed. Only then does a follow-up enable adoption. Alternative: do nothing more, and accept that the first autofix commit ends the loop.
7. **Evidence comment on READY.** Recommended: when the loop spent at least one fix or rerun, the single comment is edited to say what was done, so the operator can see why the PR changed after review. Alternative: comment on a stop only.
8. **Compare-and-set on push (Decision 7). Proposed conditions:** `--force-with-lease=refs/heads/<branch>:<C>`, valid only for a proven direct child of the current head, with vgate unchanged, never on an absent branch, and a refused lease reconciled as `branch_missing` (deleted) or `branch_moved` (changed extant tip). The expected-old lease, including a race in the middle of the hook, was verified locally by the controller; the build repeats it in task 5.1. If policy or a host prohibits every `--force*` option the loop stops with `push_cas_unavailable`; a plain push is not accepted.
