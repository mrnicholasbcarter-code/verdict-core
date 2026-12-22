## Why

In #1552 the worker validated a one-line `README.md` change (`3acc354`), but OCR skipped review with “Review skipped: no items were selected.” and `files_reviewed: 0`. Verdict correctly blocked the run. Offline OCR v1.12.9 previews traced the omission to `unsupported_ext`, not a faulty coverage veto.

## What Changes

- Extend the existing additive test rule with exact changed ordinary `.md` and `.txt` paths in both document-only and mixed diffs. Preserve default source selection, protected paths and explicit excludes.
- Block review if a known target cannot be expressed literally. Never bypass independent or security review, count a rule as coverage or weaken a veto.

## Evidence boundary

- **KNOWN:** Preview selects exact document paths and respects explicit exclusions. The offline tests read the rule emitted by the reviewer.
- **INFERRED:** Restoring selection should allow a real review of the changed document.
- **NOT AVAILABLE:** Installed merged-main receipts for these cases.

## Acceptance criteria

The rule names only eligible changed paths, without adding unrelated files. On installed merged main, README-only and text-only runs must show review of the actual document, positive coverage and a clean independent verdict. Excluding the only document must block the run without retrying with a broader rule.

## Capabilities

### Modified Capabilities

- `orchestration-review-coverage`: add a scope requirement without changing the existing interpretation requirements.

## Impact

Limited to review diff names and rule construction in `verdict/orchestration/review.py` and regressions in `tests/test_orch_review.py`. No new dependencies, OCR configuration changes, artifact migration or timeout changes. The separate code-only 300s timeout is not addressed by #1552.
