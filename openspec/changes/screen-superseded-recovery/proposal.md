# Proposal: a superseded screen probe keeps its recovery transition

Refs #1495. Slow lane (eligibility: the recovery streak decides when a failed FREE or UNKNOWN route is listed again). The operator approves this design before the build merges.

## Why

The approved change `agentic-recovery-streak` (#1466, design approved in #1469) says both the identify screen and the prove-at-rest agentic phase count toward the two-pass recovery streak. The screen does not count when its result is superseded: if another writer saves a newer entry for the route while the screen's probe is in flight, `screen_route` drops the whole result and reports `skipped_newer_evidence`. The prove-at-rest path in the same situation keeps the stored entry and applies only the recovery fields (`HealthCache.record(..., recovery_only_when_older=True)`).

So a passing screen probe that started after the recorded failure gets no credit, and the route needs one more screen cycle (about six hours) to be listed again. It never lists a route wrongly; it only delays one.

## What Changes

- For a trusted, recordable result, when the stored entry is strictly newer than the probe's start, the screen applies the probe's recovery transition the same way the prove-at-rest path does. The newer entry's proof and health fields are unchanged and the result is still `skipped_newer_evidence`.
- A counted agentic failure in that position also applies its transition: recovery starts or restarts, and the failure time only moves forward.
- A tie (stored time equal to the probe start, with a negative state) still writes nothing.
- The superseded probe adds nothing to cycle stats, the auth-failure buffer, pool half-open revocation or the dispatch observation.

## Capabilities

### Modified Capabilities

- `shared-qualification`: adds one requirement. When the identify screen's probe is superseded by a strictly newer write, the probe still moves the recovery streak, as the prove-at-rest path already does, and the newer entry's proof is kept.

### New Capabilities

None.

## Impact

- Code: `verdict/prove_at_rest.py` only (`Prober.screen_route`, and the scoring half of `Prober._record_agentic` moved into a pure `Prober._agentic_result`). Tests in `tests/test_identify_screen.py`.
- A recovering FREE or UNKNOWN route whose passing screen probe overlaps another write to the same route no longer loses that pass. In practice this saves one screen interval (about six hours) in a rare overlap.
- A superseded counted failure now starts or restarts recovery on the screen path, as it already does on the prove-at-rest path (design D3).
- SUBSCRIPTION and METERED routes: their stored recovery fields can move as they already can on the prove-at-rest path, but `agentic_recovery_applies` keeps recovery inert for them, so nothing they show or do changes.

## Acceptance criteria

- An incomplete, untrusted or rate-limited probe keeps its original outcome even if the stored entry is newer (test).
- A trusted passing screen probe that started after the recorded failure counts against the newer entry's recovery state. It raises `agentic_pass_streak` from zero to one or completes recovery if the streak was already one (tests).
- A passing screen probe that finds a newer counted failure does not count (test).
- The newer entry's proof and health fields are unchanged in both cases (test).
- A superseded counted failure restarts recovery without replacing newer proof or moving the recorded failure time backward (test).
- A tie with a negative entry still writes nothing (compare the whole entry in a separate equal-time test).

## What does not change

- The listing rules, the two-pass threshold, the ignore list, the capacity scope (FREE and UNKNOWN only) and the proof-ordering rules of `agentic-recovery-streak`.
- Non-superseded screen results and the prove-at-rest path.
- No new state, option, service or provider call.
