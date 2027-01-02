# Worker handoffs

When a self-build story (`verdict story run`) executes its plan, Verdict saves what each worker was given, who owns it and what came back. A new coordinator can continue from these records without the previous session.

The code is `verdict/story_lifecycle/handoff.py`. `verdict orchestrate` on its own does not use it.

## What is saved

Handoffs are `handoff` entries in the story's existing ledger. There is no second store.

- **Child record:** one for each node, keyed by repository, story digest, run ID and node ID. It holds the job, target commit, owned files, checks, dependencies, budget, attempts, result and next action.
- **Parent record:** one for each story. It holds every child's result, the reviews, the proof links and the open blockers.

One entry holds every record that a decision changed, so a child and its parent cannot disagree after a crash. Text passes through the secret filter. Raw prompts and replies are not saved.

`verdict story watch` shows the next action from the latest record.

## Who may do what

- **The coordinator** holds the story lease. Only the lease holder can add an entry, accept a result or integrate. A replaced coordinator is refused for every node.
- **A worker** owns one node for one attempt. Ownership has a number that goes up by one each time it is given, taken back or replaced. An older number can neither dispatch nor deliver.

Each attempt works in its own checkout. Its files count only after the coordinator checks ownership, verifies the work and commits it, so a replaced worker that is still running cannot change the result.

## Checks before a worker starts

Verdict checks these when it assigns the node, and again just before it sends the work:

| Check | Blocker code |
|---|---|
| The checkout is at the pinned commit | `stale_head` |
| The plan and design are the approved ones | `changed_scope` |
| The plan and the results it depends on exist | `missing_evidence` |
| Every dependency was accepted and its proof is unchanged | `dependency_unresolved` |
| No other worker owns the node | `conflicting_ownership` |
| The attempt was charged and the deadline has not passed | `budget_missing`, `budget_exhausted` |

The records never grant budget. The ledger's debits decide, and a restart returns none of them.

## After a restart

| What the evidence shows | What happens |
|---|---|
| The run recorded the node as validated, with its commit and result | The result is adopted. The worker does not run again. |
| Work was assigned but dispatch was never authorized | The new coordinator may reassign it within its limits. |
| Dispatch was authorized but no result was validated | `outcome_ambiguous`. Ending the lease does not prove the worker had no effect. |
| A result was accepted, but the run's events or files disagree | `outcome_ambiguous` or `missing_evidence`. Nothing is retried. |

Reconcile an ambiguous attempt before retrying. A commit on a worker's branch alone is not a validated result.

## When a worker keeps failing

- **Rejected work:** after two rejected attempts, the node moves only to a stronger route that passes the ordinary eligibility checks. Stronger means stronger than every tier whose work was rejected, and no escalation selects a pay-per-token top-tier route. If there is none, or work from the strongest tier is rejected, the node stops with `escalation_exhausted`.
- **Provider failures:** a rate limit or timeout changes the route but does not count as rejected work.
- **After a crash:** if no send is left unconfirmed, the node keeps its failures, excluded routes, level and attempt count. The next worker is shown what the earlier attempts got wrong.
- **Current limits:** a resume keeps the level, but the top-tier capacity limit always comes from the current policy.
- **Stopped for good:** a failure that cannot be retried blocks the story even if the coordinator is killed while stopping, until you clear the block.

Each route change and its reason is in the child record's `decisions`.

## Review

A review counts only for the exact commit, plan and saved results it read. The reviewer's route must not have worked on any part of the story, even in an attempt that failed or in an earlier run. A rejection covers the same results after they are merged again. A rejection stays in force until an operator clears the block, and a later rejection withdraws an approval. Verdict links the receipt to the parent only after that approval.

## Fixing a blocked story

1. Read the blocker with `verdict story watch <issue>`. Each one names its recovery step.
2. Fix the cause. For `stale_head`, check out the recorded target commit. For missing files, restore them from a backup.
3. Clear the block, then run the story again. Clearing a block does not return attempts.

Never edit the ledger or a file under `results/` by hand. The digests will not match and the story stays blocked.

## Upgrade and rollback

- **Upgrade:** a story already executing gets records the next time it runs. Its validated nodes are adopted if their results are still on disk. Otherwise it blocks with `missing_evidence`.
- **Rollback:** let running stories stop first. An older Verdict ignores `handoff` entries, so it does not apply these checks, and it refuses to replan a story that has them. The records stay in the ledger and are used again after an upgrade.
