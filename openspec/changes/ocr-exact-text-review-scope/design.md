# Design: Exact document selection for OCR

## Context

The existing additive rule covers ordinary tests, not text documents. In the operator's offline OCR v1.12.9 `review --preview`, an empty include left `sample.py` selectable but dropped `README.md` as `unsupported_ext`. Exact `README.md` restored selection; an explicit exclude still won. Root and nested README entries each matched only their own path, and `docs/notes.txt` worked with an exact include. An empty include is not a whitelist. These observations establish filtering behavior, not completed review.

## Goals / Non-Goals

Restore review of changed Markdown and text documents without changing OCR defaults for other files. Do not alter reviewer selection, timeout policy or the evidence required for a pass.

## Decisions

1. Replace `_changed_ordinary_test_paths` with `_changed_ocr_include_paths` at the `OpenCodeReviewer` call and in direct tests. Use the injected `differ` for `repo`, `base_ref`, `head_ref` only. No tree scan or task-derived paths. Preserve first occurrence and exact spelling.
2. Read `_git_diff_names` with `--name-only -z` and split on NUL. Line splitting, trimming and rewriting backslashes can redirect a rule to another file. Never guess at quoted names. Reject an unrepresentable intended target with review `ERROR` before sibling coverage can mask it. A lookup failure is different: retain the empty include fallback, inventing neither names nor coverage.
3. Apply `_is_ocr_protected_path` before either allowance. Keep `_looks_like_ordinary_ocr_test_path` unchanged; otherwise allow only a nonempty stem with a final lowercase `.md` or `.txt` suffix. Including every changed file would override unrelated filtering; a docs-only skip would bypass review.
4. Reuse `_write_ocr_changed_test_include_rule`, isolated `HOME` and `--rule` pointing to ephemeral `review/verdict-ocr-changed-test-include.json`. For `README.md`, `sample.py`, `tests/test_calc.py`, `notes.txt`, `generated/guide.md` in order, write exactly `{"include":["README.md","tests/test_calc.py","notes.txt"]}`. Omit `exclude` even when empty. Keep default, custom and security exclusions; never retry with broader scope.

## Risks / Trade-offs

A literal Git name can be a pattern to OCR. Blocking an ambiguous target may stop an otherwise reviewable mixed change, but avoids silently selecting a sibling instead.

### Security / trust implications

Treat names as untrusted data. Do not expand patterns, override exclusions or treat a selected document as proof that it was reviewed.

### Routing / context / memory implications

The reviewer can receive additional changed documents within the existing budget. No new provider routes, memory writes or context sources are introduced.

## Migration / rollback

No persistent migration is needed. Reverting the selector and its tests restores the previous test-only rule. Document-only changes may then block on zero coverage again; do not bypass the veto.

## ADR impact

No decision on reviewer independence, authorization or merge policy changes. This change only affects which paths the existing reviewer can select.

## Boundaries and verification

Keep independent and security review, route/family exclusions, aliased-pool and identity checks, budgets, retries, provider recovery and `_interpret` unchanged. A rule is input, not positive evidence. Do not introduce a new per-file PASS predicate: file-specific evidence is required for live acceptance of this fix.

Use an injected differ and `FakeRunner` to check the actual rule and interpretation offline, plus Git filename parsing regressions. Candidate previews check selection only. Real acceptance requires installed merged main, the operator's live gateway and real `~/.verdict`. Record the date, installed SHA, OCR version, commands, raw output, run directory and reviewer route/family. In a fresh throwaway Git repository with a committed `README.md`, run:

```sh
verdict orchestrate "Add one line 'hello' to README.md" --repo <throwaway-repo> --capacity free,subscription --run-deadline 900 --runs-dir <fresh-runs-dir>
```

Repeat with a committed `notes.txt` and corresponding prompt, then with the sole changed document explicitly excluded. Use fresh runs directories. Correlate the validated diff, rule, `review/ocr-raw.json` and `receipt.json` for each run. Neither mocks, previews, unrelated coverage nor a timeout demonstrate acceptance.
