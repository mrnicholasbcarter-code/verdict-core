# Tasks

## 1. Plan order

- [x] 1.1 Add red tests: printed order equals probe order at concurrency 1, the issue's metered/unknown case, and the route cap. Verify each fails without the fix.
- [x] 1.2 Add `order_candidates` in `verified_refresh.py`, used by `select_candidates` and by the manual plan.
- [x] 1.3 Order the survivors of the route cap with `order_candidates`; keep capacity-group order for the cap. Verify with `tests/test_verified_model_refresh.py`.

## 2. Docs

- [x] 2.1 CHANGELOG entry and HOW_IT_WORKS line. Verify with `scripts/check_doc_links.py`.
- [x] 2.2 This OpenSpec delta. Verify with `scripts/check_lint_gates.py`.
