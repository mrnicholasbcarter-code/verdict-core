# Change: Hands-off delivery

## Why

#1383: `verdict deliver` pushes from whatever directory the operator is in and refuses with `worktree_not_at_integration_commit` unless that checkout is at the run's integration commit and clean. The operator therefore has to prepare a checkout by hand before every delivery, which defeats a launcher that goes from `orchestrate` to a draft PR with no git in between.

#1367: delivery runs the ready gate before it writes any record, so a crash or write failure after `gh pr ready` leaves a ready PR and no record. A retry then ends with `pr_not_draft` for a PR that is the run's own. Every `gh` call also lets `gh` infer the repository, and `gh` ranks `upstream` above `origin`, so in a fork checkout `gh` can target the wrong repository while the push goes to `origin`.

## What Changes

- Delivery creates a detached worktree of the integration commit under the Verdict home, pushes from it through the pre-push gate, and removes it before the ready gate starts. The caller's checkout is never touched. Interruption, timeout and `SIGKILL` each have a defined cleanup.
- `--push-from DIR` keeps today's refusal for an explicitly named directory.
- `delivery-pending.json` is written (ready false) after the PR exists and before the ready gate. A retry resumes from it, and adopts a ready PR that is proven to be the run's own (`adopted_ready`).
- Origin is resolved once to `OWNER/REPO` and every `gh` call names it. `origin_unresolved` ends delivery early when origin is not github.com.
- #1367 finding 2 (empty reviewer route) needs no change. It is fixed on main and is recorded in the design as evidence only.

## Capabilities

### Modified Capabilities
- `story-delivery`: own worktree, pending record and adoption, explicit repository.

## Evidence boundary

KNOWN: the push gate measured in a fresh worktree of `origin/main` (numbers in `design.md`); finding 1 and finding 3 reproduce on main by reading the code; finding 2 is fixed on main with a passing test. NOT AVAILABLE: any live delivery with this change, and installed-main acceptance. This change is design only and contains no production code.

## Acceptance criteria

- Delivery from a dirty checkout at another commit pushes the integration commit and leaves that checkout byte-identical.
- An interrupted or timed-out delivery leaves no worktree; a killed one is swept by the next delivery.
- A retry after a failed record write ends with `adopted_ready` or a named status, never `pr_not_draft` for the run's own PR.
- No repository-targeting `gh` call omits `--repo`, and a fork-style origin test proves it.
- `(post-merge)` the launcher runs `orchestrate` then `deliver` with no git between and ends with a draft PR on installed main.

## Impact

Affects `verdict deliver` (`deliver_service.py`, `deliver_publish.py`, `ready_gate.py`, `deliver_review.py`, `parsers_deliver.py`, `dispatch.py`) and the run directory (new `delivery-pending.json`). Library callers that pass `repo_dir` keep today's behavior. Runs delivered before this change have no pending record and are unaffected.
