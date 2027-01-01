# Tasks

## 1. Baseline and scope

- [ ] 1.1 Read the full escalation spec, `scripts/check_openspec_vendor.py`, `tests/test_check_openspec_vendor.py` if present, and the OpenSpec steps in `.github/workflows/ci.yml`. Confirm that line 63 and the two validation paths match the issue. If the base has moved, locate the block by its heading.
- [ ] 1.2 Verify the baseline. Owner: builder. Source: output of the strict CLI and of the vendored validator run against `escalate-to-subscription-tier0`. Timing: before any edit. Pass criteria: the CLI version is recorded, the malformed heading is confirmed as silently ignored, and no unrelated failure exists in that change. Fail-closed stop: if the facts differ or an unrelated failure appears, stop and report it without widening scope.

## 2. Correct the escalation spec

- [ ] 2.1 In `openspec/changes/escalate-to-subscription-tier0/specs/escalate-to-subscription-tier0/spec.md`, change `### MODIFIED Requirement: escalation_exhausted event source for t==1` to `### Requirement: escalation_exhausted event source for t==1`.
- [ ] 2.2 In the same block, state the existing behaviour with SHALL: `_drive` emits the event for `last_selected_tier=1` after the lazy tier-0 selection attempt, and `_record_failure` emits it for `last_selected_tier=0`. Preserve `from_tier`, `judged_failure_count` and `reason`, plus `capacity_classes_allowed` on the `_drive` event.
- [ ] 2.3 Add a `#### Scenario:` block for tier 1 with no qualifying tier-0 candidate and another for tier 0 at the judged failure threshold.
- [ ] 2.4 Verify that meaning and scope are preserved. Owner: builder, then independent reviewer. Source: the spec diff compared with `_drive` and `_record_failure` in `verdict/orchestration/runtime.py`. Timing: after 2.3 and before merge. Pass criteria: every original fact remains, the text matches the code, only this requirement block changed in that file, and there is no runtime diff. Fail-closed stop: do not proceed if the text and code disagree or unrelated content changed.
- [ ] 2.5 Verify the corrected change with `uv run openspec validate escalate-to-subscription-tier0 --strict`, then repeat in a disposable copy with the new scenarios removed. Owner: builder. Source: exit codes and output of both runs. Timing: after 2.4 and before merge. Pass criteria: the corrected spec passes and the negative control fails on this requirement. Fail-closed stop: if the negative control passes, the requirement is not being validated, so stop and investigate.

## 3. Add the repository gate check

- [ ] 3.1 Add focused tests in `tests/test_check_openspec_vendor.py` showing that the malformed heading fails alone and alongside a valid requirement, and that the corrected form passes. Assert that the output includes the file, line number, offending heading and expected form.
- [ ] 3.2 Add boundary tests for a wrong heading level, wrong letter case, missing colon, missing space and empty name. Also cover multiple malformed headings, fenced examples, scenario headings that mention a requirement after the colon, and headings outside the ADDED section.
- [ ] 3.3 Implement the check in `scripts/check_openspec_vendor.py` for delta specs in touched changes, as defined in the design. Fail on unreadable files and return the script's existing failure status.
- [ ] 3.4 Keep the vendored validator call and the CI strict CLI step intact. Add a test that a vendored validator failure is still reported when all headings are valid.
- [ ] 3.5 Test and verify with `uv run python -m pytest -q tests/test_check_openspec_vendor.py`. Owner: builder. Source: pytest output before and after 3.3. Timing: before merge. Pass criteria: the malformed-heading tests fail before the implementation, and all tests pass after it. Fail-closed stop: do not proceed on any failure, skip or collection error in these tests.

## 4. Full validation and delivery

- [ ] 4.1 Verify all specs with `uv run openspec validate --all --strict` and the pinned CI command `npx --yes @fission-ai/openspec@1.13.2 validate --all --strict --no-interactive`. Owner: builder. Source: version, exit codes and output. Timing: after groups 2 and 3, before merge. Pass criteria: both commands exit zero and the negative control from 2.5 is on record. Fail-closed stop: an unavailable command or a non-zero exit blocks acceptance.
- [ ] 4.2 Verify the repository gate with `uv run python scripts/check_openspec_vendor.py --base` followed by the pull request base SHA. Owner: builder. Source: gate output and exit code. Timing: on the committed branch before merge. Pass criteria: the touched escalation change is evaluated and the gate exits zero. Fail-closed stop: do not merge if the change is not evaluated or the gate fails.
- [ ] 4.3 Verify repository quality with `uv run ruff check .`, `uv run ruff format --check .`, `uv run python scripts/check_lint_gates.py` and `git diff --check`. Owner: builder. Source: command output. Timing: before merge. Pass criteria: all commands exit zero. Fail-closed stop: do not merge with an unresolved failure.
- [ ] 4.4 Verify the final scope and CI. Owner: independent reviewer. Source: the complete pull request diff and required CI results for the head SHA. Timing: before merge. Pass criteria: both OpenSpec checks are intact and green, with no edits to `verdict/openspec_vendor/`, runtime code or unrelated specs. Fail-closed stop: reject the change if any condition is unmet.
- [ ] (post-merge) 4.5 Verify rollout on main. Owner: story owner. Source: the CI run for the merge commit and the merged escalation spec. Timing: after that CI run completes. Pass criteria: strict OpenSpec validation is green and the corrected heading and scenarios are present. Fail-closed stop: keep the story open and repair or revert if evidence is missing or failing.
