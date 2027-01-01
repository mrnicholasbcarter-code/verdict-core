## Context

The issue reports that the spec delta for `escalate-to-subscription-tier0` has a heading at line 63, under `## ADDED Requirements`, that reads `### MODIFIED Requirement: escalation_exhausted event source for t==1`. The external CLI ignores it, so the requirement is never validated.

Two checks exist today, according to the issue:

- The external CLI at version 1.13.2 validates everything in strict mode.
- `scripts/check_openspec_vendor.py --base` runs the vendored Python validator for touched changes.

Neither the external CLI nor `verdict/openspec_vendor/` may be patched. The repository-owned script is therefore the place for the new check.

The runtime snapshot agrees with the semantics in the issue. In `DagRuntime._record_failure`, tier 1 sets the escalation ceiling to 0 and sets the allowed capacity classes, and a comment says `_drive` emits `escalation_exhausted` if no candidate is found. The tier-0 branch emits the event immediately. In `DagRuntime._drive`, an event is emitted when no escalation choice exists and the ceiling is 0, including a sorted list of the capacity classes.

The script, its test file and the full escalation spec were not in the snapshot. The builder must read them before editing. The design depends only on the contracts stated in the issue.

## Goals / Non-Goals

Goals:

- The escalation requirement parses as ADDED and passes strict validation with its meaning unchanged.
- A malformed requirement heading in an ADDED section of a touched change fails the repository gate with a message that says where it is and how to fix it.
- The failure occurs even when the same section contains a valid requirement.
- Focused tests cover the failing and the corrected forms.

Non-Goals:

- Changing runtime escalation behaviour or event payloads.
- Editing `verdict/openspec_vendor/` or the external CLI.
- Replacing or weakening either existing check.
- Linting MODIFIED, REMOVED or RENAMED sections, or untouched changes.
- Rewriting any other spec content.

## Decisions

1. **Edit the escalation spec explicitly.** In `openspec/changes/escalate-to-subscription-tier0/specs/escalate-to-subscription-tier0/spec.md`, replace the line 63 heading with `### Requirement: escalation_exhausted event source for t==1`. Limit the edit to that requirement block, lines 63–73 at the pinned revision.

2. **State the existing behaviour normatively.** Keep the existing facts and express them with SHALL. The block must say:
   - For `last_selected_tier=1`, `_drive` SHALL emit `escalation_exhausted` after the lazy tier-0 selection attempt finds no candidate, and `_record_failure` SHALL NOT emit it.
   - For `last_selected_tier=0`, `_record_failure` SHALL still emit it.
   - Both events SHALL include `from_tier`, `judged_failure_count` and `reason`.
   - The `_drive` event SHALL additionally include `capacity_classes_allowed`, listing the classes in effect for the failed attempt.

3. **Add two scenarios to that requirement.** One covers tier 1 with no qualifying tier-0 candidate, and one covers tier 0 reaching the judged failure threshold. Both describe current behaviour. If the existing text contains a detail not listed in decision 2, keep that detail.

4. **Put the new check in `scripts/check_openspec_vendor.py`.** This gate is repository-owned and already runs in CI for touched changes. Patching the vendored validator or the CLI is prohibited, and a separate script would need extra CI wiring.

5. **Define a malformed heading narrowly.** While an `## ADDED Requirements` section is active, inspect heading-like lines beginning with one to six hashes, including forms without a space after the hashes. Take the text before the first colon, or the whole heading if there is no colon. If it contains the word Requirement in any letter case, the line must have the exact form `### Requirement: <non-empty name>`. Anything else is malformed. This catches operation prefixes, wrong levels, wrong case, a missing colon, missing space after the hashes and an empty name. Scenario headings that mention a requirement only after the colon are not flagged. Boundary tests must include level-one and level-two requirement headings beside a valid sibling.

6. **Respect Markdown structure.** Ignore lines inside fenced code blocks so that examples do not fail the gate. The ADDED section ends at the next level-one or level-two heading; check that boundary heading for a malformed requirement before closing the section.

7. **Evaluate every heading independently.** Report all malformed headings in every delta spec of each touched change. A valid sibling requirement must not suppress a failure.

8. **Make failures actionable.** Each failure names the spec file, line number, offending heading and expected form `### Requirement: <name>`, then causes a non-zero exit using the script's existing failure convention.

9. **Add to the existing checks.** Reuse the gate's selection of touched changes and still run the vendored validator. Aggregate the results so that a pass from either check cannot hide a failure from the other. Leave the strict CLI step in CI unchanged.

10. **Prove that the requirement is really validated.** A passing strict run is not enough, because the original defect also passed. Use a negative control: in a disposable copy, remove the new scenarios and confirm that strict validation fails on this requirement. Never commit that copy.

## Risks / Trade-offs

- **The touched escalation change may expose unrelated vendored-validator failures.** Mitigation: run the vendored validator against that change before implementation. If it reports an unrelated failure, stop and raise it instead of widening the edit.
- **The heading rule could flag explanatory headings that use the word Requirement.** This is accepted because such headings are ambiguous in an ADDED section, and the message explains the correction. Code fences are excluded.
- **The gate covers only touched changes.** An untouched malformed heading would not be reported until its change is edited. The issue states there are no others, and this keeps the gate's current scope.
- **Rewording could alter meaning.** Mitigation: compare the old block, the new block and the runtime code in review.
- **The local CLI may differ from CI.** Mitigation: record the local version and also run the pinned CI command.

## Security / trust implications

The new check reads Markdown from the checkout as data. It does not execute content, use the network or need credentials. Failure output contains only repository paths, line numbers and heading text. The change strengthens trust in the spec contract by removing a silent pass. Unreadable or undecodable delta files must fail the gate and must not be skipped.

## Routing / context / memory implications

There is no change to route admission, ranking, escalation, capacity classes or event emission. The corrected spec describes existing `_drive` and `_record_failure` behaviour, so workers that read it as context receive an accurate, validated requirement. No memory writes or context-pack changes are required.

## Migration / rollback

No data or configuration migration is needed. The spec correction and gate check should land together so that the gate never rejects the repository's own touched change. To roll back, revert the change commit. If only the gate misbehaves, its addition and tests can be reverted while keeping the valid spec correction. Rollback does not affect runtime behaviour.

## ADR impact

No new or amended ADR is required. The change enforces the existing OpenSpec delta format in an existing repository gate and respects the existing vendoring rule. It makes no architectural or routing policy decision.
