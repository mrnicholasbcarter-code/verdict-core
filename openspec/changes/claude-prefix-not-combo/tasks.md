# Tasks

## 1. Implementation

Verify with `pytest tests/test_claude_prefix_not_combo.py`; the two claude tests are red without the change.

- [x] 1.1 Failing test: `claude/*` is classified as a combo identity (tests/test_claude_prefix_not_combo.py)
- [x] 1.2 Remove `"claude"` from `_COMBO_PREFIXES` in verdict/free_tier_admit.py

## 2. Verification

Proof is an independent non-Claude review of the exact head and one installed-main orchestrate run; test evidence alone is not Done.

- [ ] (post-merge) 2.2 After merge and deploy to installed main: a worker attempt on a `claude/*` route in `verdict orchestrate --capacity free,subscription` is not denied `opaque_route_disallowed`
