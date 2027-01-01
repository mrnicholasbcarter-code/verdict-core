# Design: planner signal hints

## Context

The repository already obtains a `DecisionSignalSetV1` before planning. Its contract rejects unknown signal keys and non-numeric values. The planner lives in `verdict/orchestration/planner.py`, and the receipt code already calculates a first-attempt pass rate per node.

The snapshot omits the literal signal keys, the planner call site and the M0 record. The decisions below avoid depending on thresholds or schema changes. The remaining facts are blocking pre-merge checks, not assumptions of success.

## Goals / Non-Goals

Goals:
- Give the planner the two existing signals as short advisory text.
- Add zero calls and preserve today's behaviour when hints are inactive.
- Measure the result against M0 with the same metric method.

Non-Goals:
- New signals, questions, thresholds, providers or retries.
- Changes to admission, route ranking, node limits, plan validation or review.
- Changes to event, receipt or decision-signal schemas.
- Changing the configured signal mode or its default.

## Decisions

1. **Use a pure renderer.** It takes the existing signal set and mode, and returns text or an empty string. It performs no I/O and reads no environment variables.
2. **Pass the result in process.** The caller that already holds the signal set supplies the rendered text to prompt assembly through an optional argument that defaults to empty. The planner never fetches signals. If the existing path cannot supply the set without another call, implementation stops and returns to design.
3. **Activate only in ADVISORY mode.** SHADOW must not influence planning. Any other or unknown mode also yields no hint.
4. **Use contract keys only.** The renderer selects the single decomposability key and the single ambiguity key declared by the existing contract. It adds no aliases or guesses. An absent, duplicate or differently defined key stops implementation.
5. **Do not interpret scores.** There are no thresholds or high/low labels. The text shows each value and fixed guidance. This requires only that a larger value means more of the named property; inverted polarity stops implementation.
6. **Use one fixed template.** The bracketed fields are the only variable parts:

   ```text
   Advisory planning signals (estimates, not requirements):
   - decomposability: [value]. Consider whether the goal splits into independently verifiable nodes.
   - ambiguity: [value]. Make assumptions and acceptance checks explicit where the goal is unclear.
   The goal, planner rules and validator take precedence over these signals.
   ```

   Contract range text is not repeated in the prompt. Values use Python general formatting with three significant digits.
7. **Require both values.** If either value is missing, boolean, non-numeric or non-finite, omit the whole hint. Partial hints would create another prompt variant to measure. The complete hint is limited to 512 UTF-8 bytes; an oversized result is omitted, never truncated.
8. **Keep planner attempts consistent.** Render once per planning operation and reuse the text wherever the base planner prompt is rebuilt. Existing repair-round counts and limits do not change.
9. **Keep schemas unchanged.** Do not add hint status or a template version to `decision_signals`. Evaluation identifies hinted runs by installed revision, ADVISORY mode and usable recorded signals. If existing evidence cannot establish all three for a run, exclude that run and report the exclusion.
10. **Fix the comparison rule now.** Use the M0 record's metric method and eligibility rules. Pass only if the observed rate is strictly above M0 and the sample has at least as many eligible nodes. Choose the start point before reading results, and include every eligible run from that point until the sample is filled.
11. **Surface the invariant reading for approval.** AGENTS.md says advisory signals may reorder only. This design reads that rule as governing route candidates, because it appears in the admission and ranking invariant. Hints cannot add, remove or reorder candidates. The reviewer must accept this reading explicitly; rejection blocks the change.

## Risks / Trade-offs

- **Poor signals may mislead the planner.** Fixed advisory wording and the unchanged validator limit the effect. Failure to beat M0 leads to rollback.
- **Neutral wording may produce less lift than threshold rules.** It avoids inventing thresholds without calibration evidence.
- **A comparison with M0 is observational.** Changes in models or workload can affect it. The report must state known differences and must not claim causation.
- **Extra prompt text uses tokens.** The 512-byte limit bounds this cost, and no call is added.
- **Omitted hints can go unnoticed.** Evaluation must report excluded runs and their reasons.

## Security / trust implications

Signal output is untrusted advisory data. Only two validated finite numbers enter the fixed template. Provider prose, task summaries, error bodies and unknown keys are never copied into the hint. The change needs no credential access and logs no new prompt content. Hints cannot override admission, validation, review or acceptance gates.

## Routing / context / memory implications

Routing is unchanged: no candidate is admitted, excluded or reordered by this feature. Planner context grows by at most 512 bytes plus existing section separators. No hint is written to memory or worker context packs. The existing signal call and its timeout remain unchanged.

## Migration / rollback

No data migration is needed. Existing runs remain readable because no persisted schema changes. Deployment does not change the signal mode.

Roll back by reverting the change. Where the operator already controls the mode, moving from ADVISORY to SHADOW also disables hints, but it may disable other advisory behaviour too. Roll back if hints add a call, alter candidates, or fail to exceed M0 on the completed sample.

## ADR impact

No ADR edit is proposed. The change preserves the control-plane boundary and candidate invariants under the reading in decision 11. If the reviewer finds that the advisory rule also forbids prompt guidance, stop and obtain an operator-approved policy or ADR change before implementation.
