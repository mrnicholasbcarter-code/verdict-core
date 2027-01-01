## Context

ADR-052 A5 asks for a merge component separate from the delivery client. A6 asks for a signed grant consumed before submission.

## Goals / Non-Goals

Goals: the switch, the grant store, the claim, the pinned command and the wiring.

Non-goals: collecting the missing evidence, turning the switch on, train assembly, demonstrating server-side enforcement.

## Decisions

- **The component supplies trust and submission fields itself.** A collector cannot override them.
- **One claim per pull request, created exclusively.** It is never removed by Verdict, so its nonce stays used.
- **Judge, claim, judge again.** The second judgement reads the switch, the grant and GitHub afresh.
- **Record before sending.** The claim says submitted before the command runs, so an interruption cannot cause a second send.
- **An unresolved attempt stops the others.** Stricter than A6 needs after proof mode.
- **The token must be in the merge identity's own `hosts.yml`.** Otherwise `gh` may use a token from the system keyring.
- **Confirm before releasing the repository-wide hold.** A successful command can enqueue instead of merging, so GitHub must confirm the same repository, pull request and head merged.

## Risks / Trade-offs

- `gh pr merge` on a branch with a merge queue can enable auto-merge or enqueue, which ADR-052 forbids. The submitter refuses if the pull request's queue status is enabled or unreadable.
- The policy and claims are files owned by the user that runs Verdict. A worker under the same user could write them. The isolation guard has no evidence and refuses until that is solved.

## Security / trust implications

A new privileged action, unreachable with today's evidence and off by default. Tokens in the controller's environment are removed before the command runs.

## Routing / context / memory implications

None.

## Migration / rollback

No existing state changes. Without `policy.json` behaviour is as before. Revert the pull request to remove the component.

## ADR impact

Implements part of ADR-052 Amendment 1. No decision changes.
