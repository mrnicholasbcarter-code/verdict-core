## Why

The active change `escalate-to-subscription-tier0` contains a requirement under `## ADDED Requirements` whose heading reads `### MODIFIED Requirement: escalation_exhausted event source for t==1`. The external OpenSpec CLI does not recognise that heading as an ADDED requirement and silently ignores it, so strict validation passes without checking the requirement. The requirement also has no scenario and no SHALL or MUST wording, and the malformed heading hides both defects.

This change repairs the requirement and makes the repository-owned gate report this kind of heading as a failure, so a green validation result means the requirement was checked. Trustworthy change contracts support the Verdict mission because workers build from these specs.

Risk tier: low

## What Changes

- Correct the heading at line 63 of `openspec/changes/escalate-to-subscription-tier0/specs/escalate-to-subscription-tier0/spec.md` to `### Requirement: escalation_exhausted event source for t==1`.
- In the same requirement block, state the existing behaviour with SHALL or MUST and add `#### Scenario:` blocks, without changing its meaning.
- Extend `scripts/check_openspec_vendor.py` to fail with an actionable message when an ADDED section in a touched change contains a malformed requirement heading.
- Add focused regression tests in `tests/test_check_openspec_vendor.py`.
- Keep both existing validation checks: the strict external CLI check and the vendored Python validator check.

Not changed: runtime code, `verdict/openspec_vendor/`, the external CLI, and unrelated spec content.

## Capabilities

### New Capabilities

- `openspec-delta-heading-gate`: the repository gate rejects malformed requirement headings under ADDED sections in touched OpenSpec changes, with actionable output.

### Modified Capabilities

None. The escalation requirement is corrected inside its own active change. It is not duplicated in this change's spec delta.

## Impact

KNOWN:

- The issue identifies the malformed heading at line 63, checked at revision `37b413dcf65ec714f5f935cdbbc60150ddaf80a3` with OpenSpec 1.13.2, and states it is the only heading of this kind under `openspec/`.
- The issue states that correcting only the heading makes strict validation fail, because the requirement has no scenario and no SHALL or MUST.
- The issue states that CI runs the strict external CLI and, separately, `scripts/check_openspec_vendor.py` for touched changes.
- The snapshot of `verdict/orchestration/runtime.py` shows `_record_failure` setting a tier-0 ceiling for tier 1 and leaving the exhausted event to `_drive`. For tier 0, `_record_failure` emits `escalation_exhausted` directly.
- `AGENTS.md` forbids editing `verdict/openspec_vendor/`.

INFERRED:

- Editing the escalation spec makes that change a touched change, so the vendored validator will also evaluate it in the pull request.
- The new check can reuse the gate's existing selection of touched changes. This must be confirmed against the script before editing.

NOT AVAILABLE:

- The full text of the escalation spec, `scripts/check_openspec_vendor.py`, `tests/test_check_openspec_vendor.py` and the CI workflow was not in the repository snapshot. Claims about them come from the issue.
- No validator or test was run while drafting. All results are pending acceptance tasks.
- Whether `uv run openspec` resolves to version 1.13.2 in the builder environment is not known.

## Acceptance Criteria

The acceptance check from the issue, quoted verbatim:

- [ ] Fix the malformed requirement header in `openspec/changes/escalate-to-subscription-tier0` so it parses as ADDED.
- [ ] Validator reports malformed ADDED headers as actionable validation failures instead of silently ignoring them, with a focused validator test.
- [ ] `uv run openspec validate --all --strict` passes with the requirement actually validated.
- [ ] No unrelated spec content is rewritten.

**Current behaviour and exact fix**

Checked on `origin/main` `37b413dcf65ec714f5f935cdbbc60150ddaf80a3` with OpenSpec 1.13.2.

- File: `openspec/changes/escalate-to-subscription-tier0/specs/escalate-to-subscription-tier0/spec.md`
- Line 63, under `## ADDED Requirements`, currently reads `### MODIFIED Requirement: escalation_exhausted event source for t==1`. It is the only malformed heading of this kind under `openspec/`.
- Change it to `### Requirement: escalation_exhausted event source for t==1`.
- The heading change alone makes `openspec validate escalate-to-subscription-tier0 --strict` fail, because the requirement then has no scenario (error) and no SHALL or MUST (warning). The same change must also state the existing behaviour with SHALL or MUST and add at least one `#### Scenario:` block for it, without changing its meaning.
- The design and tasks must include this spec file edit explicitly, as well as the validator check and its focused test.



**Requirement semantics and validation path (verified at `37b413dc`)**

- Preserve the requirement at lines 63–73 of the spec above. For `last_selected_tier=1`, `_drive` emits `escalation_exhausted` after the lazy tier-0 selection attempt, not `_record_failure`. For `last_selected_tier=0`, `_record_failure` still emits it. Preserve `from_tier`, `judged_failure_count`, and `reason`. The `_drive` event additionally includes `capacity_classes_allowed`, listing the classes in effect for the failed attempt. Describe this existing behavior; do not change runtime code.
- `.github/workflows/ci.yml:426–432` runs the external CLI (`npx --yes @fission-ai/openspec@1.13.2 validate --all --strict --no-interactive`) and separately runs `python scripts/check_openspec_vendor.py --base "$BASE_SHA"` for touched changes. The latter invokes the vendored Python validator. `AGENTS.md:124` forbids editing `verdict/openspec_vendor/`. Do not patch the external CLI either.
- Add the actionable malformed ADDED heading failure in the repository-owned `scripts/check_openspec_vendor.py` gate, with focused regression coverage in `tests/test_check_openspec_vendor.py`. Show the malformed heading fails even alongside a valid requirement, and the corrected form passes. Keep both existing validation checks intact. The strict CLI check verifies the corrected spec; the repository gate catches regressions the external CLI silently ignores.
