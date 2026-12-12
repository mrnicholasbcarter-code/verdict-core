# Design: Hands-off delivery

## Context

`verdict deliver` pushes the run's integration commit through the pre-push gate (`vgate`), opens a draft PR, runs the ready gate and writes `delivery.json`. Today it pushes from the caller's directory and refuses unless that directory is at the integration commit and clean (`_check_worktree`, `worktree_not_at_integration_commit`). The CLI builds the request without `repo_dir`, so "the directory" is whatever the shell is in, and the reviewer is built with `repo=Path.cwd()`.

This change is design only. It amends `story-delivery`, whose base requirements are still in the unarchived change `verdict-deliver`; archive that first (rehearsed in a scratch copy: both archive and `--strict` validation pass in that order). Facts below were read on `origin/main` `f23db8cb`; the delivery files are identical to `1d805ef7`, where the measurements were taken.

## Goals / Non-Goals

Goals: delivery needs no prepared checkout; the caller's checkout is never touched; an interrupted delivery cleans up; a retry after a crash ends in a named, correct status; `gh` always targets the repository the push targets.

Non-Goals: seeding the worktree with caches or a virtualenv; changing the pre-push gate; changing the ready gate's rules; GitHub hosts other than github.com; the durable run binding, stages and closeout (#1434, which delivery only reads); the repair record format (#1272); label operations. Also not goals: validating SSH transport configuration, credential-helper output or arbitrary child output that carries no URL or credential trigger (see D6 and Risks), and keeping the detail of a diagnostic that looks like a URL or a credential.

## Measured: the push gate in a fresh worktree

Method. `git worktree add --detach /tmp/<throwaway> origin/main` from the main checkout (`1d805ef7`, 140 MB, no `.venv`, no caches). `vgate` was run there the way the hook runs it: `vgate --hook origin <url>` (the operator-owned push gate) with the pre-push stdin line `refs/heads/verdict/measure <sha> refs/heads/verdict/measure <base>`. The URL was a dummy and the hook mode only reads stdin, so nothing was pushed (confirmed: no `verdict/measure*` branch locally or on origin). The worktree was removed afterwards. The machine was loaded the whole time (load average about 30 on 8 cores), so absolute times are pessimistic and the warm run is noisy.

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

### D1. An explicit repository, a trusted external home, and a verified run binding

Three separate questions, answered separately. #1502 (issue intake) guarantees it writes no file inside a checkout, and delivery keeps the same promise.

**Which repository.** The operator names it: `--repo DIR` (a git repository root), defaulting to the git top-level of the working directory, resolved once at the start and passed down as an explicit argument. It is never inferred from the run directory: a run directory need not be inside a git checkout (it can live anywhere `VERDICT_RUNS_DIR` points), and the receipt records no repository, so the run cannot name one. The earlier revision derived it from the run directory and is rejected for that reason.

**Where state lives.** A trusted Verdict home per repository, outside every checkout:

`<verdict_home()>/repos/<key>/deliver/`, where `verdict_home()` is `$VERDICT_HOME` or `$HOME/.verdict` (`verdict/paths.py`) and the key is `<owner>-<repo>-<12 hex>`. The 12 hex digits are the start of SHA-256 over the normalized repository identity `github.com/<owner>/<repo>` with owner and name ASCII-lowercased (the one comparison rule of D6), a trailing `.git` and any `www.` removed, so `git@github.com:Me/Proj.git` and `https://github.com/me/proj` give one key and two different repositories never share one (the slug is for people; the digits make it collision-safe, and a clash on the full name is impossible because the name is part of the hashed identity). Under it:

- `<run id>/<attempt id>/push/worktree`: the push worktree (a new attempt id per delivery, D2).
- `<run id>/<attempt id>/review/worktree`: the reviewer's worktree (D3).
- `<run id>.lock`: the run lock (D2).

The home is checked, not assumed: delivery resolves it and refuses with `home_inside_checkout` when it lies inside the repository root or any worktree of the repository (`git worktree list`), so a `VERDICT_HOME` pointed into a checkout cannot put state there. Nothing is written inside any checkout, which also removes the need for `.git/info/exclude`.

**Which run.** Before any push, PR or other mutation, delivery verifies the run's binding. Commit existence alone is not a binding: a fork or sibling repository shares history, so the integration commit can exist in a repository the run never belonged to. In the default (autonomous) mode delivery reads the trusted binding the story lifecycle (#1434) records and requires it to name this run id, this repository (the identity from the explicit root, D6), this issue, this content digest and this run's integration receipt. No binding, or an unreadable or malformed one, ends `run_binding_missing`; any differing field ends `run_repository_mismatch`. The commit-exists, recorded-repository and effective-destination checks stay as further `run_repository_mismatch` conditions, never as a substitute.

There is no autonomous downgrade: a missing binding never falls back to the commit check, and delivery never selects the manual mode itself. The existing manual route is preserved separately and explicitly as `--manual-unbound`, and it is narrow: it applies only when the binding store was read successfully and confirms that no binding exists for the run (a confirmed absence). An unreadable store, a malformed or unverifiable binding ends `run_binding_missing`, and a binding that names another run, repository, issue, content digest or receipt ends `run_repository_mismatch`, in manual mode exactly as in autonomous mode. Otherwise manual mode could be used to walk past a damaged or contradicting binding. What manual mode runs is the commit, recorded-repository and effective-destination checks only, and the record says `binding: manual_unbound` (autonomous: `binding: bound`) so the two are never confused afterwards. Launchers and controllers must not pass the flag.

Delivery consumes the binding through one small port, `read_run_binding(run id) -> RunBinding | None`, so this change builds and tests the verifier against a fake store and ships without #1434. Until #1434 supplies the real store, autonomous delivery fails closed with `run_binding_missing`, and the manual flag, which needs a confirmed-missing binding, is the only way to deliver; that is deliberate. The binding's storage, format and trust (who may write it) are #1434's and are not specified here.

**Shared resolver.** One module, owned by delivery, `resolve_repository(root: Path) -> RepositoryIdentity` returning the root, the `OWNER/REPO` identity and the key. It takes the root as an explicit argument, reads only git configuration, needs no run, no network and no current directory, and so is usable before any run exists (issue intake, #1502, calls it with the repository it is about to work in). The doctor and repair import it too.

The worktree is made with `git worktree add --detach <path> <integration commit>`. The shared pre-push hook lives in the common `.git/hooks` and `exec`s `vgate --hook`, so the new worktree gets the gate with no setup. After creation delivery re-checks HEAD and a clean tree with the existing `check_worktree_at_commit`, as defence in depth.

Delivery owns only `<home>/repos/<key>/deliver/`. Repair worktrees live under the repair capability's own directory, `<home>/repos/<key>/repair/` (#1272), and the sweep never lists, removes or prunes them (D8).

### D2. Cleanup on every exit; retain when quiescence is not proven

Lifetime. The worktree exists only while the push runs. It is removed before the ready gate and the CI wait begin, so waiting never pins a worktree.

Two facts shape this section, both checked on this machine with a scratch process.

1. After the parent was killed with `SIGKILL`, a lock inherited by the push stayed held until the push exited. That is useful: it vetoes a sweep while the push is alive.
2. It is not proof of quiescence. When the process the push started closed the inherited descriptor (the default for a child started with `close_fds=True`, and what a gate script can do) and kept running while `git push` itself exited, the lock read FREE with that process still alive. The pre-push gate can run for tens of minutes and starts many grandchildren. So a free lock, or an inherited descriptor, never means "nothing is using the worktree". An earlier revision of this design removed a worktree once its lock could be taken; that is withdrawn.

Rule. A worktree is removed only on positive evidence that nothing it started can still use it, and delivery has that evidence in exactly one situation: delivery itself is alive and ended the push. There it has (a) ended the push's process group and reaped it, so the group is empty, and (b) scanned `/proc` for any surviving process whose working directory, root or open file lies inside the worktree and found none. (b) is a veto and never proof: a process that has escaped the group and holds no file in the worktree is not seen, which is the residual risk; a holder that is seen, or a scan that cannot run, makes delivery retain the worktree instead. This covers success, failure, push timeout, `SIGINT` and `SIGTERM`.

After abnormal death of delivery (`SIGKILL`, OOM kill, power loss: any end that did not record the `closed` state) no evidence of whole-tree quiescence exists, so nothing is removed, however the lock reads and whatever a scan shows. The worktree and its git registration are retained for manual cleanup. This is the simplest safe fallback: the cost of a retained worktree is disk (about 140 MB) and a line of output, and the cost of removing one under a running gate is a destroyed gate. A later delivery of the repository lists every retained worktree (path, run id and `git worktree remove --force <path>`), does not remove or prune any, and uses a new path of its own. If cgroup-scoped execution later supplies whole-tree evidence, that is an amendment to this section, not something this change relies on.

Mechanism. A context manager owns creation and removal and runs only `git worktree remove --force <its own path>` (no `git worktree prune`: prune is repository-global and would also drop the registration of a prunable worktree delivery does not own, such as an operator's worktree on a removed disk or a repair worktree; `remove --force` on a path whose directory is already gone succeeds and drops only that registration, checked on a scratch repository).

Ownership. Delivery writes `<home>/repos/<key>/deliver/<run id>/<attempt id>/owner.json` (repository key, run id, attempt id, worktree path, creating pid and start time, state `push_running` then `closed` or `retained`) and the worktree lives beside it at `.../<attempt id>/push/worktree`. A new attempt id per delivery means a retained worktree never blocks or collides with a later one. Delivery acts only on records of this repository and only removes the worktree of its own current attempt.

| Exit | What happens |
| --- | --- |
| Success, gate rejection, `branch_exists`, any failure | `finally`: group ended and reaped, scan clean -> remove by own path, state `closed`; scan finds a holder or cannot run -> state `retained`, reported |
| Push timeout (1800 s) | `run_command` ends the group (SIGTERM, 5 s grace, SIGKILL), then as above |
| `KeyboardInterrupt` | `run_command` ends the group on `BaseException` and re-raises; then as above |
| `SIGTERM` | A handler (main thread only, restored afterwards) raises `KeyboardInterrupt`, so it takes the row above |
| `SIGKILL`, OOM kill, power loss | Nothing in delivery runs. State stays `push_running`; the worktree is retained and reported by the next delivery |

Fail closed. If delivery cannot take the lock, or cannot pass the descriptor to the push, it ends with `delivery_protection_unavailable` and the push does not start (the lock still gives mutual exclusion between deliveries of one run and the liveness veto above). A record that is missing, unreadable, inconclusive or for another repository leaves its worktree alone. The lock also makes a second delivery of one run end with `delivery_in_progress`.

The limit, stated plainly: after `SIGKILL` the worktree stays until an operator removes it. A background reaper was rejected as more machinery than the problem justifies, and an automatic one is exactly the thing that cannot be made safe without whole-tree evidence.

### D3. An explicit directory keeps the refusal

The refusal stays for an explicit directory, because there the operator has said "push from exactly here", and the pre-push gate tests that checkout. Silently pushing a different commit from it would test something else. So:

- New CLI option `--push-from DIR` (today the CLI has no directory option; `repo_dir` exists only as a library parameter). With it, no worktree is created, `worktree_not_at_integration_commit` applies unchanged, and the lock and sweep still run.
- Without it (the default), delivery creates its own worktree. The caller's directory is used only to find the repository.
- Library callers passing `DeliverRunRequest.repo_dir` keep today's meaning ("push from exactly this directory"), so no existing caller changes behavior.

The reviewer is the other reader of the caller's directory. `review.py` stats files under `repo` and gives it to the review runner, and the CLI passes `Path.cwd()`. A caller checkout at another commit would mislead the reviewer, so the review gets its own short-lived worktree of the integration commit, created lazily only when a review actually runs and removed, by its own path, when it returns. This reuses the same context manager. The SHA it checks out is the exact one being judged: the integration commit for a first review, and for a revalidation of a ready PR the accepted head the PR is at, which may be a repair descendant (D5). Reviewing the integration commit while the PR is at a repair head would pass or fail a different tree than the one that would merge; if the accepted head cannot be fetched and checked out exactly, revalidation ends `head_moved` rather than review something near it.

### D4. Gate time and the timeout

Measurements are above. Keep `DEFAULT_PUSH_TIMEOUT_S` at 1800 s and keep `--push-timeout`. Raising it on one loaded measurement would hide a real problem (a stale `origin/main` makes the gate test far more than the change). The post-merge task re-times a real delivery on a quiet machine and raises the default only if the data says so. No cache seeding or venv is added: the gate passes cold.

### D5. Identity, gate evidence, and adoption on retry (#1367 finding 1)

Finding 1 is real on main: `deliver_run` runs `run_pr_ready_gate` and only then builds the `DeliveryRecord` and calls `write_delivery_record`. A crash or `record_write_failed` after `gh pr ready` leaves a ready PR with no record, and the retry's `find_open_pr` ends with `pr_not_draft`.

An earlier revision of this design adopted a ready PR on identity alone (a pending record or the run's `verdict-create` marker). Review on PR #1503 rejected that: identity says the PR is the run's, not that review and CI passed on its head, and someone can mark a PR ready by hand after failed checks. The design now keeps the two apart.

Three files, each written atomically as one file (no digest-first pair, so no half-written update window):

| File | Written | Says | Never says |
| --- | --- | --- | --- |
| `delivery-pending.json` | after publish, before the gate | this PR belongs to this run (identity, `ready` false) | that anything passed |
| `delivery-ready-evidence.json` | after review and CI pass, before `gh pr ready` | review result and per-check conclusions for one exact head, in one repository | that the PR was marked ready |
| `delivery.json` | last, as today | the final outcome | n/a |

Why a pending file and not an in-place update of `delivery.json` as the issue asks: `write_delivery_record` writes `delivery.sha256` then `delivery.json`, and a mismatch reads as `delivery_record_invalid`, so updating in place has a crash window, and `delivery.json` existing today means "final". When `delivery.json` exists it wins; the two transient files are removed best-effort after it.

Flow: publish -> pending (failure: `record_write_failed`, draft, no gate) -> review and CI collection -> evidence (failure: `record_write_failed`, no `gh pr ready`) -> `gh pr ready` -> `delivery.json` -> remove transients. A PR therefore never becomes ready without durable evidence of why.

Resume (pending valid, no `delivery.json`): no worktree, no push, no create. Read the PR with `gh pr view <url> --repo R --json state,isDraft,headRefOid,headRefName,baseRefName`. Not open -> `pr_not_open`. Head not accepted -> `head_moved`. Draft -> run the gate and finish. Ready -> adoption.

Adoption needs both identity and evidence, and the second cannot be supplied by the first:

1. Identity: open; branch and base match the run; head is an accepted head; and a valid pending record names the PR or the PR body carries the run's marker (token in `pr-create.intent`).
2. Gate evidence, either recorded (a valid `delivery-ready-evidence.json` for this repository, PR and exact head, with a passing review and green checks) or revalidated (no valid evidence: run the review in a detached worktree checked out at the PR's exact accepted head, including a repair descendant, and collect the checks for that same SHA; a head that cannot be fetched and checked out ends `head_moved`).

A revalidation that fails ends with the gate's named reason, records nothing as delivered and does not touch the PR (it is not re-drafted; that is the operator's call). Delivery never calls `gh pr ready` during adoption, and the record carries `evidence: recorded|revalidated`. This is the READY rule applied to a retry: green checks and independent review on the exact head, always.

Accepted head: the integration commit, or the tip of a chain of recorded repair commits, each verified as a direct descendant of the previous accepted head and recorded by the repair capability before it was pushed (D8). Until repair records exist (#1272 not built), only the integration commit is accepted, so this change needs nothing from repair to ship.

Trust note: the marker is correlation data, not authorization (as in `delivery-create-intent`). Evidence and the chain are what authorize a head.

### D6. `gh` names the repository (#1367 finding 3)

Still real on main: a search of `deliver*.py` and `ready_gate.py` for `--repo`, `-R` and `GH_REPO` finds none. `gh` ranks remotes `upstream` above `github` above `origin` (cli/cli `context/remote.go`), and no default is set here (`gh repo set-default --view` reports none). In a fork checkout the push goes to `origin` while `gh pr list|create|view|ready` and `gh api repos/{owner}/{repo}/...` resolve against `upstream`.

Design. Resolve once from the explicit repository root (D1: not the working directory and not the run directory), using the URLs git itself would use, not the configured text. `git remote get-url --all origin` returns the effective fetch URLs with every `url.<base>.insteadOf` rewrite applied, and `git remote get-url --push --all origin` returns the effective push URLs with `remote.origin.pushurl` and `url.<base>.pushInsteadOf` applied (both checked against a scratch repository, including several URLs at once). Parsing the raw `remote.origin.url` instead would name a repository the push never reaches whenever a rewrite is configured, which is the same class of bug as `gh` ranking `upstream` above `origin`. Each effective URL is parsed (`git@github.com:O/R(.git)`, `https://github.com/O/R(.git)`, `ssh://git@github.com/O/R(.git)`) to `O/R`. The existing `_GITHUB_REMOTE` in `verdict/doctor_diagnostics.py` is github.com-only and handles two forms; delivery owns the one shared resolver module that replaces it, and the doctor, the story lifecycle (#1434), issue intake (#1502) and repair import it, so no second parser appears.

**What the resolver returns, and why not URLs (decision: no URL at all).** The consumers need the identity and the key; delivery pushes by the name `origin` and never by a URL, so no consumer needs a URL. The spec therefore says the result carries no URL in any field. The alternative, keeping the URLs in a field excluded from `repr`, `str`, logging and serialization, is rejected: such a field still sits in the object's attribute dictionary, `vars()`, `dataclasses.asdict`, a debugger, a pickle and any future `repr=True` edit, and each of those is a way for a secret to reach an assertion or a log. A secret that is never stored cannot be shown. The result is frozen and the URL lives only inside the parse call.

**HTTP and HTTPS userinfo (decision: refuse with `origin_credentials_in_url`, never strip and continue).** Two options were weighed. (1) Strip the userinfo, resolve the identity from host and path and carry on. Identity is the same, but the push by name `origin` still sends the credential embedded in the real URL, and every git command run on the way (`git push`, `git ls-remote`, the pre-push hook's own `git` calls) can echo it in its output. Delivery would be knowingly running with a secret in its configuration while promising not to disclose it, and it would depend on every message being cleaned. (2) Refuse. This is the safer option and the one chosen: delivery pushes only where a credential is not written into the URL, the operator is told to use a credential helper or SSH, and no secret is retained or compared. The cost is that an operator with a token in the origin URL must move it into a credential helper; that is a configuration change, not a loss of function, and it is the practice Git itself recommends. Withholding (below) is the second layer for the cases refusal cannot see, such as a URL that a hook or a library prints. Details of the rule: for `http://` and `https://` any userinfo, even a bare username or an empty username with a password, is a credential (a bare username often is the token). For `ssh://` and scp-style the user `git` with no password is the ordinary GitHub form and is accepted; any other userinfo is refused because an SSH user other than `git` is not a GitHub URL. The check applies to the effective URLs after every rewrite, so a rewrite that adds credentials is refused. It runs before ambiguity and `origin_changed` so that no other reason can carry the URL into a message. The check reads the raw authority, the text between `://` and the next `/`, `?` or `#`, before any decoding or host validation, and treats an `@` in it as userinfo being present. That is deliberate: decoding first would let `u:p%40FAKE`, `%75%3AFAKE` or a bracketed host such as `[::1]` take a path where the credential is not seen, and host validation first would report `origin_ambiguous` for `https://u:FAKE@[::1]/a/b` and so hide that a secret is present. A bracketed IPv6 host without userinfo is simply not github.com, so it is `origin_ambiguous`, the reason the host rule gives any other host. Only the effective URLs git reports are examined (`git remote get-url --all` and `--push --all`): a clean `pushurl` that git reports in place of a `pushInsteadOf` rewrite is the push URL, and a credential in configuration that git does not report is not an error, because delivery pushes by name and git will not use it. The parse keeps host, owner, name and a flag, and drops the userinfo text at once.

**Parser (the allowlist carried over).** One function parses an effective URL: host `github.com` or `www.github.com` (case-insensitive), one trailing `/` and then `.git` removed, a path of exactly `OWNER/REPO`, and each of owner and name matching `^[A-Za-z0-9._-]+$`, which is the allowlist `build-issue-intake/design.md` D1 already states as the resolver's contract and which intake depends on. `.` and `..` are added as refusals, because they match the pattern and are path components. Query strings, fragments, extra path segments and percent-escapes fail the pattern and are `origin_ambiguous`. All three failures are one error type with a reason code and fixed text, so intake can map any of them to its `repository_unknown` without reading a message.

**One comparison rule (decision: ASCII-lowercase owner and name, compare nothing else).** GitHub treats owner and repository names as case-insensitive and case-preserving. The resolver exposes one comparison, equality of the ASCII-lowercased owner and name, and the fetch-against-push check, the check against the earlier resolution, the check against the push worktree's, the trusted run binding, the recorded `repository` in the three records and the Verdict home key all use it. Records keep the spelling the resolver returned (that of the effective fetch URL), which is GitHub's spelling when origin was copied from GitHub; they are never rewritten to compare. Rejected: normalizing everything to lowercase on the way in, because then the spelling GitHub shows is lost and `gh --repo` would receive an invented one; and leaving the key alone as the only case-folded place, which is how the earlier revision left fetch, push and the binding to compare strings. Non-ASCII is not folded: the allowlist admits none.

**Suspect diagnostics are withheld whole (decision: classify the full text first; if it looks like a URL or a credential, replace all of it).** Refusal protects the resolver, but git and the pre-push gate print URLs of their own (`fatal: unable to access 'https://user:token@...'`, `remote: ...`), and helpers print headers. The first design replaced only the userinfo found inside URLs. It is rejected: a pattern that decides where a URL ends is wrong for a password that contains `@`, a quote or a space, for a token in a query string or fragment (`?access_token=`, `#token=`), for a line that is no URL at all (`Authorization: Bearer ...`, `TOKEN=...`) and for a URL that a tail cut splits, and each of those leaks the part it misses. The rule that replaced it does not look for where anything starts or ends. One classifier marks a text suspect when it holds a `://`, an `@` in a URL-like token, a `?` or `#` in a URL-like token, one of the words authorization, bearer, token, passwd, password, secret, credential, apikey or api_key (any case), an upper-case `KEY=value`, or a quote in a token with both `:` and `@`. A suspect text is replaced whole by `diagnostic withheld (command: <name>, exit: <code>)`, the name being fixed by delivery and never read from the output. The classifier runs on the full text before any limit or tail cut, so a boundary cannot hide a match, and a tail is only ever cut from text it passed. It fails closed three ways: undecodable input, an exception, and a result that does not carry a clean verdict proving all six checks ran (a classifier that returns its input unchanged without that proof is not allowed). The exception it raises can carry the raw secret in its message, so it is caught, never logged, never chained (`raise ... from None` and no `__context__` kept) and never stored; the public error has a reason code and fixed text only. Cost: the rule over-withholds, so a harmless line that says `token` or holds a `://` loses its detail, and the operator has the exit code, the command name and a rerun to see the output. That is accepted because a diagnostic that cannot be trusted is worth less than one that is sometimes absent.

**The guarantee is narrower than "no secret is ever shown" and the documentation says so.** The rule withholds text that looks like a URL or a credential. It does not validate SSH transport configuration (`core.sshCommand`, `ssh_config`), helper output or arbitrary output of a child process that has none of the six triggers: `identity file /tmp/<secret> not accessible` passes, so a secret must not be put in a file path, a host alias or a command argument. Rejected: widening the triggers until any odd text is withheld, because withholding all diagnostics would remove the only evidence an operator has when a push fails. The reasons it covers are the ones that carry Git or gate text: `vgate_rejected` (the gate output tail), `push_failed` (a push that times out, a failed listing after the push, a branch that is absent or not at the integration commit after a successful push), `branch_exists`, and every `origin_*` refusal.

**Tests that cannot leak or be fooled.** Tests use fake sentinels made at run time (a fake token and a fake password, not in the format of a real one, never from the environment) and assert on a boolean computed first, with a message that names the surface, so a failure prints no sentinel. A failure under pytest's `--tb=short` still shows the assertion's expression and parametrized ids, and `--showlocals` would show every local, so the sentinels are not parameter values, are held in a fixture, and `--showlocals` is not used; the surfaces checked include `__cause__`, `__context__` and the formatted traceback of each public error. The repository's default `addopts` (`-v --tb=short`) is what the tests run under. Tests run against local temporary repositories with `HOME`, `XDG_CONFIG_HOME` and `VERDICT_HOME` in temporary directories, `GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` at an empty file, `GIT_CONFIG_NOSYSTEM=1` and no network, and with `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>`, `GIT_CONFIG_VALUE_<n>` and `GIT_CONFIG_PARAMETERS` removed from the child environment unless the test injects them (empty files do not neutralize inline configuration, which git applies over every file, so an ambient `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.https://github.com/B/.insteadOf GIT_CONFIG_VALUE_0=https://github.com/A/` would silently rewrite every `A` URL; the child environment is built from an allowlist, not copied): otherwise the developer's own `insteadOf` rules, credential helpers or `includeIf` blocks would change what a test proves, and a test that reached `github.com` would turn a design check into a network dependency. A test that cannot set the isolation up fails rather than skips, so it cannot pass vacuously. Isolation cannot be verified here, since no test code is in this change; the tasks name the tests that will.

Ambiguity is refused before any mutation (`origin_ambiguous`): more than one effective fetch URL; more than one effective push URL; any effective URL that is not a github.com repository; or a fetch identity that differs from the push identity. A rewrite is fine when it yields one destination that fetch and push agree on. Choosing one of several destinations, or trusting the fetch URL while the push goes elsewhere, would let a PR and its branch land in different repositories.

Push by name, not by URL. The first revision pushed to the resolved URL. A chained rewrite breaks that: with `alias:` rewritten to `https://github.com/owner/`, itself rewritten to `https://github.com/other/` by a second `insteadOf` rule, `git remote get-url --push origin` prints the `owner` URL and a push by the remote name reaches `owner` (confirmed with `GIT_TRACE`), but passing the printed URL back to `git push` is rewritten again and reaches `other`. So delivery always runs `git push origin ...` (the name), never a URL it was handed; a URL that is not a fixed point under the rewrite rules is not a destination. The identity used for `gh --repo` is the one git uses for the named remote, so the push and the `gh` calls agree.

Verify the actual target, from where the push runs. Resolution and push are separated in time and in place, and git's answer depends on both. Conditional configuration such as `includeIf "onbranch:main"` or `gitdir:` applies in the root checkout and not in a detached worktree, and the environment (`GIT_CONFIG_COUNT`, `GIT_CONFIG_GLOBAL`, `GIT_DIR`) can add rewrites. Reproduced offline: with `includeIf.onbranch:main` rewriting `https://github.com/A/` to `https://github.com/B/`, the root checkout on `main` resolves and pushes to `B/proj`, while the detached push worktree resolves and pushes to `A/proj` (confirmed with `GIT_TRACE`); an environment rewrite also changes the answer. A resolution made from the root, such as the one the resolver does before any run exists, is therefore only an initial identity, and is advisory for the push.

So the resolution that decides is made immediately before the push, in the step that starts it, by running `git remote get-url --all origin` and `git remote get-url --push --all origin` with the exact push worktree as the working directory and the same environment, user and system configuration as the `git push origin` that follows (the same environment object is passed to both). Its fetch and push identities are compared with the initial identity and with the identity in the trusted binding; any difference ends `origin_changed` before any mutation, an ambiguous result ends `origin_ambiguous`, and only a match lets the push start. After the push the branch is listed through the same named remote from the same directory and environment and must sit at the integration commit (the existing create-only check already lists `origin`). The identity used for `gh --repo` is the one resolved there, so the repository `gh` is told about is the repository that received the branch.

What this cannot cover: configuration that changes between this resolution and the process `git push` forks, or a `pre-push` hook that rewrites the destination. The window is a single step; a hook that rewrites the destination would be caught by the post-push listing but not prevented, and the hook is operator-owned.

Reason codes. `origin_unresolved` is reserved for an origin that is absent or whose URLs cannot be read. Anything that resolves to something other than a single github.com repository (another host, a non-GitHub URL, several URLs, divergent fetch and push) is `origin_ambiguous`, in every scenario. A URL that carries a credential is `origin_credentials_in_url`, which takes precedence over both `origin_ambiguous` and `origin_changed` so that no other refusal path has to handle a URL that holds a secret. Resolution comes first and comparison second: fetch and push that resolve to different repositories, in the root or in the push worktree, are `origin_ambiguous`; `origin_changed` is only for a single, clean identity that differs from the earlier one or from the trusted binding (for example both URLs in the push worktree becoming `B/proj`). The mixed case, root and binding `A/proj`, push worktree fetch `A/proj` with an explicit `pushurl` `https://github.com/B/proj`, is therefore `origin_ambiguous`. `repository_unknown` is issue intake's own mapping of all three resolver failures and is not a resolver reason; `delivery_record_mismatch` (between attempts) and `delivery_record_invalid` (a torn record that already exists) are separate and are not origin reasons.

- `gh pr list`, `gh pr create`, `gh pr view`, `gh pr ready`, `gh issue view`: add `--repo O/R`, the one identity fetch and push agreed on.
- `gh api`: replace the `{owner}/{repo}` placeholders with the literal `repos/O/R/...`.
- `gh --version` and `gh auth status` are not repository calls and are unchanged.

Head and base are both in origin's repository, so the PR is never cross-repository and the fork-qualified `owner:branch` head is never needed. The repository is recorded in the pending, evidence and final records; a record naming another repository than origin now resolves to is `delivery_record_mismatch`.

### D7. #1367 finding 2 is fixed

No design needed. `ready_gate.py:296` returns `REVIEW_FAILED` ("cross-family review named no reviewer route") when `result.route_id.strip()` is empty, before the family check (commit `5933e807`, #1373). `tests/test_deliver_ready_gate.py::test_passing_review_without_a_reviewer_route_stops_with_review_failed` covers `""` and `"   "`; `-k route` gave 6 passed on this head. The checkbox in #1367 is ticked and the evidence is in a comment there. The base requirement already says a review naming no route is refused, and this change restates it unchanged.

### D8. Repair is separate from create-only publish

The publish stays create-only (`--force-with-lease=refs/heads/B:`), and it stays the only push delivery makes. Repairing a red or blocked PR (#1272, draft PR #1500) is a different act with different ownership:

- Repair records its intent (the commit it is about to push and that commit's parent) before it pushes.
- Repair owns its worktrees under its own directory and cleans them up itself; delivery lists and touches only `<home>/repos/<key>/deliver/`.
- Repair leaves a recorded lineage. Delivery accepts a repair head only by verifying that chain link by link from the integration commit (D5); it never trusts the branch tip or a PR body, and never pushes, force-pushes or resets.

This change defines only the acceptance rule delivery applies. The record format and intent file belong to the repair change; this design does not specify them, and ships without them (only the integration commit is accepted).

### D9. Boundaries with the story lifecycle, labels and risk

- #1434 owns the durable binding of (repository, issue, content digest) to a run, stage tracking, reconciliation and closeout. Delivery keeps its three local files and writes no binding; it reads #1434's trusted binding through the port in D1 and refuses to push or create a PR without a matching one. The shared resolver (D1, D6) does not depend on #1434 and is built and shipped first.
- Delivery creates, edits, adds and removes no labels and never applies a merge label (`merge:auto`). Its client already exposes none; the spec now says so. The `wip` label on this design PR is the only label operation this work performs, and it was applied to this PR by `gh pr create` at open.
- Risk: **high, slow lane.** The change sits on the push path and on the PR readiness decision, which AGENTS.md puts in the slow lane (eligibility, spend, account risk, invariant). The design is approved before the build, and a build PR needs an independent review from another model family on the exact head.

## Risks / Trade-offs

- Cold gate time on every delivery (D4). Accepted; measured and re-checked post-merge.
- `SIGKILL` leaves a retained worktree until an operator removes it (D2), so #1383's "no worktree after interruption" is not met for a hard kill (see Acceptance not met). Accepted: it costs disk and a reported line, and automatic removal cannot be made safe without whole-tree evidence.
- A second state file (D5). Accepted to avoid a record whose digest can disagree with it.
- Adoption never trusts identity for readiness: it needs recorded evidence for the exact head or a fresh revalidation (D5). The cost is one more review and CI collection on a retry that has no evidence, which is also the safe path when someone readied the PR by hand.
- Three transient files instead of one (D5). Accepted: each says one thing and none can be half-written.
- Worktree creation fails when the Verdict home is not writable. Delivery then ends with a failure and pushes nothing; `--push-from` remains.
- The withhold rule is deliberately blunt: it over-withholds (a line that only says `token` loses its detail, shown as `diagnostic withheld (command: ..., exit: ...)`), and it is narrower than "no secret is ever shown". It withholds text that looks like a URL or a credential; it does not validate SSH transport configuration, helper output or arbitrary child output that has no trigger, so a secret in a file path, host alias or command argument can still be shown, and operators are told so in the docs. Accepted: the alternative of showing partly cleaned text leaks the part the cleaner misses.

## Security / Trust Implications

Delivery still never merges, approves, closes, labels or applies a merge label, and still never sets `VERDICT_PREPUSH_SKIP`. A PR is ready only with green required checks and a passing independent review on its exact head, recorded before `gh pr ready`. The worktree is created from the verified integration commit, so what the gate tests is exactly what is pushed (stronger than today, where it tests whatever the caller had). `--repo` removes a way for a push and its PR to land in different repositories. No URL leaves the resolver, a URL that carries credentials is refused (`origin_credentials_in_url`) and every diagnostic that looks like a URL or a credential is withheld whole before it is logged or returned (D6), within the narrower guarantee stated there, so a token in an origin cannot reach a result `repr`, an exception, a record or a failed assertion.

## Routing / Context / Memory Implications

None. No model selection, context or provider policy changes. The only new run-directory file is `delivery-pending.json`.

## Migration / Rollback

No migration. Runs delivered before this change have a `delivery.json` and no transient files and behave as before. A run interrupted mid-gate with an older binary has no pending or evidence record, so a ready PR from it is adopted only when the `verdict-create` marker proves identity and a revalidation passes. Rolling back leaves possible stray `delivery-pending.json`, `delivery-ready-evidence.json` and `<home>/repos/<key>/deliver/` entries, all harmless.

## ADR impact

Implements ADR-052 decision 3 (push through vgate, draft PR, ready only when green and cross-family reviewed) and decision 6 (the existing `gh` login) more strictly: the gate now tests exactly the pushed commit, and `gh` targets the repository the push targets. No ADR changes. The ADR is silent on where delivery pushes from, so D1 to D3 add detail without contradicting a decision.

## Acceptance not met by this design

#1383 asks that an interrupted delivery leave no worktree. This design meets that for `SIGINT`, `SIGTERM`, a push timeout and every in-process failure, where delivery is alive to end the push and prove the worktree unused (D2). It does NOT meet it for a hard kill (`SIGKILL`, an out-of-memory kill, power loss). There, safe behaviour requires retention: a gate grandchild can drop the inherited lock descriptor and keep running inside the worktree, so no automatic removal is provably safe (D2), and a retained worktree is reported for manual cleanup rather than removed. That acceptance line therefore stays unresolved for the hard-kill case and must not be ticked as met on the strength of this change. Closing it needs whole-tree evidence that this design does not rely on (for example cgroup-scoped execution of the push), or an operator decision to accept removal with the residual risk.

## Open Questions

- Does the 1800 s default hold on a quiet machine (post-merge task)?
- Should a later change let the operator set the worktree root for machines where the repository disk is small? Not needed now.
