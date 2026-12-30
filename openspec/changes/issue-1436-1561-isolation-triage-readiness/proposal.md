# Change: worker isolation, CI triage and exact-head merge readiness (#1436, #1561)

## Why

Scout and review workers can still write through tools that ignore a read-only
instruction, and GitHub mutation tokens must stay with delivery roles (#1561).
S04 (#1436) also needs a deterministic split between infra/flake reruns and
code repair, plus an exact-head readiness check that refuses a moved head,
stale checks or a review of another SHA. Merge stays operator-owned.

KNOWN: `worker_sandbox.py` can wrap OpenCode when asked; `ci_repair_classify.py`
already labels infra and flakes; `ready_gate.py` waits for checks on one head.
INFERRED: removing the logins a worker process finds by default closes the ordinary
route to a GitHub mutation without enabling merge.
NOT AVAILABLE: live pool proof on the operator host, and any limit on what a worker
that runs as the operator's user can read or write by path. That needs the separate
identity of ADR-052 A5 (#1436) or a sandbox (#1561), so both issues stay open.

## What Changes

- Add `verdict/orchestration/worker_isolation.py`: real-path containment for the
  files Verdict writes for read-only roles, and a worker environment without the
  operator's GitHub login.
- Add `verdict/orchestration/ci_triage.py`: infra / flake / code / stop.
- Add `verdict/orchestration/merge_readiness.py`: exact-head readiness, never merge.
- Wire reviewers, research pack writes, OpenCode worker env, CI evidence and the
  ready gate.

## Capabilities

### New Capabilities

- `worker-isolation`: files Verdict writes for a reviewer or research pack stay in the
  output directory; workers start without the operator's GitHub login.
- `ci-triage`: red CI is classed as infra, flake, code or stop.
- `merge-readiness`: a PR is merge-ready only on one exact head.

## Impact

- Review, research persistence, worker env, CI evidence and ready-gate paths.
- No merge submission, no `merge:auto` enablement, no change to admission.

## Acceptance criteria

- A reviewer or research-pack file that Verdict writes cannot leave the output
  directory, including through `..` and symlinks.
- OpenCode, ACP, Prime and reviewer processes find no `gh` login, git credential
  helper, GitHub token variable or SSH agent.
- Infra and known flakes rerun; attributable lint/test failures are code.
- Merge readiness refuses a moved head, stale check, missing field or non-PASS review.
- The ready gate consults exact-head readiness and still never merges.
