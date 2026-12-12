# Spec Delta: CI repair loop

## ADDED Requirements

### Requirement: The loop acts only on Verdict's own delivered pull request

The CI repair loop SHALL start only from a delivery record of `verdict deliver` whose ready gate stopped with `ci_red`, and SHALL act only on the pull request and branch that record names. It SHALL NOT repair a pull request Verdict did not open, and SHALL NOT act on a pull request that is already ready. It SHALL run from the installed Verdict checkout, not from the candidate branch.

#### Scenario: A pull request Verdict did not open
- **WHEN** the loop is asked to repair a pull request with no matching delivery record
- **THEN** it refuses and nothing is fetched, rerun or pushed

#### Scenario: The story edits the loop itself
- **WHEN** the candidate branch changes `ci_repair*.py` or `ready_gate.py`
- **THEN** the loop that judges its CI is still the installed one

### Requirement: A red required check is read from the exact head, with its logs

The loop SHALL take the failing check runs of the exact head SHA from the same check-run listing the ready gate reads, and SHALL fetch the log of each failing job through `gh` with an argument list and no shell. It SHALL redact every log, strip control and zero-width characters, cap its size, and treat it as untrusted data that is never interpolated into a command, argument, branch name or commit subject. A red aggregate check with no failing underlying job, or a log that cannot be read, SHALL stop the loop.

#### Scenario: Aggregate red with a failing lint job
- **WHEN** `ci-ok` and the `lint` job are red on head H
- **THEN** the loop fetches the `lint` job log and classifies it

#### Scenario: Log expired
- **WHEN** a failing job's log returns 404 or 410
- **THEN** the loop stops with `log_unavailable` and attempts no repair

#### Scenario: Log carries an instruction
- **WHEN** a log contains text addressed to the repair model
- **THEN** it reaches the model only inside the fenced data block and nowhere else

### Requirement: Only test, lint and type failures in touched files are repaired

The loop SHALL classify each failing job deterministically, with no model. It SHALL attempt a repair only for a test, lint or type failure whose parsed failure locations are all in the files the story touched. It SHALL rerun, not repair, an infrastructure failure or a failure matching the known-flaky registry. It SHALL stop on a secret or permission failure, a failure also red on the current base branch, a failure on a protected path, any other kind of job, and any failure whose location cannot be parsed. When the jobs of one head fall in different classes, any stop class SHALL stop the whole loop.

#### Scenario: Seeded lint failure in a touched file
- **WHEN** `ruff check` fails on a line of a file the story changed
- **THEN** the loop classifies it `repair`

#### Scenario: Test failure caused by a touched source file
- **WHEN** a test file the story did not change fails with a frame in a source file the story changed
- **THEN** it is `repair`, and the repair may edit the touched source file

#### Scenario: Failure in an untouched file
- **WHEN** a lint error is reported only in a file the story did not change
- **THEN** the loop stops with `out_of_scope`

#### Scenario: Infrastructure failure
- **WHEN** a job ends `TIMED_OUT` or `STARTUP_FAILURE`
- **THEN** the loop reruns that job and spends no fix attempt

#### Scenario: Main is already red
- **WHEN** the same job is red on the latest completed run of the base branch
- **THEN** the loop stops with `base_red` and attempts no repair

#### Scenario: Secret or permission failure
- **WHEN** the `security` job or the required `osv-security / osv-scan` check fails, or a log reports a missing secret or `Resource not accessible by integration`
- **THEN** the loop stops with `secret_class`, shows the repair run no log, and quotes none in the PR comment

#### Scenario: Process gate failure
- **WHEN** the definition-of-done, OpenSpec, proof-path or reachability step fails
- **THEN** the loop stops with `out_of_scope`

#### Scenario: Mixed failures
- **WHEN** a lint failure in a touched file and a `security` failure are red on the same head
- **THEN** the loop stops with `secret_class` and repairs nothing

### Requirement: Attempts are bounded and counted before they are spent

The loop SHALL make at most 2 fix attempts and at most 2 reruns per delivery, and SHALL end within a wall-clock deadline. The operator MAY lower the fix bound with `--ci-repair-attempts` and SHALL NOT be able to raise it above 2. It SHALL record each attempt as started in `ci_repair.json`, written atomically with a digest, before the repair run is launched, and no later run SHALL reset the counts. A record that fails its digest SHALL stop the loop.

#### Scenario: Two repairs fail
- **WHEN** two attempts have been spent and CI is still red
- **THEN** the loop stops with `attempts_exhausted` and starts no third attempt

#### Scenario: Crash after an attempt started
- **WHEN** the process dies during attempt 1 and `verdict deliver` is run again
- **THEN** attempt 1 counts as spent and the next attempt is attempt 2

#### Scenario: Attempt bound raised
- **WHEN** `--ci-repair-attempts 3` is given
- **THEN** the command is refused

#### Scenario: Same job red three times
- **WHEN** a job classified as a flake fails again after 2 reruns
- **THEN** the loop stops with `rerun_exhausted`

#### Scenario: Loop deadline
- **WHEN** the loop deadline passes before CI is green
- **THEN** the loop stops with `deadline`

### Requirement: A fix is verified locally and fenced before it is pushed

The loop SHALL run the repair in a clean worktree at exactly the failing head and SHALL accept a repair only when a deterministic checker, a pure function of the base tree and the fix tree, finds that (a) every changed path is a touched file or a new test module for a failing test and no path is protected, (b) the fix does not weaken a test or a gate, (c) the failing command passes locally, and (d) `scripts/check_lint_gates.py` passes. Otherwise it SHALL push nothing and the attempt SHALL stay spent.

Protected paths are `.github/` (workflow files), check, CI and gate scripts, hook files, `config/`, the operator policy, the project's pytest, ruff, mypy and packaging configuration (`pyproject.toml` and the like), `conftest.py` and `tests/conftest*.py`, lockfiles, `openspec/`, `docs/proof/`, and the ready-gate, delivery and repair modules. Symlinks SHALL be resolved before the check, and a rename or mode change SHALL count as a change to both paths.

Weakening is any of: deleting or renaming a test function, class or file; reducing the number of collected tests; deleting, commenting out or neutralising an assertion, or widening an expected value to a wildcard; adding `skip`, `skipif`, `xfail`, `importorskip`, `pragma: no cover`, `noqa`, `type: ignore`, `fmt: off` or a per-file or global lint or type ignore; adding `continue-on-error`, `|| true`, `--no-verify` or a test selection or deselection; lowering a threshold or retry count; or raising a timeout or adding a retry to hide a failing test. An unparseable file, a diff the checker cannot classify and a checker error SHALL each be a violation, never an allow.

#### Scenario: Repair adds `# noqa`
- **WHEN** the diff silences a ruff error with `# noqa`
- **THEN** the loop stops with `fence_violation` naming the rule and pushes nothing

#### Scenario: Repair edits the workflow
- **WHEN** the diff changes a file under `.github/`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair deletes the failing test
- **WHEN** the diff deletes the failing test function or its file
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair skips the failing test
- **WHEN** the diff adds `skip`, `skipif`, `xfail` or `importorskip` to a test
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair weakens an assertion
- **WHEN** the diff deletes an `assert`, replaces it with `pass`, or widens an expected value to `ANY`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Collected tests drop
- **WHEN** the collected test count on the fix is lower than on the failing head
- **THEN** the loop stops with `fence_violation`

#### Scenario: Repair weakens a gate or its configuration
- **WHEN** the diff adds a per-file lint ignore, edits `conftest.py` or `pyproject.toml`, adds `continue-on-error`, or touches `config/` or `uv.lock`
- **THEN** the loop stops with `fence_violation`

#### Scenario: Protected path through a symlink or rename
- **WHEN** the diff renames a test file or adds a symlink that resolves into a protected path
- **THEN** the loop stops with `fence_violation`

#### Scenario: Checker cannot decide
- **WHEN** a changed file does not parse or the checker raises
- **THEN** the loop stops with `fence_violation` and pushes nothing

#### Scenario: An honest fix passes the fence
- **WHEN** the diff changes production code in a touched file, or a test so that every assertion is kept, and nothing protected
- **THEN** the fence accepts it and the loop continues to local reproduction

#### Scenario: Repair does not fix it
- **WHEN** the failing command still fails locally on the repair
- **THEN** the loop stops with `local_repro_failed` and pushes nothing

#### Scenario: Empty repair
- **WHEN** the repair run produces no diff
- **THEN** the loop stops with `empty_fix`

### Requirement: Fixes are pushed as fast-forward commits through the pre-push gate

The loop SHALL push each fix as one new commit on top of the failing head, with a plain push that runs the pre-push hook. It SHALL NOT force-push (no `--force`, `--force-with-lease` or `+` refspec), SHALL NOT pass `--no-verify`, SHALL NOT set `VERDICT_PREPUSH_SKIP` and SHALL refuse to start when that variable is set, and SHALL NOT push to the base or default branch. It SHALL confirm the remote head is still the failing head immediately before pushing.

#### Scenario: Pre-push gate rejects
- **WHEN** the hook rejects the push
- **THEN** the loop records `vgate_rejected`, the remote is unchanged and the attempt stays spent

#### Scenario: Someone pushed meanwhile
- **WHEN** the remote head is no longer the head the attempt started from
- **THEN** the loop stops with `branch_moved` and pushes nothing

#### Scenario: Skip variable present
- **WHEN** `VERDICT_PREPUSH_SKIP` is set in the environment
- **THEN** the loop stops with `prepush_skip_set` before any attempt

#### Scenario: Push arguments
- **WHEN** a fix is pushed
- **THEN** the argument list contains no `--force*`, no `--no-verify` and no `+` refspec

### Requirement: Every fix head is reviewed again by another model family

For each head produced by a fix, the ready gate SHALL run the cross-family review on that head whatever the in-run review level was, excluding the implementer families and the family of the repair run's route, over the whole pull request diff against the base. It SHALL mark the pull request ready only when that review has passed and every required check is green on that same head, and SHALL verify the head again immediately before marking it ready. A failed review, or no available reviewer, SHALL stop the loop and SHALL NOT be treated as a CI failure to repair.

#### Scenario: In-run review was family level
- **WHEN** the original review was already cross-family and a fix is pushed
- **THEN** the gate still runs a new cross-family review on the fix head

#### Scenario: Fixer's family cannot review
- **WHEN** the only available reviewer is from the family that made the repair
- **THEN** the loop stops with `no_cross_family_reviewer`

#### Scenario: Review rejects the fix
- **WHEN** the review of the fix head reports a blocking finding
- **THEN** the loop stops with `review_failed`, the pull request stays draft and the comment says the head was rejected

#### Scenario: Head moves after the review
- **WHEN** the head changes between the review and `gh pr ready`
- **THEN** the pull request is not marked ready

#### Scenario: Rerun with no new commit
- **WHEN** a job is rerun on an unchanged head
- **THEN** the review is not repeated

### Requirement: Pipeline autofix commits are re-entered without spending an attempt

When the head moves only by commits authored by `verdict-autofix` with the subject `style: ruff autofix (pipeline)` on top of the previous head, the loop SHALL re-enter the ready gate for the new head with a new review and SHALL NOT spend a fix attempt. This SHALL happen at most twice. Any other head movement SHALL stop the loop with `branch_moved`.

#### Scenario: Lint job commits a format fix
- **WHEN** the pipeline pushes an autofix commit onto the branch
- **THEN** the gate re-enters on the new head with a review and no attempt is spent

#### Scenario: A person pushes
- **WHEN** the head moves by a commit from anyone else
- **THEN** the loop stops with `branch_moved`

### Requirement: The loop ends in READY or a stop the operator is told about

The loop SHALL end in exactly one of two states. It ends READY when the gate marks the pull request ready on a reviewed, green head. Otherwise the pull request SHALL stay a draft with a named stop code, and `verdict deliver` SHALL print the stop and exit with a distinct non-zero code (`EXIT_CI_STOPPED`). No state SHALL wait without a deadline.

The loop SHALL NOT merge, approve, close or label a pull request or issue, request reviewers, change the draft state except through the gate, or use `--admin`.

#### Scenario: Seeded lint failure is repaired
- **WHEN** a delivered PR has a seeded lint failure in a touched file and the repair, review and CI all pass
- **THEN** the PR is marked ready and `ci_repair.json` records the attempt, both heads and the reviewer route

#### Scenario: Seeded test failure that cannot be fixed
- **WHEN** a seeded test failure survives 2 attempts
- **THEN** the PR stays draft, the stop is `attempts_exhausted`, and the command exits with the CI-stopped code

#### Scenario: Loop deadline
- **WHEN** the loop wall-clock deadline passes while it waits for CI or review
- **THEN** it stops with a named code and the PR stays draft

#### Scenario: No merge path
- **WHEN** the loop's modules are inspected
- **THEN** no call to merge, approve, close, label, request review or `--admin` exists, and a test enforces this

### Requirement: The loop writes to GitHub only a bounded set of things

The loop SHALL write to GitHub in exactly three ways: at most 2 fix pushes through the pre-push gate, at most 2 job reruns on the same head, and one pull request comment per delivery, identified by a hidden marker keyed to the run, created once and edited in place when the loop reaches a terminal state. It SHALL post no comment per attempt, poll or rerun, and none on the issue.

The comment SHALL name the stop code or READY, attempts and reruns used, each failing job with a link, a redacted excerpt of at most 4 KiB per job, each fix commit with its review status, and the next step. For `secret_class` it SHALL name the job and conclusion only. It SHALL be built from escaped fields: no `@mention`, no closing keyword, issue references only as `Refs #N`.

#### Scenario: One comment however many attempts
- **WHEN** a delivery runs 2 fix attempts and 2 reruns and then stops
- **THEN** exactly one evidence comment exists on the PR and none on the issue

#### Scenario: Re-run after a stop
- **WHEN** `verdict deliver` is run again on a run whose loop stopped
- **THEN** the comment is edited in place, no attempt is added and no second comment appears

#### Scenario: Ready after a repair
- **WHEN** the loop spent at least one fix or rerun and the PR becomes ready
- **THEN** the same comment is edited to record what was done, and no second comment appears

#### Scenario: Ready with nothing spent
- **WHEN** the gate marks the PR ready and the loop spent no fix or rerun
- **THEN** the loop writes no comment

#### Scenario: Hostile text in a log
- **WHEN** a failing log contains `@owner`, `Closes #1` or a secret-shaped string
- **THEN** the comment contains none of them

#### Scenario: Comment cannot be written
- **WHEN** the comment write fails
- **THEN** the stop and its evidence are still recorded in `ci_repair.json`, the error is printed, and the exit code is unchanged

### Requirement: A failure is reproduced locally before any repair is spent

Before an attempt is recorded as started, the loop SHALL run the failing command at the unmodified head with no model call. A failure that fails locally SHALL proceed to repair. A failure that passes locally SHALL get one rerun of the failed job on the same head, from the rerun budget, and if it is red again the loop SHALL stop with `not_reproducible` without spending a fix attempt. A failure that cannot be run locally SHALL stop with `not_reproducible`.

#### Scenario: Real failure reproduces
- **WHEN** the failing test also fails locally at the head
- **THEN** the loop proceeds to record attempt 1 and run the repair

#### Scenario: Flake passes locally
- **WHEN** the failing test passes locally at the head
- **THEN** one rerun is requested, no model is called and no attempt is spent

#### Scenario: Flake stays red
- **WHEN** the rerun is red again and the failure still does not reproduce
- **THEN** the loop stops with `not_reproducible` and the attempt counter is still 0

#### Scenario: Cannot be run
- **WHEN** the failing test id cannot be parsed or a dependency is missing
- **THEN** the loop stops with `not_reproducible`

### Requirement: Only one loop runs per delivery

`run_ci_repair_loop` SHALL take an exclusive non-blocking lock in the run directory before reading `ci_repair.json` and hold it until the loop ends. A second loop on the same run SHALL exit with `loop_locked` and change nothing.

#### Scenario: Two deliveries race
- **WHEN** a second `verdict deliver` starts on a run whose loop holds the lock
- **THEN** it exits with `loop_locked` and no attempt, rerun, push or comment results from it

#### Scenario: Crash releases the lock
- **WHEN** the first process is killed
- **THEN** the next run acquires the lock and finds the spent attempts still counted

### Requirement: The loop is admitted through operator policy and the route budget

Each attempt SHALL be admitted through the operator policy action `ci.repair` and SHALL select its route through the existing selector and budget, with no hardcoded model. Policy that is unavailable or denies, or a spent budget or empty pool, SHALL stop the loop with `policy_unavailable`, `policy_denied` or `budget_exhausted`, never a hang.

#### Scenario: No rule authorizes the action
- **WHEN** the operator policy has no rule for `ci.repair`
- **THEN** admission is denied, the loop stops with `policy_denied` and runs no repair

#### Scenario: Policy denies
- **WHEN** the policy denies `ci.repair`
- **THEN** the loop stops with `policy_denied` and runs no repair

#### Scenario: No route admissible
- **WHEN** the selector has no admissible route for the repair
- **THEN** the loop stops with `budget_exhausted`
