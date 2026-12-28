# Design: isolation, CI triage and exact-head readiness

## Context

#1561 requires research and review workers to be unable to write outside their
output directory or mutate GitHub. #1436 requires CI repair to distinguish
infra/flake from code and requires exact-head evidence before merge readiness.
Existing sandbox, classifier and ready-gate code stay in place; this change
adds the missing fail-closed checks and wires them.

## Goals / Non-Goals

Goals: real-path containment, command-surface mutation refusal, CI category
split, exact-head readiness.

Non-goals: enabling automatic merge, changing admission, wrapping every worker
in bubblewrap by default, live pool proof.

## Decisions

1. Containment uses `Path.resolve()` so `.`, `..` and symlinks are judged on the
   real path. Relative output directories refuse.
2. GitHub mutation is decided from binary, verb and HTTP method. Unknown `gh`
   verbs fail closed. Delivery roles keep mutation authority.
3. CI triage reuses `classify_failures` and maps repair→code, rerun infra/flake
   as named, everything else→stop. Missing job fields refuse.
4. Merge readiness requires matching 40-hex heads on the PR, checks and review.
   The ready gate calls it and still never merges.

## Security / trust implications

Scout and reviewer roles lose GitHub tokens and cannot write outside the output
directory. Unknown roles, empty commands and missing evidence refuse. Merge
authority is unchanged and remains off.

## Routing / context / memory implications

No routing, admission or memory change. Reviewer launch still selects an
independent family; isolation only bounds files, env and commands.

## Migration / rollback

Revert the new modules and the four call sites. Default worker sandbox mode
stays off. No stored state format changes.

## ADR impact

No ADR change. ADR-052 Amendment 1 remains accepted and not enabled.

## Risks / Trade-offs

A reviewer whose `out_dir` is unreadable now errors instead of writing. That is
intended fail-closed behaviour.
