# Definition-of-done closeout

`verdict closeout` proves a merged story on the real setup, then assembles the evidence file that
[AGENTS.md](../../AGENTS.md#definition-of-done) asks for. A person confirms the result. The command
never writes to the repository and never writes a confirmation.

This is story 1 of 3 of change `dod-closeout-command`. The design is in
[`proposal.md`](../../openspec/changes/dod-closeout-command/proposal.md),
[`design.md`](../../openspec/changes/dod-closeout-command/design.md) and
[`specs/dod-closeout/spec.md`](../../openspec/changes/dod-closeout-command/specs/dod-closeout/spec.md).
The code is `verdict/closeout/`. For stories 2 and 3, see [What is not built](#what-is-not-built).

## Commands

```text
verdict closeout run [--story STORY]
verdict closeout status [--json]
verdict closeout reset STORY
```

| Command | What it does |
| --- | --- |
| `run` | For each declared story (or only `--story`), checks the installed main, finds the merge commit, runs at most one cycle, then builds a draft if one is due. |
| `status` | Prints each story's state. It is read-only: it takes no lock, checks no identity, starts no process and writes no file. |
| `reset STORY` | Records a person's decision to try again after `needs_person` (see [States](#states)). |

`run` and `reset` check the installed main first and then take the lock. `status` reads declarations from
the `proof/closeout/` directory of the code that is running.

Real output of `status` against an empty `VERDICT_HOME`, with the pilot declaration present:

```text
$ verdict closeout status
remove-ref-docs-sync: not_started
$ verdict closeout status --json
{
  "stories": [
    {
      "failed_cycles": 0,
      "loaded": true,
      "reason": null,
      "refusals": [],
      "seq": null,
      "state": "not_started",
      "story": "remove-ref-docs-sync",
      "until": null
    }
  ]
}
```

The `VERDICT_HOME` directory stayed empty. `status` created nothing.

## What one `run` does, in order

For each story, `run` does these steps in this order:

1. **Identity of installed main.** The running code must be the working directory of the
   `verdict-acceptance.service` unit (its `WorkingDirectory=`). `HEAD` must be a full 40-hex SHA, and `git status --porcelain
   --untracked-files=all` must show nothing. Otherwise the whole command stops with exit 2 and
   writes nothing.
2. **Withdraw a stale draft.** If the declaration changed since the offered draft was built, the draft
   moves to `withdrawn/<seq>/` before the merge lookup and before any story command starts.
3. **Merge commit.** `gh pr view <pr> --json state,mergeCommit` (30 seconds), unless a `merge` ledger
   entry for this PR already holds it. The answer is cached as a `merge` ledger entry only when the PR
   is `MERGED` and the commit is a 40-hex SHA.
4. **One cycle**, only if the story is in `needs_first`, `needs_fresh` or `waiting_checks`. Just before
   it, and only then, the merge commit must be an ancestor of installed `HEAD`
   (`merge_commit_not_installed` or `merge_commit_not_ancestor` skips the cycle). The cycle
   runs, in this order:
   1. each acceptance **item**, in declaration order (`item-1`, `item-2`, ...);
   2. **`doctor`**, which is `verdict doctor --json` (180 seconds). It fails with `doctor_not_green` on
      any non-zero exit;
   3. **`on_main`**, only while no `on_main` has passed under the current declaration.
5. **Draft**, if the story now needs one (see [Drafts](#drafts-and-confirmation)).

Every step of a cycle runs even when an earlier one fails. A step that cannot start is recorded as a
`skip` and the cycle counts as `incomplete`, not `failed`.

### Merge lookup skips

| Reason | State | Exit |
| --- | --- | --- |
| `pr_not_merged`, `merge_commit_not_installed` | `waiting_install` | 0 |
| `lookup_timeout`, `lookup_failed`, `lookup_malformed` | `waiting_install` | 1 |
| `merge_check_failed`, `merge_commit_not_ancestor` | `refused` | 1 |

`status` reports the newest of these skips for the declared `pr` while no cycle has run since, so it
agrees with what `run` last said. A skip of another `pr` is ignored.

An error in one story's ledger or files does not stop the others. `run` names it and goes on to the next
story, and the exit code is 1: `ledger_corrupt` with the `seq` of the bad entry, or `refused` with
`path_refused` (the write helper refused the path) or `io_error` (the operating system failed).

### `on_main`

`on_main` reads the merge commit's checks with two `gh api` GETs (60 seconds each). It does not use
`gh pr checks`.

1. `repos/{owner}/{repo}/branches/main/protection/required_status_checks`, to learn which checks are
   required. This read needs admin rights on the repository.
2. `--paginate` over the check runs of the merge commit.

| Result | Reason |
| --- | --- |
| failed | `on_main_not_green`, `required_checks_unknown`, `on_main_read_failed` |
| pending | `on_main_pending` |
| failed after 24 hours pending | `on_main_wait_exceeded` |

### How commands are started

Story commands start with `shell=False`, in the installed main, in their own process group, with stdin
closed. The installed main's interpreter runs `-m verdict <argv>`. The environment drops
`VERDICT_LIVE_SMOKE`, `VERDICT_PREPUSH_SKIP`, `PYTHONHOME`, `PYTHONPATH` and `PYTHONSAFEPATH`, and sets
`PYTHONDONTWRITEBYTECODE=1`. Output is capped at 1 MiB. Before it is judged, stored or hashed, output is
scrubbed: credentials are redacted, `$HOME` becomes `~` and `/home/<name>` becomes `/operator`. An item
passes when it exits with the expected code, its `expect` text appears, and its `real_state_marker`
appears.

## What it writes, and where

The closeout home is `$VERDICT_HOME/closeout`, which is `~/.verdict/closeout` when `VERDICT_HOME` is
unset. Directories are mode 0700 and files 0600. Every write goes through one helper that refuses an
absolute path, `..`, anything that resolves outside the closeout home, a symlink at any point on the
path, a file with other hard links, and anything that is not a regular file (a FIFO or a device, for
example).

```text
closeout/
  .lock                                         the lock
  <story>/
    ledger.jsonl                                the record of everything that happened
    runs/<seq>-<step>.txt                       scrubbed output of one step, e.g. 3-item-1.txt
    runs/<seq>-on_main-required.txt             on_main also stores the required-checks read
    draft/docs/proof/dod/<story>.json           the draft evidence file
    draft/docs/proof/dod/<story>/<seq>-<step>.txt   the outputs it cites, byte for byte
    rejected/<n>/                               a candidate the draft check refused
    withdrawn/<draft seq>/                      a draft whose declaration changed
    report.md                                   a human summary
```

- **`ledger.jsonl`** is a hash chain. Each entry carries `seq`, `prev`, `kind` and `sha256`, and the
  chain is verified on every read. A broken chain puts the story in `ledger_corrupt`. The kinds are
  `merge`, `first`, `fresh`, `skip`, `reset`, `draft` and `withdraw`. A step is recorded as
  `first` until a cycle has passed, and as `fresh` after that.
- **`runs/`** holds the scrubbed output for each step.
- **`draft/`** holds a draft that passed the draft check and was offered.
- **`rejected/`** holds a candidate the draft check refused, with `checker-output.txt` and the skip
  reason `draft_rejected`. A leftover `draft/` found at the start moves to `rejected/leftover-<n>`.
- **`withdrawn/`** holds a draft taken back because the declaration changed.
- **`report.md`** exists only for a story that has a draft, a withdrawal or a rejection in its history.
  It is rewritten on every run and lists failed and voided runs, which the evidence schema has no place
  for.
- **`.lock`** is a non-blocking exclusive `flock`, held for the whole of `run` and `reset`.

Nothing is pruned.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Every story progressed or is waiting. |
| 1 | Anything else: a failed or incomplete cycle, `needs_person`, `draft_invalid`, `ledger_corrupt`, a refused declaration or merge, an unknown `--story`, or a `reset` that recorded nothing. |
| 2 | Refused installed-main identity. Nothing was written. Stderr: `closeout: refused identity (<reason>): <detail>`. |
| 3 | Another invocation holds the lock. Stderr: `closeout: another invocation holds the lock`. |

`status` always exits 0. Identity reasons are `installed_main_unknown`, `not_installed_main`,
`installed_sha_unrecorded` and `installed_main_dirty`. For a refused declaration `run` prints
`<story>: refused (<field>: <reason>)` and goes on with the other stories.

## States

`status` derives the state from the ledger. A state line looks like
`<story>: <state> (<reason>) until <time> draft=stale`.

| State | Meaning | Exit |
| --- | --- | --- |
| `not_started` | The ledger has no entries. | 0 |
| `waiting_install` | The PR is not merged yet, or its merge commit is not in installed main. | 0 (1 on a failed lookup) |
| `needs_first` | No cycle has passed under the current declaration. The next `run` starts one. The reason is `declaration_changed` when the story has cycles under another declaration. | 0 (1 if the last cycle failed or was incomplete) |
| `waiting_checks` | No cycle has passed yet and the latest is pending on `on_main`. Waits until the wait's start plus 24 hours. The next `run` runs a cycle again. | 0 |
| `waiting_window` | A cycle has passed. A second cycle may not run before the first passing cycle's time plus `freshness_window_hours`. | 0 |
| `needs_fresh` | The window has passed. The next `run` runs the second cycle. | 0 (1 if the last cycle failed or was incomplete) |
| `needs_draft` | A later cycle passed after the first. A draft is due. | 0 |
| `draft_invalid` | The draft check refused the candidate. A new draft is tried only when the installed `HEAD` differs from the one recorded in the rejection. | 1 |
| `awaiting_confirmation` | A draft is offered. A person must act. | 0 |
| `needs_person` | Three failed cycles. The command stops trying. | 1 |
| `ledger_corrupt` | The hash chain does not verify. | 1 |
| `refused` | The declaration was refused. | 1 |

What moves a story:

- A passing cycle moves `needs_first` to `waiting_window` (or `waiting_checks` while `on_main` is
  pending), and a second passing cycle after the window moves `needs_fresh` to `needs_draft`.
- A successful draft check moves `needs_draft` to `awaiting_confirmation`. A refusal moves it to
  `draft_invalid`.
- A failed cycle counts toward three. Only failures after the latest `reset` count. The third moves the
  story to `needs_person`.
- **`reset`** applies only in `needs_person`. It appends a `reset` entry; history is kept and the failed
  count restarts. In any other state it records nothing and exits 1 with reason `not_needs_person`.
- Changing the declaration changes its fingerprint. The fingerprint covers `pr`,
  `freshness_window_hours`, and for each item the `criterion`, the canonical command, `expect`,
  `expect_exit_code` and `real_state_marker`. It leaves out `timeout_seconds`, `author`,
  `stays_true_job` and `openspec`. A new fingerprint puts the story back in `needs_first` and withdraws
  an offered draft. `status` marks such a draft `draft=stale` until the next `run` withdraws it.

## The allowlist

A declaration names commands as `argv`, and each must match `ENTRIES` in
`verdict/closeout/allowlist.py`:

| Command | Required | Optional |
| --- | --- | --- |
| `doctor` | none | `--json` |
| `eligibility` | `--no-refresh` | `--json`, `--no-pager`, `--verified`, `--frontier`, `--reasoning` |

Why so small:

- Each token must equal a subcommand word or flag exactly. There is no `=value`, no positional
  argument and no abbreviation. argparse accepts an unambiguous prefix, so `--no-ref` would otherwise
  parse as `--no-refresh` and widen what runs.
- `eligibility` must carry `--no-refresh`, because without it the handler refreshes the verified
  list.
- Live and mutating commands are refused by name: `orchestrate`, `autodev`, `bench`, `setup`, `serve`
  and `acceptance`, and flags that start with `--fix` or `--allow-live`. A declaration with `live: true`
  is refused.
- `route` and `run-receipt` are left out: `route` keeps a decision log and `run-receipt` verification
  may repair. They return only if a read of their handlers shows they write nothing.
- Read-only is shown per entry. A test runs each entry as a child process against a temporary home and
  compares the tree before and after.

The allowlist is a table in code, never declaration data. **A new entry is a reviewed code change**:
it needs its own read-only test case and goes through a pull request like any other change.

## The `doctor` home-write risk

The `doctor` check starts `gh` and `opencode`. Those tools write their own state into the real home on
every cycle. The operator accepted this on 2026-12-07 (Risks section of
[`design.md`](../../openspec/changes/dod-closeout-command/design.md)). The five folders are:

- `.local/state/gh`
- `.local/share/opencode`
- `.local/state/opencode`
- `.cache/opencode`
- `.config/opencode`

The allowlist test enforces the boundary. With the real `PATH`, a change under those five folders (and
the parent directories needed to hold them) is tolerated, and any other change fails. That includes
`.verdict/` and `.config/gh`. The test also runs each entry with an empty `PATH`, which tolerates no
change, to show that Verdict's own code writes nothing.

## Writing a declaration

A declaration is `proof/closeout/<story>.yaml`. It is read from the installed main, so it must be
merged and installed before `run` sees it. The schema is `proof/closeout.schema.json`. The file stem
must equal `story` and match `^[a-z0-9][a-z0-9-]*$`. The loader is a safe YAML loader that refuses
duplicate keys, and a refusal reason never quotes the value.

| Field | Rule |
| --- | --- |
| `story` | The file stem. |
| `kind` | `product`. |
| `author` | At least 2 characters. Copied to the draft. A person other than the author confirms. |
| `pr` | Integer, 1 or more. |
| `freshness_window_hours` | Number, at least 1 and at most 8760. |
| `stays_true_job` | At least 3 characters. |
| `openspec` | `{change: <name>}`, or `{status: not_applicable, reason: <10+ characters>}`. |
| `live` | `false`. |
| `acceptance` | At least one item (below). |

Each acceptance item has:

| Field | Rule |
| --- | --- |
| `criterion` | What is being proven. |
| `argv` | At least one string, and an allowlist match. Do not write `verdict`: it is added. |
| `expect` | Text the output must contain. At least 1 character. |
| `expect_exit_code` | Integer. |
| `real_state_marker` | At least 8 characters, and text only a real run prints. |
| `timeout_seconds` | 1 to 600. |

`expect` and `real_state_marker` may not hold a host path or any text the scrubber would rewrite,
because they are matched against scrubbed output.

The pilot is `proof/closeout/remove-ref-docs-sync.yaml`:

```yaml
story: remove-ref-docs-sync
kind: product
author: verdict-builder
pr: 1255
freshness_window_hours: 24
stays_true_job: verdict-acceptance
openspec:
  change: remove-ref-docs-sync
live: false
acceptance:
  - criterion: doctor reports no issue on the real setup
    argv: [doctor, --json]
    expect: '"status": "ok"'
    expect_exit_code: 0
    real_state_marker: verdict-serve.service is active
    timeout_seconds: 180
```

The file itself also has a comment header that says why. `doctor --json` prints sorted-key JSON and a
clean run carries `"status": "ok"`. A run with issues prints `"status": "issues_found"` and exits 1.
The marker line is printed by `verdict doctor` only when systemd reports the `verdict-serve` unit
active, so only a run on the real host prints it. The command is recorded as `verdict doctor --json`.

The pilot has no evidence file yet. `docs/proof/dod/remove-ref-docs-sync/` is empty and untracked, and
the OpenSpec change `remove-ref-docs-sync` is still active, not archived.

## Drafts and confirmation

After two passing cycles, `run` builds a draft from verified ledger entries only. The evidence has
`schema_version` 1 and `kind`, `story`, `author`, `merged_sha`, `pr`, `on_main`, `acceptance`,
`freshness_window_hours`, `stays_true_job`, `setup_doctor` and `openspec`. `environment` is
`operator-host`. Each run's `sha` is the installed `HEAD`. The `on_main` `sha` is the merge SHA.

It then checks the candidate with:

```text
check_dod.py --draft --root <installed main> --evidence-root <draft dir> <json>
```

(120 seconds). Exit 0 records a `draft` entry. Anything else moves the candidate to `rejected/`. A good
draft prints `DRAFT OK (pending: parent_confirmation, openspec archive)`.

**A draft is not evidence yet.** It has no `parent_confirmation`, and the change is not archived. To
turn it into evidence, a person does the following:

1. Read `<story>/report.md` and the draft under `~/.verdict/closeout/<story>/draft/`. Check that the
   story is `awaiting_confirmation` in `verdict closeout status`.
2. Re-run an acceptance command yourself on the real host. Use the same command the draft records, for
   example `verdict doctor --json`. Save the output as a file.
3. Add a `parent_confirmation` object to the draft's JSON:
   - `by`: you. It must not be the story's `author`.
   - `at`: the time of your run, at or after the merge.
   - `command`: exactly one of the draft's acceptance commands.
   - `raw_output`: `{path, sha256}`, with `path` under `docs/proof/dod/` and `sha256` of the saved
     file's bytes.
4. Copy the draft tree (`docs/proof/dod/<story>.json` and `docs/proof/dod/<story>/`) and your saved
   output into the repository.
5. Archive the OpenSpec change with every task ticked, including post-merge tasks. A story whose
   `openspec` is `not_applicable` skips this.
6. Run `uv run --frozen python scripts/check_dod.py docs/proof/dod/<story>.json`. It must end
   `DONE`. Commit the evidence file only when it does. CI runs `check_dod.py --all`, so an incomplete
   file in `docs/proof/dod/` fails every pull request.

`check_dod.py` rejects a confirmation made by the author, or one whose command is not an acceptance
command, or one dated before the merge. It also rejects one whose raw output lacks the expected text,
does not match its hash, or holds an unredacted credential.

Closeout does none of this for you. Recording a confirmation and opening the evidence pull request
belong to story 3.

## What is not built

The proposal splits the work into three stories. Only story 1 exists.

- **Story 1 (this guide):** the `verdict closeout` command. Built.
- **Story 2 (not built):** a user timer, a setup step, a `doctor` row, and a reinstall with a guard and
  rollback that skips a tick while the lock is held. Until then the command runs by hand.
- **Story 3 (not built):** the `awaiting-live-proof` label, one comment per change, recording the
  confirmation, and the evidence pull request. Until then, the steps above are manual.

Nothing in the code implements stories 2 or 3. Two more items have no story yet: live runs
(`live: true` is refused) and backfilling declarations for the open #1289 rows.
