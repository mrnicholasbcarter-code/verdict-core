# Automatic merge

[ADR-052 Amendment 1](../adr/ADR-052-github-issue-to-ready-pr.md#amendment-1-narrow-automatic-merge-option-b) says when Verdict may merge a pull request. It is off by default. This page describes what the code does today.

**Verdict cannot merge yet.** With the switch on, these guards have no trusted source of evidence and refuse:

| Guard | Missing |
|---|---|
| `merge_trust` | Proof that the operator applied `merge:auto`, and the live values of what the grant signs |
| `merge_binding` | The run's revision number and its complete head and base history |
| `merge_checks` | The required checks from branch protection and rulesets, and their results |
| `merge_review` | A cross-family review that covered the full diff and its impact |
| `merge_scope` | The risk tier on that head and train membership |
| `merge_isolation` | Workers that cannot read or change the merge identity or these files |

Server-side enforcement (A5) has also not been demonstrated. The signed binding does not yet cover the label event, the approved design or the risk tier (A1.1).

## What happens

While a story waits for its merge and the switch is on, Verdict judges the open pull request with every guard. If all pass, it claims the pull request, judges again, and sends one command as the merge identity:

```
gh pr merge <n> --repo <owner/name> --squash --match-head-commit <sha>
```

It then waits for GitHub to show the result. It never sends a second command for the same pull request. The merge is recorded as Verdict's own only if the switch is still on when the result is observed, and the claim names that repository, pull request and head.

## Turning it off after an attempt

Check the merge result first, then switch off:

1. Leave `merge_enable` on until the story has recorded the merge. The record says whether Verdict sent it (`merge_authorized`).
2. Then set `merge_enable` to `false`.

A merge first observed with the switch off is recorded as not sent by Verdict.

## Files

All are under `repos/<repository>/merge/` in the Verdict home, outside every checkout.

| File | Written by | Holds |
|---|---|---|
| `policy.json` | Operator | `merge_enable` (must be `true`), `merge_identity_dir`, `shared_login`, `server_enforcement_verified` |
| `anchor.json` | Operator | `account_id`, `public_key` (base64 Ed25519), `fingerprint`, `revoked` |
| `grants/pr-<n>.json` | Operator | `account_id`, `nonce`, `binding`, `signature` |
| `claims/pr-<n>.json` | Verdict | The one attempt on that pull request |
| `status/pr-<n>.json` | Verdict | The last outcome and every refusal |

`fingerprint` is the SHA-256 of `{"account_id":...,"public_key":...}`. The signature is over `{"account_id","nonce","policy_sha256","binding"}`. Both use JSON with sorted keys and no spaces, so a change to the policy cancels every grant.

`merge_identity_dir` is a `gh` configuration directory outside every registered worktree for a separate, least-privilege account. Its `hosts.yml` must be a file of its own, not a symbolic or hard link, holding that account's token, which is reread and passed to `gh` at submission.

Verdict refuses if GitHub reports a merge queue on the pull request's base, or cannot establish that there is none: there `gh pr merge` can enable auto-merge or enqueue rather than merge, which ADR-052 forbids.

## An unresolved attempt

No other merge is sent until GitHub confirms the claimed repository, pull request and head merged into `main`, with the landed commit on `main`, even if the command returned success. If the result cannot be confirmed, read the pull request on GitHub, then set `"state": "abandoned"` in that claim file after resolving it. Do not delete a claim: it is what stops a signed grant being used twice.
