## Why

#1544: in `verdict orchestrate --capacity free,subscription` every worker attempt on a `claude/*` subscription route is denied (`opaque_route_disallowed`, detail "opaque/combo route is not a concrete auditable identity") while the planner lane selects the same route. `verdict/free_tier_admit.py` has `_COMBO_PREFIXES = {"claude", "combo"}`, so `_is_combo_identity()` classifies every `claude/*` id as an OmniRoute combo. The live catalog has 15 `claude/*` concrete subscription models and no `combo/*` ids.

## What Changes

- Remove `"claude"` from `_COMBO_PREFIXES`; `combo/*` stays an opaque combo prefix.
- Regression tests: `claude/*` is not a combo identity; `combo/*` still is.

## Impact

- `verdict/free_tier_admit.py` (`_COMBO_PREFIXES`)
- `tests/test_claude_prefix_not_combo.py` (new)

## Capabilities

### Modified Capabilities
- `opaque-nested-routes`: only `combo/*` ids are combo identities in free-tier admission.

## Evidence boundary

KNOWN: `tests/test_claude_prefix_not_combo.py` has 3 tests; the two `claude/*` tests fail on `origin/main` and pass with the change.
KNOWN: serve-receipts.db decision receipt 2026-12-14 09:07:15 contains `"model":"claude/claude-fable-5-2","reason":"opaque_route_disallowed"`.
NOT AVAILABLE: installed-main worker attempt on a `claude/*` route no longer denied `opaque_route_disallowed`. Task 2.2 gates Done.
NOT AVAILABLE: the original reason `claude` was added in 9c61a62f (#505); no stated reason was found.

## Acceptance criteria

- `_is_combo_identity("claude/claude-fable-5-2")` is false; `_is_combo_identity("combo/anything")` is true.
- Opaque (`auto/*`, `combo/*`, `router/*`, `virtual/*`) routes remain dropped; no other admission check is relaxed.
- Each behaviour above has a test; the Evidence boundary says which fail without the fix.
