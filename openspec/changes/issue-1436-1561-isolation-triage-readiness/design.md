# Design: isolation, CI triage and exact-head readiness

## Context

#1561 requires research and review workers to be unable to write outside their
output directory or mutate GitHub. #1436 requires CI repair to distinguish
infra/flake from code and requires exact-head evidence before merge readiness.
Existing sandbox, classifier and ready-gate code stay in place; this change
adds the missing fail-closed checks and wires them.

## Goals / Non-Goals

Goals: real-path containment of Verdict's own reviewer and research files, worker
environments without the operator's GitHub login, CI category split, exact-head
readiness.

Non-goals: limiting what a worker can read or write by path, enabling automatic merge, changing admission, wrapping every worker
in bubblewrap by default, live pool proof.

## Decisions

1. Containment uses `Path.resolve()` so `.`, `..` and symlinks are judged on the
   real path. Relative output directories refuse.
2. Workers lose credentials; their commands are not inspected. No worker command
   passes through Verdict, so a command filter would only have checked Verdict's own
   `ocr` call, and it refused valid reviews whose goal began with a GitHub URL.
   `GH_CONFIG_DIR` points at a missing directory because unsetting it sends `gh` back
   to the operator's login. An empty `credential.helper` resets git's helper list.
3. CI triage reuses `classify_failures` and maps repair→code, rerun infra/flake
   as named, everything else→stop. Missing job fields refuse.
4. Merge readiness requires matching 40-hex heads on the PR, checks and review.
   The ready gate calls it and still never merges. A base that advanced is left to
   the merge guards.

## Security / trust implications

Workers and reviewers no longer inherit GitHub tokens, the `gh` login, git
credential helpers or the SSH agent. This is not a sandbox: a process that runs as
the operator's user can still open a credential file by its path, and git still reads
`~/.netrc` and `http.extraHeader`. Verification commands keep the operator's environment. Unknown roles and
missing evidence refuse. CI repair cannot edit the new gate files. Merge authority
is unchanged and remains off.

## Routing / context / memory implications

No routing, admission or memory change. Reviewer launch still selects an
independent family; isolation only bounds files and the environment.

## Migration / rollback

Revert the new modules and their call sites. Default worker sandbox mode
stays off. No stored state format changes.

## ADR impact

No ADR change. ADR-052 Amendment 1 remains accepted and not enabled.

## Risks / Trade-offs

A worker that needs an authenticated git remote (a private submodule, for example)
now fails instead of using the operator's login. A reviewer whose `out_dir` is unreadable now errors instead of writing. That is
intended fail-closed behaviour.
