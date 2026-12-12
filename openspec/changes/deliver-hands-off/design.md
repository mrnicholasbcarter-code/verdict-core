# Design: Hands-off delivery

## Context

`verdict deliver` pushes the run's integration commit through the pre-push gate (`vgate`), opens a draft PR, runs the ready gate and writes `delivery.json`. Today it pushes from the caller's directory and refuses unless that directory is at the integration commit and clean (`_check_worktree`, `worktree_not_at_integration_commit`). The CLI builds the request without `repo_dir`, so "the directory" is whatever the shell is in, and the reviewer is built with `repo=Path.cwd()`.

This change is design only. It amends `story-delivery`, whose base requirements are still in the unarchived change `verdict-deliver`; archive that first (rehearsed in a scratch copy: both archive and `--strict` validation pass in that order). Facts below were read on `origin/main` `f23db8cb`; the delivery files are identical to `1d805ef7`, where the measurements were taken.

## Goals / Non-Goals

Goals: delivery needs no prepared checkout; the caller's checkout is never touched; an interrupted delivery cleans up; a retry after a crash ends in a named, correct status; `gh` always targets the repository the push targets.

Non-Goals: seeding the worktree with caches or a virtualenv; changing the pre-push gate; changing the ready gate's rules; GitHub hosts other than github.com; re-running review or CI on adoption.

## Measured: the push gate in a fresh worktree

Method. `git -C /home/nick/dev/verdict-core worktree add --detach /tmp/vgate-measure-deliver-2286775 origin/main` (`1d805ef7`, 140 MB, no `.venv`, no caches). `vgate` was run there the way the hook runs it: `/home/nick/bin/vgate --hook origin <url>` with the pre-push stdin line `refs/heads/verdict/measure <sha> refs/heads/verdict/measure <base>`. The URL was a dummy and the hook mode only reads stdin, so nothing was pushed (confirmed: no `verdict/measure*` branch locally or on origin). The worktree was removed afterwards. The machine was loaded the whole time (load average about 30 on 8 cores), so absolute times are pessimistic and the warm run is noisy.

| Run | Pushed range | Result | Wall |
| --- | --- | --- | --- |
| Cold: no venv, no caches | `origin/main` against an empty base, 0 changed files | pass | 650.3 s |
| Warm: same worktree, caches now present | same | pass | 368.7 s |
| Warm, realistic diff | `origin/main~10..origin/main`, 75 files, 138 targeted tests | **fail** | 2405.5 s |

Per step, cold then warm (seconds): ruff-check 1.6 / 0.2, ruff-format 1.7 / 0.3, mypy-strict 90.9 / 2.5, doc-links 1.6 / 1.0, contract-schema 7.3 / 4.2, proof-matrix 0.2 / 0.1, test-collection 235.3 / 51.9, bandit 87.8 / 45.9, lint-gates 193.3 / 177.5, cross-cutting (3 tests) 25.4 / 79.3. The warm cross-cutting step was slower than cold; that is load noise, not a cache effect.

What it needed.
- **No virtualenv.** `vgate` takes its tools from the main checkout's `.venv` (the parent of `git rev-parse --git-common-dir`) and sets `PYTHONPATH` to the worktree, so the code under test is the worktree's. The cold run passed with no `.venv` in the worktree. `uv sync` is therefore not a prerequisite. For reference, `uv sync --frozen` in that worktree took 9.8 s (8.27 s to build the project, 0.55 s to install 15 packages, 19 MB, CPython 3.14.10 where the gate used the main checkout's 3.13). The third run happened after that sync; it does not change the result.
- **Caches are the whole cold penalty.** mypy (91 s against 2.5 s) and collection (235 s against 52 s) account for most of the 280 s cold-over-warm gap. Bandit also halves. This is time, not correctness: the cold run passes.
- **Gate time scales with the pushed diff, not with the worktree.** The ten-commit range spent 2055 s in the test step alone. It failed on one wall-clock assertion, `tests/test_orch_runtime.py::test_slow_selector_reaches_full_concurrency_fast` (`expected ~1s total, took 2.09s`), with 5436 other tests passing. Under load 30 that is a timing flake, not a worktree defect, and it was not rerun on a quiet machine, so it is not attributed to anything.
- **Worktree overhead itself is small:** `git worktree add` 1.4 s, `remove` 1.4 s.

Consequences. Delivery needs no environment setup, so the design builds none. A first delivery pays the cold cost (about 11 minutes here, under load), a delivery after a long-lived worktree would not; delivery worktrees are short-lived, so every delivery is cold. The default push timeout is 1800 s (`DEFAULT_PUSH_TIMEOUT_S`). A normal single-issue push (a handful of files) fits; a push whose base is a stale `origin/main` can approach it, and the 2405 s run would have been killed. Decision D4 keeps 1800 s and adds a post-merge check to re-time it on a quiet machine.

## Decisions

### D1. The worktree lives under the Verdict home, per run

Path `<verdict home>/deliver/<run id>/worktree` (`verdict.paths.verdict_home()`), with a lock file `<verdict home>/deliver/<run id>.lock`.

- Outside every checkout, so it cannot appear as untracked content in the caller's tree and cannot collide with the caller's `.worktrees/`.
- Deterministic, so a crashed delivery's worktree can be found by path and swept; a `mkdtemp` name could not be tied back to a run.
- The run directory (`<repo>/.verdict/runs/<id>/`) was rejected: it sits inside the caller's repository, it is git-excluded but still part of the tree the operator is editing, and it would need the repo to be writable and not on a read-only checkout.

The repository comes from `git rev-parse --git-common-dir` of the working directory, as `vgate` does, so delivering from inside any worktree of the repository works. The worktree is made with `git worktree add --detach <path> <integration commit>`. The shared pre-push hook lives in the common `.git/hooks` and `exec`s `vgate --hook`, so the new worktree gets the gate with no setup. After creation delivery re-checks HEAD and a clean tree with the existing `check_worktree_at_commit`, as defence in depth.

### D2. Cleanup on every exit, and an honest limit

Lifetime. The worktree exists only while the push runs. It is removed before the ready gate and the CI wait (up to the CI deadline) begin, so waiting never pins a worktree.

Mechanism. A context manager owns creation and removal: `git worktree remove --force <path>` then `git worktree prune`, in a `finally`.

| Exit | What happens |
| --- | --- |
| Success, gate rejection, `branch_exists`, any failure | `finally` removes it |
| Push timeout (1800 s) | `run_command` already ends the push's process group (SIGTERM, 5 s grace, SIGKILL) and returns; `finally` removes it |
| `KeyboardInterrupt` | `run_command` ends the process group on `BaseException` and re-raises; `finally` removes it |
| `SIGTERM` | Delivery installs a handler (main thread only, restored afterwards) that raises `KeyboardInterrupt`, so it takes the row above |
| `SIGKILL`, OOM kill, power loss | Nothing can run. The worktree and git's registration of it persist |

Recovery for the last row. At the start of every delivery, before creating its own worktree, delivery lists `<verdict home>/deliver/*.lock`. For each lock it can take with a non-blocking exclusive `flock`, the owner is dead (the kernel releases the lock on process death), so it removes that run's worktree directory and runs `git worktree prune`. A lock that is held is a live delivery and is left alone. The same lock makes a second delivery of one run end with `delivery_in_progress`.

The limit, stated plainly: after `SIGKILL` the orphan stays until the next `verdict deliver` of any run in that Verdict home, and until then `git worktree list` in the repository shows it. It costs disk (about 140 MB) and nothing else. The alternative of a background reaper was rejected as more machinery than the problem justifies.

### D3. An explicit directory keeps the refusal

The refusal stays for an explicit directory, because there the operator has said "push from exactly here", and the pre-push gate tests that checkout. Silently pushing a different commit from it would test something else. So:

- New CLI option `--push-from DIR` (today the CLI has no directory option; `repo_dir` exists only as a library parameter). With it, no worktree is created, `worktree_not_at_integration_commit` applies unchanged, and the lock and sweep still run.
- Without it (the default), delivery creates its own worktree. The caller's directory is used only to find the repository.
- Library callers passing `DeliverRunRequest.repo_dir` keep today's meaning ("push from exactly this directory"), so no existing caller changes behavior.

The reviewer is the other reader of the caller's directory. `review.py` stats files under `repo` and gives it to the review runner, and the CLI passes `Path.cwd()`. A caller checkout at another commit would mislead the reviewer, so the review gets its own short-lived worktree of the integration commit, created lazily only when a review actually runs and removed when it returns. This reuses the same context manager.

### D4. Gate time and the timeout

Measurements are above. Keep `DEFAULT_PUSH_TIMEOUT_S` at 1800 s and keep `--push-timeout`. Raising it on one loaded measurement would hide a real problem (a stale `origin/main` makes the gate test far more than the change). The post-merge task re-times a real delivery on a quiet machine and raises the default only if the data says so. No cache seeding or venv is added: the gate passes cold.

### D5. Identity before the ready gate; adoption on retry (#1367 finding 1)

Finding 1 is real on main: `deliver_run` runs `run_pr_ready_gate` and only then builds the `DeliveryRecord` and calls `write_delivery_record`. A crash or `record_write_failed` after `gh pr ready` leaves a ready PR with no record, and the retry's `find_open_pr` ends with `pr_not_draft`.

The issue asks to write the record (ready false) before the gate and update it after. This design deviates in one respect: the pending identity goes in a new file, `delivery-pending.json`, not in `delivery.json`.

Why. `write_delivery_record` writes `delivery.sha256` first and `delivery.json` second, and the reader treats a mismatch as `delivery_record_invalid`. Updating `delivery.json` in place therefore has a window where a crash between the two writes of the update leaves a record that no longer matches its digest, and today `delivery.json` exists only when delivery is final. A separate single-file atomic write has no such window, and "`delivery.json` exists" keeps meaning "delivery is final". The cost is one more file. When both exist, `delivery.json` wins; the pending file is removed best-effort after the final write.

Flow. publish succeeds -> write `delivery-pending.json` (run id, issue, PR URL, branch, base, integration commit, receipt and events digests, repository, `ready` false, reason `ready_gate_pending`) -> ready gate -> write `delivery.json` -> remove pending. A failed pending write ends with `record_write_failed` before the gate; the PR is still a draft.

Resume (pending valid, no `delivery.json`): no worktree, no push, no create. Read the PR with `gh pr view <url> --repo R --json state,isDraft,headRefOid,headRefName,baseRefName`. Not open -> `pr_not_open`. Head is not the integration commit -> `head_moved`. Draft -> run the gate and finish normally. Ready -> adoption.

Adoption (`adopted_ready`, successful). All of: PR open; `headRefOid` equals the integration commit; `headRefName` equals the run's branch and `baseRefName` the run's base; and either the valid pending record names this PR URL, or the PR body carries this run's `<!-- verdict-create:<token> -->` marker (the token is in `pr-create.intent`). The marker alone covers a run whose pending write never happened but whose create did. Adoption writes the final record with `ready` true and reason `adopted_ready`, leaves review and CI fields empty (they were not collected on this attempt, and the record must not claim otherwise), does not re-run the gate, and does not touch the PR. A ready PR without proof stays `pr_not_draft`, so a stranger's ready PR on the branch is never claimed.

Trust note: the marker is correlation data, not authorization (as in `delivery-create-intent`). Adoption weakens nothing the gate guaranteed, because the PR is only adopted at the exact integration commit, and head and branch are checked.

### D6. `gh` names the repository (#1367 finding 3)

Still real on main: a search of `deliver*.py` and `ready_gate.py` for `--repo`, `-R` and `GH_REPO` finds none. `gh` ranks remotes `upstream` above `github` above `origin` (cli/cli `context/remote.go`), and no default is set here (`gh repo set-default --view` reports none). In a fork checkout the push goes to `origin` while `gh pr list|create|view|ready` and `gh api repos/{owner}/{repo}/...` resolve against `upstream`.

Design. Resolve once: `git remote get-url origin`, parse `git@github.com:O/R(.git)` and `https://github.com/O/R(.git)` to `O/R`. The existing `_GITHUB_REMOTE` in `verdict/doctor_diagnostics.py` already does this for github.com; promote it to a shared helper rather than write a second parser. Origin missing or not github.com ends with `origin_unresolved` before any push or `gh` call. Then:

- `gh pr list`, `gh pr create`, `gh pr view`, `gh pr ready`, `gh issue view`: add `--repo O/R`.
- `gh api`: replace the `{owner}/{repo}` placeholders with the literal `repos/O/R/...`.
- `gh --version` and `gh auth status` are not repository calls and are unchanged.

Head and base are both in origin's repository, so the PR is never cross-repository and the fork-qualified `owner:branch` head is never needed. The repository is recorded in both records; a record naming another repository than origin now resolves to is `delivery_record_mismatch`.

### D7. #1367 finding 2 is fixed

No design needed. `ready_gate.py:296` returns `REVIEW_FAILED` ("cross-family review named no reviewer route") when `result.route_id.strip()` is empty, before the family check (commit `5933e807`, #1373). `tests/test_deliver_ready_gate.py::test_passing_review_without_a_reviewer_route_stops_with_review_failed` covers `""` and `"   "`; `-k route` gave 6 passed on this head. The checkbox in #1367 is ticked and the evidence is in a comment there. The base requirement already says a review naming no route is refused, and this change restates it unchanged.

## Risks / Trade-offs

- Cold gate time on every delivery (D4). Accepted; measured and re-checked post-merge.
- `SIGKILL` leaves an orphan until the next delivery (D2). Accepted; disk only.
- A second state file (D5). Accepted to avoid a record whose digest can disagree with it.
- Adoption can mark a run delivered without this attempt having collected review or CI. The record says so (empty fields, reason `adopted_ready`), and the evidence for the PR is the earlier attempt that marked it ready.
- Worktree creation fails on a repository with no write access to the Verdict home. Delivery then ends with a failure and pushes nothing; `--push-from` remains.

## Security / Trust Implications

Delivery still never merges, approves or closes, and still never sets `VERDICT_PREPUSH_SKIP`. The worktree is created from the verified integration commit, so what the gate tests is exactly what is pushed (stronger than today, where it tests whatever the caller had). `--repo` removes a way for a push and its PR to land in different repositories.

## Routing / Context / Memory Implications

None. No model selection, context or provider policy changes. The only new run-directory file is `delivery-pending.json`.

## Migration / Rollback

No migration. Runs delivered before this change have a `delivery.json` and no pending file and behave as before. A run interrupted mid-gate with an older binary has no pending record, so a ready PR from it is adopted only through the `verdict-create` marker. Rolling back leaves a possible stray `delivery-pending.json` and `<verdict home>/deliver/` directory, both harmless.

## ADR impact

Implements ADR-052 decision 3 (push through vgate, draft PR, ready only when green and cross-family reviewed) and decision 6 (the existing `gh` login) more strictly: the gate now tests exactly the pushed commit, and `gh` targets the repository the push targets. No ADR changes. The ADR is silent on where delivery pushes from, so D1 to D3 add detail without contradicting a decision.

## Open Questions

- Does the 1800 s default hold on a quiet machine (post-merge task)?
- Should a later change let the operator set the worktree root for machines where the Verdict home is on a small disk? Not needed now.
