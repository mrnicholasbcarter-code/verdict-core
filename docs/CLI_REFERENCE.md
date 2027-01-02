# CLI Reference

```
verdict [global flags] <command> [args]
```


## Command map

The registered subcommands below are grouped by their primary use. Run
`verdict --help` for the authoritative list.

| Family | Commands |
|---|---|
| Setup and configuration | `setup`, `plan`, `check`, `doctor`, `compat`, `uninstall` |
| Routing and selection | `route`, `run`, `compare`, `choose`, `simulate`, `models`, `inspect`, `failover-proof`, `replay` |
| Orchestration | `orchestrate`, `supervise`, `watch`, `run-receipt`, `deliver`, `eligibility`, `resume` |
| Execution and service | `serve`, `detect`, `probe`, `catalog`, `prove-at-rest`, `certify` |
| Metadata, memory, and integrations | `metadata`, `memory`, `mcp`, `hook`, `harness`, `runtime` |
| Traces and demo | `trace`, `demo` |
| Development workflows | `autodev`, `autodev-golden-path`, `quickstart` |
| Reporting and review | `stats`, `benchmark`, `cost-report`, `receipt`, `suggest` |
| Interface | `ui` |

## Commands at a glance

`verdict <command>` — or `uv run python -m verdict <command>` from a checkout. Full flags via `--help`.

**Run**

| Command | Purpose |
|---|---|
| `verdict` | Home screen: gateway status, recent runs, main commands |
| `orchestrate` | Goal → frontier plan → DAG → eligibility → parallel workers → recovery → review → receipt (`--inject` adds chaos faults) |
| `supervise` | Supervise an orchestration controller |
| `watch` | Live TUI view of a running orchestration |
| `run-receipt` | Show and verify an orchestration run receipt |
| `build-issue N [--json]` | Check one named GitHub issue and record a read-only intake decision |
| `deliver` | Deliver a verified `COMPLETE` run as a draft pull request |
| `eligibility` | Show the DISCOVERED → … → SELECTED ladder for a route |
| `route` / `run <task>` | Route a single prompt |
| `run cancel <run-id>` / `run retry <run-id> <node-id>` | Request cancellation of a run or a retry of one node |
| `simulate` | Forecast tokens, cost, risk, model — no paid call |
| `compare` | Direct frontier call vs. Verdict route side-by-side |

**Evidence**

| Command | Purpose |
|---|---|
| `replay` | Reload a recorded execution session |
| `failover-proof` | Offline forced-failover and replay proof |
| `receipt` | Inspect durable `RoutingReceiptV1` records |
| `stats` | Routing analytics |
| `benchmark` | Reproducible local benchmark harness |
| `certify` | Emit a runtime capability passport JSON; not release certification |

**Models**

| Command | Purpose |
|---|---|
| `models` | Qualified catalog with named drop reasons |
| `inspect` | Inspect one model's catalog record |
| `probe` | 1-token liveness probe |
| `detect` | Detect available providers |
| `catalog` | Qualify and snapshot the OmniRoute catalog |
| `metadata` | Refresh and inspect the independent model metadata store |

**Setup**

| Command | Purpose |
|---|---|
| `setup` | Interactive setup wizard |
| `harness` | Discover or configure supported coding-agent integrations; Prime model selection adds preview and guarded restore |
| `doctor` | Scan and repair config / connectivity |
| `check` | Validate config file syntax |
| `quickstart` | Credential-free deterministic demo |
| `compat` | Cross-repo contract compatibility gate (ADR-024) |
| `hook` | Manage lifecycle hooks for Claude Code / Codex |
| `memory` | Local-first unified memory management |
| `serve` | FastAPI microservice |
| `ui` | Streamlit analytics dashboard (Python 3.11+; core Verdict supports 3.10) |

## Bare `verdict` — Home screen

Running `verdict` with no subcommand opens the home screen. It exits successfully
without selecting or executing a model.

```bash
verdict
```

## Orchestration commands

### `verdict orchestrate` — Run a goal through a DAG to a receipt

```bash
verdict orchestrate "Implement the feature" --repo . --json
```

| Flag | Description |
|---|---|
| `goal` | High-level goal; omit when using `--resume` |
| `--repo REPO` | Git repository to change (default: `.`) |
| `--graph GRAPH` | Use a pre-built WorkGraph JSON instead of frontier planning |
| `--resume RUN_ID` | Resume a run from durable state |
| `--runs-dir RUNS_DIR` | Run directory root |
| `--constraints-file PATH` | UTF-8 text (at most 8 KiB) added to the planner prompt under `CONSTRAINTS:`. The repo structure map (AGENTS.md "Where things live" section and file listing) is added automatically; this flag is for additional operator guidance, for example lessons from an earlier run. `run_started` records only its SHA-256 |
| `--gateway GATEWAY` | Gateway endpoint or identifier |
| `--max-parallel MAX_PARALLEL` | Maximum parallel workers |
| `--attempt-timeout ATTEMPT_TIMEOUT` | Seconds per worker attempt (default and maximum: 900; larger values are reduced to 900) |
| `--run-deadline RUN_DEADLINE` | Overall run deadline |
| `--prefer PREFER` | Comma-separated provider preference among subscription capacity (ranking policy, not a fallback chain) |
| `--scope SCOPE` | Comma-separated allowed route prefixes; empty means all |
| `--no-review` | Skip OCR review; run ends BLOCKED |
| `--inject ROUTE=FAULT[,FAULT]` | Inject a named chaos fault (`route`, `cc/*`, `@node`, `#N`, `worker#N`, `*`) |
| `--state-file STATE_FILE` | Health/cooldown state file (default `$VERDICT_HOME/orchestration-health.json`). When set, the run also uses `health-cache.json` in the same directory |
| `--plain` | ASCII narrative instead of live view, also on a terminal (same as `VERDICT_PLAIN=1`) |
| `--json` | Print final receipt JSON |
| `--executor BACKEND` | Worker executor backend: `opencode` (default: an OpenCode edit–test–fix loop per node through `verdict serve`; it needs the pinned `opencode` binary, a running serve and the worker signing key, and a host without them ends the node in a `harness_configuration:` block that names `--executor direct-gateway`), `acp` (opt-in: launches `opencode acp`, so it still needs the `opencode` binary, and drives the worker over the Agent Client Protocol; not yet recommended for unattended runs), `direct-gateway` (the previous default: sends each worker to the gateway, no agent harness needed) or `prime-headless` (alias `prime`; the supported Prime Agent harness, not the default). Eligibility visibility follows this choice: `acp`, `direct-gateway` and `opencode` use the live gateway catalog, `prime-headless` uses Prime's model registry |
| `--executor-map NODE=BACKEND[,...]` | Route specific nodes to a named backend; unmapped nodes use `--executor`. See [Mixed-harness runs](#mixed-harness-runs) |

### Mixed-harness runs

A single `verdict orchestrate` call can route different nodes through different
executor backends by combining `--executor` (the default fallback) with
`--executor-map`:

```bash
verdict orchestrate "goal" --executor direct-gateway --executor-map "node-1=prime-headless"
```

`--executor-map` takes comma-separated `node_id=backend` pairs. Valid backend
names are `opencode`, `acp`, `direct-gateway`, `prime-headless` and its alias `prime`. Unmapped
nodes use the `--executor` default. An unknown backend name exits with a clear
error before the run starts. When any node (or the default) runs on Prime, the
whole run uses Prime's visibility, so every selected route is one Prime can
spawn.

The `run_started` event records `executor: "mixed"` (without `--inject`; with `--inject` the outer label is `"fault-injecting"`). Each `terminal` event
carries two provenance fields:

- **`executor_kind`**: execution-environment provenance (`live`, `scripted`,
  or `fault-injected`). Set by the adapter; never overwritten by
  `MixedExecutor`.
- **`harness`**: the named backend that ran this attempt (`opencode`, `acp`,
  `prime-headless` or `direct-gateway`). Set by the executor of that backend
  on every real attempt. Empty on fault-injected terminals and on scripted
  terminals unless the scripted adapter explicitly supplies a distinct label
  (e.g. `scripted:prime-headless` in offline tests).

The cockpit WORKERS table shows the harness in the **harness** column (only
visible when at least one node has harness data). The receipt preserves `harness`
per attempt so `verdict run-receipt` verifies with integrity OK.

> **Note:** The live proof of a mixed-harness run reaching COMPLETE is
> pending. The offline CI test (node-1 on one scripted harness, node-2 on
> another) covers the event/receipt/cockpit assertions.

When `--graph` is provided, unknown node ids in `--executor-map` are rejected
with a clear error before the run starts. When no graph is available (frontier
planning), a warning is printed to stderr listing the unverified map keys.

### `verdict supervise` — Supervise and resume a run

```bash
verdict supervise --run-id RUN_ID --runs-dir .verdict/runs
```

| Flag | Description |
|---|---|
| `--run-id RUN_ID` | Run ID to supervise and resume (required) |
| `--runs-dir RUNS_DIR` | Directory holding run directories (required) |
| `--stall-seconds STALL_SECONDS` | No-progress limit |
| `--poll-seconds POLL_SECONDS` | Liveness poll interval |
| `--max-restarts MAX_RESTARTS` | Controller restart budget |
| `--total-deadline-seconds TOTAL_DEADLINE_SECONDS` | Hard deadline |
| `--cgroup-root PATH\|auto` | Delegated cgroup-v2 subtree for worker containment (default: `$VERDICT_CONTROLLER_CGROUP_ROOT`). `auto` uses this process's own delegated scope, e.g. under `systemd-run --user --scope -p Delegate=yes`. Without a root the command exits 2 before creating run state |
| `orchestrate_args` | Arguments after `--` passed to orchestration |

### `verdict improve` — Measured improvement cycles

Runs a supervised orchestrate run, measures it from its receipt, and records a
lesson the next cycle passes to the planner ([ADR-038](adr/ADR-038-improvement-cycle.md)).

```bash
systemd-run --user --scope -p Delegate=yes \
  verdict improve --cycles 3 --cgroup-root auto --runs-dir runs --cycles-dir cycles \
  "Add a farewell() function with a test" -- --scope cc/,agy/ --capacity subscription
verdict improve --verify --runs-dir runs --cycles-dir cycles
```

| Flag | Description |
|---|---|
| `goal` | Goal for the orchestrate run (not needed with `--verify`) |
| `--once` / `--cycles N` / `--verify` | One cycle; up to N cycles (at most 5); or recompute every measured cycle from its run receipt and run nothing |
| `--repo REPO` | Git repository to change (default: `.`) |
| `--runs-dir RUNS_DIR` | Directory for run directories (required) |
| `--cycles-dir CYCLES_DIR` | Directory for the cycle log (required) |
| `--cgroup-root PATH\|auto` | As for `verdict supervise` |
| `--total-deadline-seconds SECONDS` | Supervisor deadline per run |
| `orchestrate_args` | Arguments after `--` passed to orchestrate; `--runs-dir` and `--resume` are set by the supervisor and `--constraints-file` by `improve`, so they are refused here |

A cycle is **MET** only when `completion_verdict` is COMPLETE and the
`validation_passed`, `independent_review` and `receipt_integrity` claims are
VERIFIED. A cycle with the same goal, repo HEAD, arguments, lessons and Verdict
build as an earlier NOT_MET cycle is refused before anything runs, unless that
cycle recorded a quota reset that has since passed. In `--cycles` mode a reset
within 15 minutes is waited for once and the run is retried. Lessons that need the operator (environment, review independence) are
reported and never sent to the planner. Exit 0 only when the last cycle is MET.

### `verdict watch` — View orchestration state

```bash
verdict watch RUN_ID --runs-dir .verdict/runs --once
```

| Flag | Description |
|---|---|
| `run` | Run ID or run directory |
| `--runs-dir RUNS_DIR` | Run directory root |
| `--once` | Render current state and exit |

### `verdict trace` — Human-readable trace of a run

```bash
verdict trace <run-id|run-dir> [--json] [--step N] [--kind K] [--routing] [--context]
```

| Flag | Description |
|---|---|
| `run` | Run id or run directory path |
| `--json` | Output machine-readable JSON (no ANSI) |
| `--step N` | Drill into step by sequence number |
| `--kind K` | Filter steps by kind (e.g. `failure`, `cooldown`, `selection`) |
| `--routing` | Show routing evidence detail (uses routing explorer) |
| `--context` | Show context provenance detail (uses context explorer) |
| `--width W` | Output width in columns (default: 100) |

Example output (offline flagship scenario):

```
trace  run=offline-flagship-failover
  goal: flagship failover test
  steps: 34  schema: trace-view-v1

seq   kind            node      detail
--------------------------------------------------
1     request                   goal=flagship failover test
6     selection       node-1    route=alpha/claude-a
17    failure         node-1    category=rate_limited
18    cooldown        node-1    key=alpha  until=2026-09-29T00:00:00+00:00
27    selection       node-1    route=beta/gpt-b
28    reassign        node-1    alpha/claude-a -> beta/gpt-b
36    terminal        node-1    model=beta/gpt-b  ok
54    review                    reviewer=gamma/gemini-c  PASS
56    run_finished              outcome=COMPLETE
```

Replay path: use `verdict watch --replay <run-id>` for an interactive TUI replay.
Replay labels use executor provenance and reported terminal models, never selected routes. Adapters stamp each terminal with `live`, `scripted`, or `fault-injected`; custom adapters default to unknown. Explicit live terminal evidence takes precedence over legacy fixture-model names. Legacy runs without executor markers disclose `real models: inferred from reported terminal models; run predates executor markers`. Runs with both marked and unmarked terminals disclose `mixed executor provenance`, not that the run predates markers. Scripted/offline runs say `fixture run`, and runs without execution evidence make no real-model claim.

### `verdict demo` — Credential-free deterministic demo

```bash
verdict demo [--live] [--json] [--speed X] [--worker-seconds N]
```

| Flag | Description |
|---|---|
| `--live` | Does not run the offline scenario. With credentials configured, it prints how to start a live run (`verdict orchestrate "<goal>" --repo .`); without them it exits 1. |
| `--json` | Output machine-readable JSON (trace + claims + receipt) |
| `--speed X` | TUI replay speed multiplier (default: 1.0) |
| `--worker-seconds N` | Seconds each scripted offline worker runs (default: 1.5; 0 is instant) |
| `--width W` | Output width in columns (default: 100) |

Default mode runs the OFFLINE flagship scenario: scripted workers that each
take 1.5 seconds, injected faults, no credentials or provider spend. The
duration is what lets the recording show two workers running at once. On a
TTY it shows the TUI replay followed by a trace and claims panel.

Every screen is labelled `OFFLINE SCENARIO: scripted workers (1.5 s each), injected faults`.

Claims panel (from `--json` or text output):

```
CLAIMS VERIFIED
------------------------------------------------------------
  + VERIFIED  Task-aware model selection
  + VERIFIED  Capability filtering reduced candidate pool
  + VERIFIED  Provider/model health considered in routing
  + VERIFIED  Explicit concrete worker assignment
  + VERIFIED  Worker failure isolated from controller
  + VERIFIED  Automatic bounded failover
  + VERIFIED  Cooldown recorded
  + VERIFIED  Context assembled within budget
  + VERIFIED  Replacement completed successfully on alternate route
  + VERIFIED  Validation passed
  + VERIFIED  Independent review passed
  + VERIFIED  Receipt integrity verified
```

`--live` refuses unless credentials are configured and directs the user to
`verdict orchestrate` with the production routing path.

### `verdict run-receipt` — Show and verify an orchestration receipt

```bash
verdict run-receipt RUN_ID --runs-dir .verdict/runs --json
```

| Flag | Description |
|---|---|
| `run` | Run ID or run directory |
| `--runs-dir RUNS_DIR` | Run directory root |
| `--json` | Print JSON |

When integrity fails, the first line is `INTEGRITY FAILED: <problems>` and the
recorded outcome follows as `recorded (unverified): ...`; `--json` then reports
`"verified": false`, `"outcome": "INTEGRITY_FAILED"` and `recorded_outcome`.

Text output includes outcome, integrity, per-node attempts, and, when present,
how many implement nodes changed no files (`no_change_nodes` on the receipt).
That field is omitted when empty so committed receipts still verify.

### `verdict build-issue` — Check one named GitHub issue

```bash
verdict build-issue 1214 --json
```

The command reads only the current checkout's GitHub issue through staged `gh` GraphQL queries and stores its decision under the per-repository Verdict home. It never chooses an issue, changes GitHub, starts a model or begins a build. Exit codes are `0` accepted, `3` refused, and `4` failed. An accepted result stops here: spec drafting is not installed.

Downstream consumers call `verify_intake(repository, issue, home)` and then `recheck_eligibility(expected, authorize)` immediately before acting. Issue sections are untrusted data and must never be used as shell, path, or branch input. #1434 owns binding an acceptance to a run.

### `verdict deliver` — Deliver a verified run as a draft pull request

```bash
verdict deliver RUN_ID --issue 1269 --issue-title "Deliver a run as a pull request" --dry-run
verdict deliver RUN_ID --issue 1269 --issue-title "Deliver a run as a pull request"
```

Turns a verified `COMPLETE` orchestrate run into a draft pull request and prints
its URL. It pushes the run's integration commit to a new branch with a
create-only `git push` (the repository's pre-push hook runs; the push creates
the branch and can never move an existing one, even one another writer creates
while the push is in flight) and opens the pull request with `gh pr create --draft`. The push has its own timeout (`--push-timeout`, default 30 minutes) because the pre-push hook can take minutes, and when a command times out its whole process group is ended, so a hook or helper it started does not keep running.
Run it from a checkout of the repository that has the run's integration commit checked out with a clean working tree: the pre-push hook tests the checkout, not the pushed commit, so delivery stops with `worktree_not_at_integration_commit` before any push when the checkout is at another commit or has uncommitted or untracked changes.
The branch is `verdict/issue-<N>-<slug>`; in the slug each run of characters outside `a-z0-9` in the title becomes one hyphen.
An open pull request for the branch is reused only while it is still a draft.

After the draft is published, the ready gate runs unless `--no-ready` is given.
When the run's own review was only route-level (not another model family), or
the receipt does not show a named reviewer route in a family different from every
implementer, the gate first runs an extra cross-family review of `BASE...HEAD` on a reviewer route
whose family differs from every implementer's; a skipped, empty or failed review,
or no admissible reviewer, stops the gate. It then waits for the checks on the
exact head commit to be green (up to `--ci-deadline`; every page of check runs
is read, and a repository that reports only legacy commit statuses can pass),
re-reads the pull request head, and only then runs `gh pr ready`. A head that
moved while waiting stops the gate with `head_moved`. Any stop leaves the pull request a draft and is recorded in
`delivery.json` (`ready`, `ready_reason`, `review_level`, `reviewer_route`,
`extra_review_ran`, `ci_polls`) without failing the delivery. When the extra review ran, the record also says which
route ran it and how it ended: `extra_review_route`, `extra_review_status` (`PASS`, `FAIL` or `ERROR`),
`extra_review_findings`, `extra_review_blocking` and a short redacted `extra_review_detail`; `reviewer_route` stays the
in-run reviewer. The command never
approves or merges the pull request.

| Flag | Description |
|---|---|
| `run` | Run ID (under `--runs-dir`) or path to a run directory |
| `--issue ISSUE` | GitHub issue number the pull request refers to (required) |
| `--issue-title TITLE` | Issue title; only used to build the branch slug |
| `--base BASE` | Base branch for the pull request (default: `main`) |
| `--runs-dir RUNS_DIR` | Orchestration runs directory (default: `.verdict/runs`) |
| `--dry-run` | Print the planned branch, base and title (full title and body with `--json`); push and create nothing |
| `--ci-deadline MINUTES` | Minutes (finite, greater than zero) to wait for checks before the ready gate stops (default: 60) |
| `--push-timeout MINUTES` | Minutes (finite, greater than zero) allowed for `git push`, including the repository's pre-push hook (default: 30) |
| `--no-ready` | Skip the ready gate; the pull request stays a draft |
| `--json` | Print the outcome as JSON |

**dry-run.** `--dry-run` runs the same eligibility checks, then prints the plan
and exits `0`. It runs no `git` or `gh` command and writes no delivery record.

**`delivery_in_progress` after an interrupted delivery.** Delivery refuses while
an earlier push of the same run may still be live. Records are under
`<verdict home>/repos/<key>/deliver/<run id>/<attempt id>/owner.json`. A record
left in state `push_running` by a release that did not record the push session
refuses every later delivery of that run until its attempt directory is removed.
Removing only the worktree does not clear it. Once no push or hook of that run is
running, remove the worktree (`git worktree remove --force <path>`), then delete
the `<attempt id>` directory.

**Weaker guard without `/proc` (macOS).** Where `/proc` does not exist, delivery
has only the run lock to stop overlapping pushes. A pre-push hook that closes the
inherited lock descriptor and outlives `git push` is not detected, so a later
delivery can start a second push beside it. After an interrupted delivery there,
check that no push or hook of the run is still running before delivering again.
Where `/proc` exists but cannot be read, delivery refuses instead.

**Idempotent re-delivery.** After a successful delivery the command writes
`delivery.json` and `delivery.sha256` in the run directory. Running it again for
the same run and issue prints the recorded pull request URL and runs no command.
A record that fails its digest check, or one that does not match this run (a
different issue, run id, integration commit, receipt digest or events digest),
fails instead of being reused. `events.jsonl` and `receipt.json` are never
modified.

**Refusal.** The command refuses a run that is not eligible, before anything is
pushed: the run is missing, still in progress, has an outcome other than
`COMPLETE`, has a missing or invalid receipt, failed review (or a review that
names no reviewer route), or has nothing to deliver. The refusal reason is printed on stderr (the `reason` field with
`--json`).

**GitHub prerequisites.** `git` and `gh` must be installed, `gh` must be logged
in, and that login must be able to push to the repository's `origin` and open
pull requests on it. `verdict doctor` reports this in the `github_delivery`
row, which never prints a token.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Delivered, already delivered, or `--dry-run` |
| `3` | Refused: the run is not eligible |
| `4` | Publish failed (for example `gh` not authenticated, push rejected, the branch already exists at a different commit, or an open pull request for the branch is already ready) |

### `verdict routing` — Show the recorded routing explorer

```bash
verdict routing docs/proof/live-controller-run
verdict routing docs/proof/live-controller-run --node alpha --json
verdict routing --inventory --json
```

Loads the recorded `RoutingView` for a run and renders it. `--json` prints the
same facts as the text view (`routing_json`) with sorted keys and secrets
redacted. Text output follows `VERDICT_PLAIN`, `NO_COLOR`, and non-TTY: no
colour and no box drawing unless the terminal can show them.

| Flag | Description |
|---|---|
| `run` | Run ID or run directory (required unless `--inventory`) |
| `--runs-dir RUNS_DIR` | Run directory root |
| `--node NODE` | Show one node id only |
| `--json` | Print the stable JSON projection |
| `--state STATE` | Keep candidates in this recorded state |
| `--provider PROVIDER` | Keep candidates from this provider |
| `--search TEXT` | Case-insensitive text filter |
| `--page N` | Page index, starting at 0 |
| `--page-size K` | Rows per page (bounded, never above 200) |
| `--inventory` | Read-only inventory view; never runs live probes |

Exit `0` when the view is shown, `2` when the arguments are invalid, `3` when
the run or node is not found.

In the cockpit routing panel, `s` cycles the state filter. `/` opens text
entry. Printable characters append to the draft, Backspace deletes the last
character, and Enter applies the search. Esc clears the draft or applied
search without closing the panel. These controls only filter recorded
candidates; they do not rank routes or run probes.

In JSON output, `omitted_summary` contains per-state counts and the first
reason when recorded. It is `null` for legacy events that only recorded a
total. `candidates_omitted` still reports that total.

### `verdict context` — Show recorded context budget and provenance

```bash
verdict context docs/proof/live-controller-run
verdict context docs/proof/live-controller-run --node alpha --json
```

Loads the recorded `ContextView` and renders it. `--json` prints the same facts
as the text view (`context_json`) with sorted keys and secrets redacted. Text
output follows `VERDICT_PLAIN`, `NO_COLOR`, and non-TTY.

| Flag | Description |
|---|---|
| `run` | Run ID or run directory |
| `--runs-dir RUNS_DIR` | Run directory root |
| `--node NODE` | Show one node id only |
| `--json` | Print the stable JSON projection |

Exit `0` when the view is shown, `2` when the arguments are invalid, `3` when
the run or node is not found.

### `verdict eligibility` — Show the eligibility ladder

```bash
verdict eligibility --frontier --json
```

| Flag | Description |
|---|---|
| `--gateway GATEWAY` | Gateway endpoint or identifier |
| `--scope SCOPE` | Comma-separated route prefixes to allow |
| `--prefer PREFER` | Provider preference |
| `--probe` | Probe lazily to reach `SELECTED` |
| `--reasoning` | Request reasoning-capable routes |
| `--frontier` | Request frontier-capable routes |
| `--provider-family FAMILY[,FAMILY]` | Only evaluate routes whose id prefix (before `/`) is listed, e.g. `cc,kr`; repeatable |
| `--json` | Print JSON |
| `--no-pager` | Never pipe human output through a pager |

Output is never truncated. `--json` returns every evaluated verdict plus
`filters` (active user filters), `evaluated_count` (= `len(verdicts)`), and a
`summary` whose `selected` equals the top-level `selected.route_id` and whose
`by_reached_stage` buckets sum to `evaluated_count`. Human output starts with a
`filters:` line, then lists every route: selected, then ranked/eligible, then
rejected grouped by failed stage. On a TTY it is piped through `$PAGER` (else
`less -R`).

The harness gate is the live gateway inventory (`GET /v1/models`, the same rows
the ladder discovers). Prime's `~/.prime/agent/models.json` is only a fallback.
With neither source available, every route is denied at `ENTITLED` with reason
`harness_inventory_unavailable` (fail-closed).

With `--probe`, the probe budget (8 per select) is spread round-robin across
providers inside each capacity class. A `payment_required`, `permission`, or
`authentication` probe failure sets a persisted `provider:<name>` cooldown. The
other routes of that provider are then skipped (`cooldown:provider`) without a
probe, in this select and in later ones. A 400 whose body says the id is "not
available in the active live catalog" is `unservable`, with a 6 h route cooldown.

### `verdict harness prime sync-models` — Sync Prime's OmniRoute model list

```bash
verdict harness prime sync-models --dry-run
verdict harness prime sync-models --gateway http://127.0.0.1:20128
```

Fetches the live `/v1/models` and rewrites only `providers.omniroute.models` in
`~/.prime/agent/models.json`. Existing per-model settings (for example
`thinkingLevelMap`) are kept. Before it writes, it copies the file to
`models.json.verdict-sync-<UTC stamp>.bak`. It prints the added and removed counts.

| Flag | Description |
|---|---|
| `--gateway GATEWAY` | Gateway base URL (default `$OMNIROUTE_BASE_URL`, then `:20128`) |
| `--dry-run` | Print the added/removed diff; write nothing |

### `verdict harness prime install-service` — Install the Prime registry sync timer

```bash
verdict harness prime install-service --dry-run
verdict harness prime install-service
verdict harness prime install-service --uninstall
```

Renders `verdict-prime-sync.service` and `verdict-prime-sync.timer` into
`~/.config/systemd/user/` (or `$XDG_CONFIG_HOME/systemd/user/`) from the installed
package. The service runs this interpreter with
`-m verdict harness prime sync-models`, with `WorkingDirectory` set to the
directory that holds the `verdict` package. The timer fires 2 minutes after boot
and then every 15 minutes. A unit that differs is replaced, and the old copy is
saved under `~/.verdict/service-rollback/`. It then runs `daemon-reload` and
`enable --now verdict-prime-sync.timer`, and restarts the timer when the timer
unit changed. It prints the plan as JSON.

| Flag | Description |
|---|---|
| `--dry-run` | Print the rendered units and plan; write nothing, run no `systemctl` |
| `--uninstall` | `disable --now` each unit whose file exists, then remove both files |

---

## Global Flags

| Flag | Description |
|------|-------------|
| `-h, --help` | Show help |

---

## Commands

### `verdict route` — Select and execute a qualified model

```bash
verdict route "your task prompt" [flags]
```

| Flag | Description |
|------|-------------|
| `--terse` | On success, output only the selected model; failures remain structured and explicit |
| `--criticality <level>` | `low` \| `medium` \| `high` \| `critical` |
| `--allow-offline` | Disable network discovery/probes; does not enable the legacy selector |
| `--allow-legacy-selector` | Explicit migration escape to the selector that predates the execution-path authority optimizer |
| `--json` | Print exactly one JSON document on stdout; diagnostics go to stderr. Exit 0 when a route decision is returned (with `--allow-offline` the decision is not executed: `"executed": false`); non-zero with an `error` field when there is none |

**Examples:**
```bash
verdict route "Write a Rust CLI tool" --terse
verdict route "Deploy to production" --criticality high
```

With a configured OpenAI-compatible provider, this command performs a completion rather than merely print a routing
forecast. `simulate` is the no-send forecasting command. For live OmniRoute
cheap-path execution, Verdict loads the current inventory, admits only named
free-tier identities on active providers, requires fresh prove-at-rest evidence,
runs a bounded confirmation probe, ranks the admitted set, compiles a bounded
provenance-aware context pack, and then sends `/v1/chat/completions`.

The output is intentionally explicit:

- `transport_outcome=not_sent` is not execution.
- An empty qualified intersection exits non-zero with `model=no_eligible_target`.
- Provider-reported model identity must match the selected identity; mismatch
  fails closed.
- HTTP success means only that transport succeeded. Quality remains `unknown`
  until a verifier records a quality outcome.

Use `verdict prove-at-rest once --allow-live-probe --json` to refresh the
health cache. `verdict prove-at-rest status --json` only reads that cache and
does not make network requests. Its output has a `capacity_source` key that says
where each route's capacity class came from: `identify_report` when the latest
identify report was read, `unavailable` when it was not. With `unavailable`, or
for a route the report does not list, the class reads as unknown. Reading it
never fails the command. When there is no health cache file, the command
returns `status: "empty"` without the key, because nothing is read. The cache
is not the selection ladder's state file; selection order is unchanged. See
[health-cache.md](guides/health-cache.md).

### `verdict run` — Execute through the route path

```bash
verdict run "Summarize the current diff" [--terse] [--criticality low|medium|high|critical]
```

`run` is the live alias of `route`, but it does not expose the route command's
offline or legacy-selector migration flags.

---

### Eligibility ranking and freshness

There is no standalone `verdict explain` command. Use `verdict models`,
`verdict inspect`, and `verdict prove-at-rest status --json`
to inspect selection, exclusions, and evidence freshness.

---

### `verdict models` — List available models

```bash
verdict models [flags]
```

| Flag | Description |
|------|-------------|
| `--json` | Output machine-readable JSON |

---

### `verdict metadata` — Core model metadata store

Independent of OmniRoute. See [`guides/model-metadata-store.md`](guides/model-metadata-store.md).

```bash
verdict metadata refresh [--json]
verdict metadata show [--json]
verdict metadata lookup <omniroute_id> [--requires tools,vision,structured,context] [--json]
```

| Subcommand | Description |
|------------|-------------|
| `refresh` | Fetch models.dev + LiteLLM into `~/.verdict/model-metadata.json` |
| `show` | Summarize the on-disk store |
| `lookup` | Join one OmniRoute id; unmapped/required-unknown → named drop |

| Flag | Description |
|------|-------------|
| `--store <path>` | Store path |
| `--mapping <path>` | Explicit OmniRoute → models.dev map |
| `--models-dev-api-file <path>` | Offline models.dev `api.json` |
| `--litellm-file <path>` | Offline LiteLLM JSON |
| `--requires <caps>` | Lookup: comma-separated required caps |

---


### `verdict ui` — Launch the Streamlit analytics dashboard

```bash
verdict ui
```

Requires Python 3.11 or newer and the dashboard extras (`pip install "verdict-core[dashboard]"` or
`"verdict-core[all]"`). On Python 3.10 these extras omit Streamlit and Pillow;
core Verdict remains supported, but `verdict ui` exits with an upgrade message.
The dashboard reads `$VERDICT_HOME/verdict-decisions.jsonl` (a legacy
`./verdict-decisions.jsonl` is still read when the state-directory log does not exist) and joins it to `verdict-outcomes.jsonl` beside it. Spend is
shown only from those post-execution outcome receipts; any per-model price
assumption is an opt-in view explicitly labelled *synthetic* and is never
presented as measured spend.

#### Outcome receipts (`verdict-outcomes.jsonl`)

The decision log is written *before* the upstream call and therefore cannot
know what an execution cost. `verdict serve` writes one **outcome receipt**
per upstream attempt after the gateway answers, to a sibling file derived from
`log_path` (`verdict-decisions.jsonl` → `verdict-outcomes.jsonl`;
`custom.jsonl` → `custom-outcomes.jsonl`). Records join to decisions on
`request_id`. When a request has several attempts, the highest `attempt` is
the one the client received (identity, status), but **measured spend sums
every billed attempt** — a retry the gateway charged for is still money spent
serving that decision. A client-supplied `request_id` that appears on more
than one decision row is ambiguous: its receipts are excluded from measured
spend rather than credited to each row. The dashboard never offers an outcome
log as a decision log.

| Field | Source | Notes |
|-------|--------|-------|
| `record` | constant `"outcome"` | distinguishes rows from decision records |
| `schema_version` | constant `1` | |
| `request_id` | the decision's `request_id` | join key |
| `attempt`, `surface`, `status_code` | serve path | `surface` is `chat` or `responses` |
| `completed_with`, `completed_with_source` | `X-OmniRoute-Model` header, else the attempt's model | source is `header` or `attempt.model` |
| `execution_id` | `X-OmniRoute-Request-Id` | `null` when absent |
| `observed_cost_usd`, `cost_source` | `X-OmniRoute-Response-Cost` **only** | `null` when the header is absent — unmeasured, never `$0`; never estimated from a model name |
| `observed_tokens_in/out/total`, `tokens_source` | `X-OmniRoute-Tokens-In/Out`, else body `usage` (`prompt_/completion_tokens` for Chat Completions, `input_/output_tokens` for Responses) | token counts never become a price |
| `cache_hit` | `X-OmniRoute-Cache-Hit` | `null` when absent; does not read `X-OmniRoute-Cache` |
| `omniroute_anomalies` | `X-OmniRoute-Cache`, `-Cache-Hit`, `-Compression`, `-Emergency-Fallback` | names only (`cache_hit`, `compressed`, `emergency_fallback`), never header values; `[]` when every marker is absent or carries its safe value. Matching fails closed (see the `omniroute-evidence-safety` spec). Recorded, not enforced: the relay still returns the reply |

The relay also writes `omniroute_anomalies` into the request's evidence
outcome event (`outcome_event.details`, readable through
`GET /v1/route/explain`) for the attempt whose reply the client received.

Streamed responses contribute headers only (the body is not buffered), so
their token counts come from headers or are `null`. Writing a receipt never
raises; if `log_path` is empty nothing is written.

---


### `verdict serve` — Launch FastAPI microservice

```bash
verdict serve [flags]
```

| Flag | Description |
|------|-------------|
| `--host <ip>` | Host (default: 127.0.0.1) |
| `--port <n>` | Port (default: 8000) |
| `--dev` | Enable hot-reload development mode |

---

### `verdict detect` — Detect available LLM providers

```bash
verdict detect
```

Scans for local providers (Ollama, LM Studio, etc.) and configured API keys.

---

### `verdict probe` — Run 1-token liveness probe

```bash
verdict probe <model_id> [<model_id> ...] --allow-live-probe [--json]
```

Network probes require the explicit `--allow-live-probe` consent flag.

---

### `verdict identify` — Passive availability, supply and task pools

```bash
verdict identify --passive --json                 # read-only; zero model calls
verdict identify --passive --json --save-report   # also writes $VERDICT_HOME/identify-latest.json (0600)
verdict identify --screen --allow-live-probe --max-per-provider 1 --max-routes 8 --json
verdict identify --screen --allow-live-probe --capacity free --max-per-provider 2 --max-routes 8 \
  --max-capability-tier 2 --json                  # only routes the frontier planner can admit
verdict identify install-service [--dry-run]      # passive and six-hourly screen timers
```

Passive mode makes at most seven bounded GETs to OmniRoute and no POST, write or
model call. Five management reads under `/api` (`providers`,
`resilience/connections`, `usage/provider-limits`, `resilience/model-cooldowns`,
`providers/health-matrix`) use the management credential. `/v1/models` and
`/v1/auto-combo/auto/candidates` use the inference API key; without that key both
slots are unavailable and are not fetched. A failed or malformed source is listed in
`source_errors`. Passive mode reads tool proof from `health-cache.json` without
writing it; an unreadable cache gives `tool_proof_error: health_cache_unavailable`.
Schedules and screen bounds: [identify-maintenance.md](guides/identify-maintenance.md).

Use `verdict identify --passive --community-roster --json` to compare the
current `free-coding-models` revision with the configured gateway. This adds
bounded public source reads, but no model requests. The `roster` entries keep
unmatched models visible, including models not registered on a configured
provider. `route_evidence` separates recorded liveness and tool proof from
capacity labels.

With `--screen`, `--community-roster` narrows the existing bounded probe to
matching reachable routes, oldest evidence first, including routes of
`unknown` capacity. A billing refusal is skipped while it is still negative
and screened again once that window expires. For connections that cannot
incur per-token charges, `--assume-unmetered-connections` permits probing a
route otherwise excluded **only** by the installed classifier's positive
catalog price rule. The flag does not relabel routes or override an explicit
`--capacity` filter. A screen result is capability evidence, not dispatch
authority or proof of a completed coding task.

`--max-capability-tier N` (0 = frontier to 3 = small; `--screen` only) skips,
without a probe, every route whose capability tier is unknown
(`skipped_unknown_tier`) or above N (`skipped_capability_tier`). The tier is
the eligibility ladder's own rule, and skipped routes take no slot of
`--max-routes` or `--max-per-provider`. Each screen row reports
`capability_tier`, `supports_tools` and `context_window` (`null` when unknown).

`--min-context-tokens N` and `--require-tools` (`--screen` only) skip, without
a probe, every route whose context window is unknown or below N tokens, or
whose tools support is not known to be true (`skipped_task_floor`). Like the
tier skip, these routes take no cap slot, and an unknown fact never meets the
floor.

`--max-per-pool N` (`--screen` only) probes at most N routes per backend pool,
in addition to `--max-per-provider`. Prefixes that share one quota are one
pool: `agy/*` with `antigravity/*`, and the `:free` routes of `kc`, `kilocode`
and `openrouter`. Pools are covered breadth-first: every pool gets its first
probe before any pool gets a second, in the screen's usual order inside a
pool. A route left out by this cap is `skipped_pool_cap` (`stopped_reason`
`pool_cap` when no other cap was reached), and each row reports
`backend_pool`. These options only remove routes from the probed set or change
which route is probed first. Without them they change nothing.

`--report-file PATH` (`--screen` only) also writes the screen report, the same
JSON as `--json`, to PATH. The parent directory is created, and the file is
replaced whole so a reader never sees a half-written report. If PATH cannot be
written the screen prints `warning: could not write screen report to ...` on
stderr and its exit status does not change. It is an error without `--screen` or
with any service subcommand (`install-service`, `uninstall-service` or
`register-webhook`). The installed screen service passes
`--report-file ~/.verdict/screen-report.json`; each run overwrites it.

Each report row has `recovering`: true when the route's agentic check failed and
it has not yet passed twice (FREE and unknown-capacity routes only; see
[Agentic recovery after a failure](CONFIGURATION.md#agentic-recovery-after-a-failure)).
A recovering route is probed even when its last pass is fresh. The report count
`recovering_not_reached` is the number of recovering routes that got no probe
this run, for any reason it was skipped: a negative entry, no tool support, a
billing refusal, an empty bucket, a stopped provider, a cap, a back-off, a rate
limit, the wall budget, or a lock timeout. A recovering route that was probed
and failed again is not counted.

The screen also learns from its own results (`evidence-driven-screening`,
decisions 2 to 4; no option turns it on). It only skips and orders probes: no
route becomes eligible, healthy or proven because of it, and a route is still
usable only through its own tool proof.

- A route whose catalog row does not declare `tool_calling: true` is not probed
  and is reported `skipped_no_tools` (a probe could not make it usable for work
  that needs tools). It takes no cap, alias or pool slot. A route with no
  catalog row at all is still probed, and so is a route with a pending rescreen
  request: acceptance asked for that exact route to be proved again, and only a
  probe consumes the request. `--require-tools` keeps `skipped_task_floor`.
- Every probe is recorded per provider (the catalog row's `owned_by`) for seven
  days in `screen-record.json`, beside the health cache. A pass, a tool
  failure, `catalog_stale` (the provider does not serve the model) and
  `not_found` count. A rate limit, a timeout, an upstream 5xx, a refusal before
  any upstream call, an auth or billing refusal and an identity mismatch are
  recorded and do not count. A provider with at least 8 counted results and no
  pass is `skipped_backoff`, except for one probe per 24 hours; a pass ends it.
  The numbers are `BACKOFF_MIN_COUNTED_RESULTS`, `RECORD_WINDOW` and
  `BACKOFF_PROBE_INTERVAL` in `verdict/screen_record.py`. An unreadable record
  file counts as empty (the screen probes as before) and is named in the report.
- Order: routes the passive check admits (`available_routes`); then other
  routes of a provider with a pass in the window; then the rest. Inside a group
  the provider's pass rate (passes over counted results; none counts as 0) comes
  first, then the rating as before. While the last group is not empty, one probe
  in eight (`THIRD_GROUP_PROBE_SHARE`) goes to it. A rescreen request no longer
  moves a route ahead. A `--community-roster` screen keeps its oldest-evidence
  order.
- The JSON report carries `provider_record`: per provider, `passes`,
  `counted_results`, `probes`, `by_kind`, `pass_rate` (`null` when nothing
  counted), `backed_off` and `last_probe_at`, plus `error` (`null`, or
  `unreadable`, `invalid_entries_dropped`, `unwritable`).

The candidate pool is OmniRoute's live view: active connections with valid
credentials, decorated with breaker state, connection cooldown, model lockout and
this key's exclusions. A candidate row is usable only when it is reachable, not
excluded, breaker `CLOSED`, not cooling down, not locked and has no free-access
exclusion. A missing or odd field makes the row not usable.

Report keys added to the existing passive report:

| Key | Content |
|---|---|
| `supply` | `complete` (false while any gap is named), `unknowns` (sorted named gaps, for example `candidates_source_unavailable`, `connections_without_live_candidates:<provider>`, `limits_not_reported:<connection id>`, `noauth_candidates:<provider>`, `account_identity_not_reported`), `providers` (per provider: connections, usable connections, catalog routes, live candidates, live reachable, traffic routes, traffic-proven and tool-proven routes, `by_capacity`, `limits` and `cooldowns`), `totals` (including `connections_with_limits` and `cooldown_count`), and `layers` (`catalog`, `live`, `tool_proof` counts; `task_performance` is `not_measured`). A limit names the connection, window, scope, state, remaining percent and reset time. A cooldown names the model, remaining milliseconds and matched routes. A missing limit source names `source_unavailable:limits` and reports no per-connection gap. Accounts are reported as connection ids only. |
| `task_pools` | One entry each for `research`, `specification`, `implementation`, `review` and `integration`, with `task_family`, `metric`, `eligible`, `fallback`, their counts and `*_by_capacity`. Also `blocked_by_reason`, `order` and `dispatch_authorized: false`. |

Pool admission comes before ordering. A route must be in the catalog, live
reachable, on a provider with a usable connection, not cooling down, and its latest
traffic status must not be 401, 403 or 404. Admitted routes with fresh tool proof
(for the route or an alias of the same backend model) are `eligible`. Admitted
routes without it are `fallback`: probation that needs bounded qualification, never
dispatch-authorized. Other routes are only counted in `blocked_by_reason`. Both
lists are ordered by task rating strongest first (unknown last), then route id.
Capacity class is a membership filter only (`--capacity`), never an order key.
Routes with the same backend model collapse to the first row, which lists the
others in `aliases`.

`verdict doctor` adds the pool summary to its "Identify passive report" row when the
saved report has `task_pools` and `supply`:
`implementation pool eligible N (free F), fallback M; supply complete false, U unknowns`.
Older saved reports keep the old text. The summary never changes the row status.

---

### `verdict suggest` — Review intelligence suggestions

```bash
verdict suggest [flags]
```

---

### `verdict doctor` — Scan & repair config/connectivity

```bash
verdict doctor [flags]
```

| Flag | Description |
|------|-------------|
| `--fix` | Auto-fix issues |
| `--json` | Output a machine-readable report |
| `--preflight-timeout SECONDS` | Bound the documentation preflight (default `120`; `0` = unbounded) |

Text mode prints progress lines on stderr before and during the documentation
preflight (`checking documentation memory (may take a while)...`, then
`checking documentation source <id>...` and, under `--fix`,
`ingesting N/M documents (<source>: <path>)...`). `--json` prints no progress,
so stdout stays pure JSON. The deadline is checked between documents and never
interrupts a write. A preflight that hits the deadline reports
`documentation_preflight.timed_out: true`, status `blocked`, and an issue that
names `--preflight-timeout`. It is never reported as ready.

Exit code: `0` when the host is healthy, `1` when unresolved issues remain
(after `--fix` has been applied, if used). Text and `--json` modes run one
shared diagnostics collector (`_collect_doctor_diagnostics` in
`verdict/cli.py`), so they report the same `issues` and `warnings` and agree
on exit code for the same host state. Text mode renders the result; `--json`
serialises it (`status`, `issues`, `warnings`, `repaired`, `sections`,
`documentation_preflight`, `gateway_lifecycle`, `shared_memory`,
`capability_bootstrap`, `runtime_health`).

`gateway_lifecycle` reports gateway readiness as a named state
(`not_required`, `already_ready`, `started`, `failed_to_start`, `unhealthy`)
with the remediation for an unready gateway. `doctor` is report-only here: it
probes at most once and never starts, stops or reconfigures a gateway, and the
section does not change the exit code. The probe carries the gateway API key when
one is configured, so an auth-protected gateway is reported as healthy rather
than unhealthy; a rejected credential is `gateway_auth_failed`. To make the gateway ready, set
`VERDICT_ENSURE_GATEWAY=true` for CLI execution or
`VERDICT_SERVE_ENSURE_GATEWAY=true` for `verdict serve`, and configure
`gateway_start_command` (see [CONFIGURATION.md](CONFIGURATION.md)). Verdict
never guesses a start command.

Issues (exit `1`):

- `verdict.yaml` missing, invalid YAML, or not a mapping.
- No `primary_model`; `providers` not a mapping.
- Literal secret (`sk-` / `api_key`) in a provider `base_url`; duplicate provider `base_url`.
- No `schema_version` (fixed by `--fix`).
- Legacy `config.yaml` (renamed by `--fix`), or both `config.yaml` and `verdict.yaml` present.
- No gateway URL, or gateway `/api/health` unreachable / not HTTP 200. On an
  old config with no `gateway_url`, `--fix` writes `gateway_url` only when
  exactly one healthy local gateway is detected (ports 20128/20129/20132). It
  also stores the same URL as `OMNIROUTE_BASE_URL` in the credentials store if
  that entry is missing. When no gateway or more than one is found, the issue
  stays.
- Malformed `OMNIROUTE_BASE_URL` (expected `http://host:port`, no trailing slash); `OPENAI_API_KEY` without the `sk-` prefix.
- Duplicate OmniRoute provider nodes; unreachable provider nodes.
- Missing required credential.
- Documentation preflight did not pass, unless it is network-only (see below),
  or timed out (`--preflight-timeout`).
- Installed services: the identify and hourly acceptance timers
  missing, inactive or failed; a failed or stale metadata refresh. Each row
  ends with its repair (`verdict identify install-service`,
  `verdict acceptance install-service`, `verdict metadata install-service` or
  `verdict metadata refresh`). Doctor does not query the optional Prime sync timer or service.
- An `index.lock` in the installed-main worktree: 600 s or older is an issue, younger is a note.
  The row gives the path and age, names every visible thread with the lock open (`pid P tid T ('command')`).
  If none are visible, it says `no holder found`. Neither Verdict nor the suggested
  `fuser` and `lsof` checks can prove absence. Do not remove the lock; coordinate with the operator.
  A directory or other non-regular entry is reported as a note, without borrowing its age or holders. If the entry is replaced, doctor rescans the replacement and reports only its own age, holders and severity.
  If it mutates in place or repeated replacements do not stabilize, doctor gives a note requesting a retry,
  without age, holders or check commands; a confirmed absence is reported as vanished and inspection errors
  are distinguished from absence. A symlink (even dangling) is reported without following its target.
  Doctor never suggests a repair for the lock or removes it.
- Host prerequisites, each with `repair: <command>`, which text mode prints as
  `Repair:`: `ocr` missing, a different version, or a SHA-256 that is not the
  `verdict.ocr_release` pin (`verdict setup --apply --allow host.ocr`);
  `verdict-serve.service` not installed (`--allow host.serve`), inactive
  (`systemctl --user enable --now verdict-serve.service`) or active without
  answering `http://127.0.0.1:8000/health`, or with a probe that raises
  (`systemctl --user restart verdict-serve.service`); `~/.prime/agent/models.json`
  missing (`--allow host.prime-registry`), without `providers.omniroute` or
  without models (`verdict harness prime sync-models`).

Warnings (exit unaffected):

- Rows with state `warning`: the metadata refresh timer not installed
  (explicit opt-in; `verdict metadata install-service` or `verdict setup
  --apply`).
- `missing_mcp_config` (no `./.mcp.json`; `--fix` creates it).
- Memory bridge: `missing_memory_db`, `missing_memory_db_file` (`--fix` creates
  `~/.verdict/` and initializes `memory.db`).
- Documentation preflight network-only failure: `missing == 0`, `stale == 0`,
  `orphaned == 0`, and every error is a `resolve`/`inventory` fetch error that
  contains `rate limit`, `HTTP Error 429`, `URLError`, `timed out`,
  `Connection refused`, or `Name or service not known`. A bare
  `HTTP Error 403` (for example `Forbidden`) is an issue; a 403 counts as
  network-only only when the same error also says `rate limit`.

Text mode may prompt to delete duplicate OmniRoute nodes; `--json` never prompts.

---

### `verdict check` — Validate config syntax

```bash
verdict check
```

---

### `verdict setup` — Interactive setup wizard

```bash
verdict setup
verdict setup --dry-run --json          # classic mutation-free plan; never probes the host
verdict setup --recommended             # bootstrap plan, host prerequisites included; no changes
verdict setup --apply --yes             # interactive: apply the shown plan
verdict setup --apply --non-interactive --allow host.serve   # headless: only named actions
```

APPLY is consent-gated: interactive runs need `--yes` (or the plan prompt);
`--non-interactive` runs apply only the provider or action ids named with
`--allow`. All-scope plans and APPLY include these host prerequisites, one
action each, planned only when the host is missing or differs from it:

| `--allow` id | What APPLY does (existing installer reused) |
|---|---|
| `host.ocr` | Downloads the open-code-review release pinned by `OCR_VERSION`/`OCR_SHA256` in `verdict/ocr_release.py` (shipped in the package; `.github/workflows/certify-rehearsal.yml` reads the same values), checks its SHA-256, and only then installs it at `~/.local/bin/ocr`. A mismatch installs nothing. |
| `host.metadata` | Runs `verdict metadata refresh --include-p1` when the Core metadata store is missing, then `verdict metadata install-service` (six-hour timer). |
| `host.acceptance-timer` | `verdict acceptance install-service` (hourly). |
| `host.identify-timers` | `verdict identify install-service` (passive and screen timers). |
| `host.docs-refresh-timer` | `verdict memory docs --install-service` (six-hourly `verdict memory docs --fix`; renews project documentation with under 12 hours left, no model calls). |
| `host.serve` | Writes `~/.config/systemd/user/verdict-serve.service` (`127.0.0.1:8000`, `WorkingDirectory=%h`, `EnvironmentFile=%h/.config/verdict/serve.env`) and the 0600 env file with `LLMGATE_AUTH_TOKEN` and `VERDICT_RECEIPTS_DB`, then `systemctl --user enable --now` and waits for `/health`. The env file does **not** carry the gateway key: provision it separately (`OMNIROUTE_API_KEY` / `VERDICT_OMNIROUTE_API_KEY`, `~/.config/verdict/omniroute-api-key` mode 0600, or `verdict credentials set OMNIROUTE_API_KEY`) or `verdict serve` exits 2 before binding without one. An active unit that does not answer `/health` is planned again and restarted. An exported, stored or env-file token is reused; otherwise one is generated with `secrets.token_urlsafe` and saved to the credential store. Values are never printed. Replaced files are copied under `$VERDICT_HOME/service-rollback/`. |
| `host.prime-registry` | Only when `~/.prime/agent/models.json` is missing: creates `providers.omniroute` (`baseUrl` = gateway + `/v1`, `api: openai-completions`, `apiKey` = the env var name `OMNIROUTE_API_KEY`), then runs `verdict harness prime sync-models` and `verdict harness prime enable` (which waits for serve's `/health`). |

Scoped runs (`verdict setup gateways|harnesses|intelligence`) do not include
host prerequisites. `verdict setup --rollback` lists host actions as
`manual_undo_required` with their uninstall command instead of claiming a
rollback.

---

### `verdict stats` — View routing analytics

```bash
verdict stats [flags]
```

| Flag | Description |
|------|-------------|
| `--log_path <path>` | Decision log to summarize |

---

### `verdict benchmark` — Run reproducible benchmark

```bash
verdict benchmark [flags]
```

| Flag | Description |
|------|-------------|
| `--fixture <path>` | Benchmark fixture |
| `--runs <n>` | Number of runs |

---

## `scripts/prime_supervisor.py` — Autonomous controller supervisor

```bash
python scripts/prime_supervisor.py [flags]
```

Runs the Prime controller in automatic mode: selects a controller via live
Verdict admission, launches it, and restarts within the retry budget on failure.

| Flag | Description |
|------|-------------|
| `--repo REPO` | Git repository root (default: `.`) |
| `--state-dir STATE_DIR` | Durable state directory (default: `<git-common-dir>/verdict-prime`) |
| `--prime PRIME` | Prime agent name (default: `prime-agent`) |
| `--provider PROVIDER` | Explicit provider override (requires `--model`); omit for automatic mode |
| `--model MODEL` | Explicit model override (requires `--provider`); omit for automatic mode |
| `--scope SCOPE` | Comma-separated controller route-prefix allowlist, e.g. `cc/,kr/`. Hard admission boundary: only admitted routes whose id starts with one of these prefixes are eligible. Empty means all admitted routes are eligible. The env var `VERDICT_CONTROLLER_ROUTE_PREFIXES` is an alternative; `--scope` takes precedence when both are set. |
| `--story STORY` | Story identifier (required when `VERDICT_MULTI_STORY=on`) |
| `--idle-seconds N` | Idle timeout in seconds (default: `600`) |
| `--timeout N` | Overall timeout in seconds (default: `3600`) |
| `--max-restarts N` | Controller restart budget (default: `2`) |

---

## Environment Variables

| Variable | Description |
|----------|-------------|
| `XDG_CONFIG_HOME` | Config root; Verdict reads `$XDG_CONFIG_HOME/verdict/verdict.yaml` when set |
| `OMNIROUTE_BASE_URL` | OmniRoute endpoint |
| `LLMGATE_PRIMARY` | Primary model (legacy) |
| `LLMGATE_INTELLIGENCE_PROFILE` | Intelligence profile |
| `LLMGATE_LOG_PATH` | Decision log path |
| `VERDICT_RECEIPTS_DB` | Durable SQLite receipt database; required for authenticated API mode |
| `VERDICT_CONTROLLER_ROUTE_PREFIXES` | Comma-separated controller route-prefix allowlist for `prime_supervisor.py` (e.g. `cc/,kr/`). `--scope` takes precedence when both are set. Empty means all admitted routes are eligible. |
| `VERDICT_WORKER_ROUTE_PREFIXES` | Comma-separated worker route-prefix allowlist for `verdict orchestrate` and the worker runtime. |

---

## Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | General error |
| `2` | Invalid arguments |
| `3` | Config / usage error |

The CLI raises `SystemExit(1|2|3)` only. There is no shipped exit code `4` or `5`.
Empty eligibility is reported in the receipt / command output and typically exits
non-zero via the general error path rather than a dedicated code.


### Documentation preflight

Documentation preflight inventories only the current project's authoritative
docs. It does not require external checkouts, root/ref settings, or network access.
Use `verdict memory docs --fix` or `verdict doctor --fix` to ingest local docs.
A fresh memory database still needs ingestion; real missing/stale docs fail closed.

The public `runtime status`, `runtime explain`, and `runtime reconcile` commands
remain available. Default service specifications are empty. With no managed
services, `runtime reconcile --apply` is a deprecated no-op: it prints
`no managed services configured`, exits 0, and does not inspect or signal
processes. Existing `--plan`, `--apply`, `--yes`, `--service`, and `--json` flags
remain accepted. Explicitly supplied service contracts retain identity, scope,
locking, and consent checks.

`memory setup --tools` and `hook configure --tools` remain accepted. A removed tool selection is
a deprecated no-op and is not auto-detected. Existing `.claude-flow` files are
not read, changed, or deleted by Verdict.
