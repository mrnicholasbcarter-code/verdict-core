## 1. Implementation
- [x] 1.1 Failing test: `claude/*` is classified as combo (tests/test_claude_prefix_not_combo.py)
- [x] 1.2 Remove `"claude"` from `_COMBO_PREFIXES` in verdict/free_tier_admit.py

## 2. Verification
- [ ] 2.1 Independent cross-family review of the exact head
- [ ] 2.2 After merge and deploy to installed main: `verdict orchestrate --capacity free,subscription` worker attempt on a `claude/*` route is no longer denied `opaque_route_disallowed`
