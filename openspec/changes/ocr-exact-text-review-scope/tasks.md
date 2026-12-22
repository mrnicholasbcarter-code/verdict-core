# Tasks: Exact document selection for OCR

## 1. Focused offline regression

- [x] 1.1 Check the actual `--rule` JSON for README-only, nested `.txt`-only and mixed changes. All three assertions failed on the pinned baseline and pass with the new selector. The rule has no `exclude` or extra source paths.
- [x] 1.2 Test existing test layouts, all four nested mixed-case protected components, duplicates, root/nested names, empty stems, suffix near misses, empty diff and lookup failure. Verify literal Git names and fail closed on an unrepresentable eligible path even with a valid sibling. The final classifier regression fails with separator normalization restored and passes with literal names.
- [x] 1.3 Wire exact NUL-delimited diff names and the combined helper into the existing reviewer. Preserve exclusions, isolated HOME, security and independence checks, artifact and invocation contracts.
- [x] 1.4 Run `python -m pytest -q tests/test_orch_review.py` — 75 passed. A README rule does not override skipped, zero or missing coverage; clean, identified results with positive coverage can pass.
- [x] 1.5 Run `openspec validate ocr-exact-text-review-scope --strict` — valid.
- [x] 1.6 Run the eight OCR v1.12.9 offline preview cases: empty versus exact README, root/nested isolation, `.txt`, mixed with default source, protected-only and explicitly excluded. All matched expected selection; preview is not live review evidence.

## 2. Installed merged-main acceptance

- [ ] (post-merge) 2.1 Run the design's README command on installed merged main with the live gateway. Record revision, OCR version and run evidence. Verify a validated README-only diff, exact rule, actual independent review of README in raw OCR output, non-skipped positive coverage, clean PASS and receipt showing progress past review.
- [ ] (post-merge) 2.2 Repeat with a one-line `notes.txt`-only change and fresh runs directory. Record the same file-specific rule, raw review, coverage, PASS and receipt evidence.
- [ ] (post-merge) 2.3 Explicitly exclude the sole changed document on the same installation. Record the rule, raw no-selection result and blocked `ERROR` receipt; confirm no broader retry or bypass.
