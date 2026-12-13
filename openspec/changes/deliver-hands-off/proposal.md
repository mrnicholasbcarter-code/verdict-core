# Change: Hands-off delivery

## Why

#1383: `verdict deliver` pushes from whatever directory the operator is in and refuses with `worktree_not_at_integration_commit` unless that checkout is at the run's integration commit and clean. The operator therefore has to prepare a checkout by hand before every delivery, which defeats a launcher that goes from `orchestrate` to a draft PR with no git in between.

#1367: delivery runs the ready gate before it writes any record, so a crash or write failure after `gh pr ready` leaves a ready PR and no record. A retry then ends with `pr_not_draft` for a PR that is the run's own. Every `gh` call also lets `gh` infer the repository, and `gh` ranks `upstream` above `origin`, so in a fork checkout `gh` can target the wrong repository while the push goes to `origin`.

## What Changes

- Delivery creates a detached worktree of the integration commit in a trusted Verdict home per repository, outside every checkout (the key comes from the normalized repository identity), pushes from it through the pre-push gate, and removes it before the ready gate starts only when quiescence is proven (otherwise it is retained and reported per the decision table). The caller's checkout is never touched and no file is written inside any checkout. The repository is named explicitly (`--repo`). Before any mutation, autonomous delivery requires the trusted #1434 binding (run id, repository, issue, content digest, integration receipt): none ends `run_binding_missing`, a mismatch ends `run_repository_mismatch`, and commit existence alone is never enough. A manual `--manual-unbound` route is kept separately and recorded as such, for a confirmed-missing binding only; delivery never downgrades to it, and an unreadable, malformed or mismatched binding is refused in both modes. Cleanup is ownership-scoped (no global `git worktree prune`) and removes a worktree only on positive evidence that nothing it started can still use it (the push's group ended and reaped, and no surviving process holds the worktree). After abnormal death (`SIGKILL`) nothing is removed: the worktree is retained and reported for manual cleanup, because an inherited lock descriptor is only a liveness hint (a child can drop it and survive).
- `--push-from DIR` keeps today's refusal for an explicitly named directory.
- `delivery-pending.json` (identity, ready false) is written after the PR exists and before the ready gate, and `delivery-ready-evidence.json` (review and checks for one exact head) before `gh pr ready`. A retry resumes from them. It adopts a ready PR (`adopted_ready`) only with identity and either recorded evidence for that exact head or a fresh revalidation; a PR readied by hand after failed checks is revalidated, not trusted.
- Repair pushes stay out of delivery: publish remains create-only, and a repair head is accepted only through a verified recorded chain (#1272).
- Delivery owns a shared resolver that works before any run exists. It resolves origin from the explicit root's effective fetch and push URLs after rewrites. It returns only `OWNER/REPO`, never a URL; both names must match `^[A-Za-z0-9._-]+$` and are compared without regard to case. Every repository `gh` call names that repository. Delivery rechecks the destination from the push worktree with the push's own environment, then pushes by the remote name `origin`, never by a printed URL that a chained rewrite could redirect. Both resolutions follow the precedence in the story-delivery requirement “Every GitHub call names the repository from origin”, including in manual mode. Suspect diagnostics are withheld whole.
- Risk: high, slow lane (push path and PR readiness). The durable (repository, issue, content digest) run binding, stages and closeout stay with #1434, which delivery only reads; delivery performs no label operations.
- #1367 finding 2 (empty reviewer route) needs no change. It is fixed on main and is recorded in the design as evidence only.

## Capabilities

### Modified Capabilities
- `story-delivery`: own worktree, pending record and adoption, explicit repository.

## Evidence boundary

KNOWN: the push gate measured in a fresh worktree of `origin/main` (numbers in `design.md`); finding 1 and finding 3 reproduce on main by reading the code; finding 2 is fixed on main with a passing test. NOT AVAILABLE: any live delivery with this change, and installed-main acceptance. This change is design only and contains no production code.

## Acceptance criteria

Keep run records outside every checkout. Permit gate-generated caches only in a separate push worktree, never in the caller, repository root or operator checkout. Resolve worktree identity before running the gate; refuse protected aliases or unverifiable separation with `push_worktree_not_isolated`.

- Delivery from a dirty checkout at another commit pushes the integration commit and leaves that checkout byte-identical.
- An interrupted (`SIGINT`, `SIGTERM`) or timed-out delivery removes its worktree only after the process group is reaped and a successful whole-tree scan proves no holder; otherwise it is retained and reported. NOT MET for a hard kill: #1383's "no worktree after interruption" stays unresolved there, because safe behaviour requires retention (`design.md`, "Acceptance not met by this design"); a killed delivery's worktree is retained and reported, never removed automatically.
- A revalidation reviews the exact accepted head, including a repair descendant.
- A retry after any completed non-ready outcome revalidates from retained pending identity/evidence; a PR readied by hand after failed checks never ends `adopted_ready` without a passing revalidation. After the PR is confirmed open, mismatched or unverifiable repository/base/head branch identity is `pr_not_draft`; only then is head-chain validation performed (`head_moved`). This applies equally to a pending PR already marked ready and to a retargeted draft, per `design.md`.
- Every repository-targeting GitHub operation explicitly names the resolved repository: `--repo R` where the `gh` command supports it, and literal `repos/OWNER/REPO/...` paths for `gh api`; fork-style origin tests prove it.
- `(post-merge, after the authoritative binding adapter is available)` the launcher runs `orchestrate` then `deliver` with no git between and ends with a draft PR on installed main.

## Impact

Affects `verdict deliver` (`deliver_service.py`, `deliver_publish.py`, `ready_gate.py`, `deliver_review.py`, `parsers_deliver.py`, `dispatch.py`), the shared origin resolver, and the run directory (new `delivery-pending.json` and `delivery-ready-evidence.json`). Library callers that pass `repo_dir` keep today's behavior. Runs delivered before this change have no pending record and are unaffected.
