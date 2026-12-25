# Tasks - spec publish WIP push fix

## 1. Scoped design-draft push

- [x] 1.1 Add a dedicated push runner that sets `VGATE_LINT_WIP=1` only in the child environment and uses a 900-second timeout. Verify: `tests/test_spec_draft_publish_push.py::test_wip_push_runner_sets_only_scoped_gate_environment_and_timeout`.
- [x] 1.2 Route only the actual create-only push through the dedicated runner while retaining an injectable override. Verify: `tests/test_spec_draft_publish_push.py::test_publish_uses_wip_runner_only_for_actual_push` and existing `tests/test_spec_publish.py`.
- [x] 1.3 Run the spec-draft/spec-publish suites, ruff, mypy, and `python scripts/check_lint_gates.py --wip`. Verify: all commands exit 0.
- [ ] 1.4 Open a draft PR and have the operator apply the repository `wip` label. Verify: `gh pr view` reports draft and the `wip` label; runtime code makes no label API calls.

## 2. Live verification

- [ ] (post-merge) 2.1 From installed merged main, run a spec-draft workflow for a suitable `size:S` issue through design PR publication. Verify: the actual push completes with the WIP lint gate enabled, the resulting PR is a draft, and no unrelated subprocess receives `VGATE_LINT_WIP=1`.
