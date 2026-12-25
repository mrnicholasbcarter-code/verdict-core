# Design: scoped WIP push runner

## Context

`publish_spec_draft` uses `deliver_publish.push_branch`, which accepts a `push_runner` that is invoked only for the actual branch push. The normal runner must continue to handle remote checks, commits, PR creation, and recovery.

## Goals / Non-Goals

Goals: set `VGATE_LINT_WIP=1` in the child environment for the design-draft push; allow that push up to 900 seconds; make the runner injectable and cover the scoping in tests.

Non-goals: change shared delivery behavior, alter validator timeouts, change create-only safety, or apply PR labels in runtime code.

## Decisions

Add a dedicated push runner in `spec_publish.py`. It copies `os.environ`, sets the WIP variable only in that copy, and calls `subprocess.run` with a 900-second timeout. `publish_spec_draft` accepts an optional injected `push_runner`; its default remains the supplied `runner` to preserve the adapter's existing injected-runner behavior. The production `_do_publish` closure explicitly injects the WIP-aware runner. This keeps ordinary publish commands and tests with fake runners on their existing path.

Alternatives considered: setting the variable globally or modifying the validator runner would broaden WIP mode to unrelated commands. Extending the shared delivery runner would affect unrelated publishers. The dedicated runner is scoped to this one workflow and uses the existing push-only seam.

## Risks / Trade-offs

`subprocess.run` timeout semantics are less comprehensive than the shared process-group runner, but using a dedicated adapter avoids changing unrelated delivery behavior. Failure is returned through the existing publish failure path. The 900-second budget is intentionally limited to the one push command.

## Security / trust implications

The subprocess receives an environment copy; the parent process environment is not mutated. The runner receives only the push argv from `deliver_publish.push_branch`. No label calls or label-application code are added; operators apply `wip` when appropriate.

## Routing / context / memory implications

None. This change does not alter route selection, context handling, memory, or model calls.

## Migration / rollback

No migration or configuration change is required. Reverting the explicit runner injection restores the existing push timeout/environment behavior; the optional argument preserves compatibility for direct publisher callers.

## ADR impact

None. Existing create-only push and operator-owned label decisions remain in force.

## Verification

Test the runner's environment copy and timeout, and prove the injected push runner receives only the actual push while normal publish calls retain the ordinary runner. Run the focused spec suites, ruff, strict mypy, WIP lint gates, and verify a live push after merge.
