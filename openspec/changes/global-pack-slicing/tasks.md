# Tasks

## 1. Pack store and slicer

Owner: implementer. Verify: `uv run python -m pytest -q tests/test_global_pack.py`

- [x] 1.1 Add `verdict/orchestration/global_pack.py` with item schema, store, slicer, staleness, withdrawal and miss attribution.
- [x] 1.2 Wire hydration in `verdict/orchestration/run.py` and receipt projection in `verdict/orchestration/receipt.py`.
- [x] 1.3 Withdraw contradicted items after a verified node in `verdict/orchestration/runtime.py`.

## 2. Tests

Owner: implementer. Verify: `uv run python -m pytest -q tests/test_global_pack.py tests/test_orch_receipt.py`

- [x] 2.1 Cover binding, deterministic slice, staleness, withdrawal, miss attribution and receipt counts.

## 3. Gates

Owner: implementer. Verify: ruff, mypy, reachability, lint gates, OpenSpec validate.

- [x] 3.1 Run the story gates listed in the pull request.
- [ ] (post-merge) 3.2 Evaluate the sliced pack against a same-budget control on a live run.
