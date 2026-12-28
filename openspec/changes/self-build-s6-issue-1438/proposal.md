# Self-Build S06 proof runner, metrics, and fault harness (#1438)

## Why

Issue [#1438](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1438) requires a production path that can prove installed Verdict builds stories, recover from labeled faults, and record the ten S06 measurements. The cheap evidence pass on `main` recorded that `SelfBuildProof`, the S06 metrics, and the four named fault types were absent.

## What Changes

- Add `SelfBuildProof` and `verdict self-build-proof` to run doctor, `verdict story run`, closeout status, metrics, and labeled fault drills. The runner never merges.
- Implement the ten S06 metrics with documented formulas. Missing timestamps, tokens, or intervention fields fail closed.
- Implement `planner_timeout`, `worker_crash`, `ci_failure`, and `network_partition` against real processes, environment, and TCP ports. Receipts keep `fault_injected` and `fault_type`.
- Add `--proof-mode`, `--fault`, and `--measurement-output` on `verdict orchestrate`, and `--proof-mode` / `--measurement-output` on `verdict closeout run`.

## Capabilities

### New Capabilities

- `self-build-s06-end-to-end-proof`: proof runner, S06 measurements, labeled fault injection, and autonomous-claim rules.

### Modified Capabilities

- `verdict-orchestrate`: proof-mode flags for labeled S06 faults and measurement emission.

## Impact

Touches the CLI, orchestration receipt projection, closeout proof-mode validation, and new S06 modules. No admission, spend, or merge-authority change. Live consecutive real-story runs remain post-merge.

## Evidence boundary

- **KNOWN:** `verdict story run` is the production lifecycle entry on `main`. Doctor, closeout, receipts, and merge guards already exist. S06 metrics and the four named faults were absent before this change.
- **INFERRED:** Fixture and process-level tests establish formulas, fail-closed inputs, and real fault injection. They are not live autonomous proof.
- **NOT AVAILABLE:** Installed-main consecutive real-story runs, independent confirmation, and reviewer sign-off.

## Acceptance criteria

- `verdict self-build-proof` refuses a non-green doctor, refuses unauthorized merge, and writes `SELF_BUILD_PROOF.md` with formulas, limitations, recovery, and a reviewer sign-off section.
- Each of the ten metrics matches its documented formula on known inputs; missing critical fields do not become zero.
- Each of the four fault types injects for real, labels `fault_injected` and `fault_type`, recovers, and is excluded from the real failure rate.
- Manual intervention or a supplied DAG/scope labels the run `assisted`.
