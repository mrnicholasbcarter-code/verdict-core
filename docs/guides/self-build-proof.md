# Self-build proof (S06)

`verdict self-build-proof` is the S06 runner for [#1438](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1438). It checks doctor, advances stories through `verdict story run`, reads closeout status, records the ten S06 metrics, and can inject one labeled fault drill.

```bash
verdict self-build-proof --issue 1438 --consecutive 1 --interventions-manual 0 --interventions-authorized 0 --output /tmp/s06-proof
verdict self-build-proof --consecutive 3 --fault worker_crash --interventions-manual 0 --interventions-authorized 0 --json
```

The runner never merges. Unauthorized merge is refused.

## Metrics

| Metric | Formula |
| --- | --- |
| `issue_to_ready_seconds` | `ready_at - issue_created_at` |
| `issue_to_merge_seconds` | `merged_at - issue_created_at` |
| `issue_to_done_seconds` | `done_at - issue_created_at` |
| `accepted_work_per_paid_quota` | paid-route tokens / accepted work units |
| `free_worker_contribution_pct` | `100 * free_work_units / total_work_units` |
| `failed_attempt_tokens` | tokens on non-injected attempts whose node failed |
| `first_pass_rate` | stories without a real retry / total stories |
| `repeated_research_bytes` | context bytes re-fetched after the first identity |
| `interventions_manual` | manual implementation or coordination count |
| `interventions_authorized` | authorized approval count |

Missing `issue_created_at` or intervention counts fail closed. Missing timestamps or tokens stay null.

## Faults

| Fault | Injection | Recovery |
| --- | --- | --- |
| `planner_timeout` | SIGKILL the planner pid after the deadline (default 300s) | Resume from durable story state |
| `worker_crash` | SIGKILL the worker pid | Reassign or resume from lease/checkpoint |
| `ci_failure` | Set `VERDICT_S06_CI_FAILURE=1` | Clear the variable and re-run checks |
| `network_partition` | Occupy the `verdict serve` port | Release the port and resume |

Injected faults are labeled `fault_injected: true` and `fault_type`, and they are excluded from the real failure rate.

## Restart checklist for the live proof

Run this on the machine that has the gateway, the original `~/.verdict` and the installed
services. Fixture runs and cloud sessions cannot replace it. Stop at the first step that fails
and record it on the issue named there. Do not reset a ledger, edit a run directory or start a
second copy of a run to get past a failure.

### 1. Install one revision (#1597)

1. Check that `main` contains the fixes the proof needs. Without #1790 every real story blocks
   at VERIFY with `verification_incomplete`.
2. Write down the `main` commit, the installed commit and the commit to roll back to.
3. Install with your usual procedure, outside the scheduled acceptance runs, and restart the
   services.
4. In the installed checkout, `git rev-parse HEAD` must print the commit from step 2 and
   `git status --porcelain` must print nothing. Closeout refuses any other install.

### 2. Get the baseline green (#1530)

Record each result separately. A documentation failure does not mean the service is down, and a
healthy service does not mean acceptance is green.

```bash
verdict doctor --json
verdict acceptance run
verdict acceptance status --json
verdict closeout status --json
verdict story watch <issue>        # reads a story, never advances it
```

`acceptance status` exits 1 when the newest result is red or stale.

### 3. Choose two fresh stories (#1602)

- One small single-node story, then one with several independent nodes.
- Do not use the stories from earlier pilots. Their attempts are spent, and their ledgers stay as
  evidence.
- `verdict build-issue <issue> --json` shows whether a story is accepted, and why not. It builds
  nothing.

### 4. Run each story

```bash
verdict story run <issue> --json
```

Repeat the command to continue: it resumes from the recorded state. You approve the design pull
request. Give Verdict no task graph, model list, code or CI fix. Any of those is a manual
intervention, and the story then no longer counts as autonomous.

When a story is BLOCKED, read the reason first. `verdict story clear-block <issue> --reason "..."`
is an operator decision and counts as an intervention.

Keep for each story: the run receipt (`verdict run-receipt <run> --json`), the pull request, the
reviewer and its model family, the CI links for the exact head, and every intervention.

### 5. Merge

Automatic merge is off, so you merge, pinned to the reviewed head, and the proof records a human
merge. Turning automatic merge on is a separate job. It needs all of the following
([ADR-052](../adr/ADR-052-github-issue-to-ready-pr.md), A1, A5 and A6):

- the merge step itself, built and installed;
- a merge identity that is not your login or the workers' login;
- your public key and that identity pinned outside every checkout;
- workers that run as another OS user and cannot read the merge credential;
- a demonstration that GitHub refuses the merge when the head or base moves at the last moment;
- your signed, single-use grant for one story.

If GitHub cannot be shown to refuse, automatic merge stays off.

### 6. Verify and close (#1603, #1438)

1. Check that the [closeout declaration](dod-closeout.md#writing-a-declaration) for this story,
   `proof/closeout/<story>.yaml`, has merged. Install the merge commit containing it and the
   feature as in step 1, then check the feature against its acceptance criteria.
2. Run `verdict closeout run --story <story>` using the declaration's filename without `.yaml`.
   Follow the [closeout guide](dod-closeout.md) through waiting and independent confirmation.
3. Keep the metrics from the proof run. `self-build-proof` advances stories; it is not a
   reporting command. To run a proof for just the selected issue, use the actual counts:

   ```bash
   verdict self-build-proof --issue <issue> --consecutive 1 --interventions-manual <manual> --interventions-authorized <authorized> --json
   ```

   Without `--issue`, the runner selects eligible open stories. Do not use it to recover
   missing metrics for a closed story.
4. Interrupt one run and resume it, and run one labeled fault drill.
5. Repeat until three consecutive stories are verified. A merged pull request is not yet a
   verified story.

## Limitations

Live consecutive real-story proof requires installed main, GitHub, and admitted routes. Fixture tests are not that proof. Assisted runs do not count as autonomous.
