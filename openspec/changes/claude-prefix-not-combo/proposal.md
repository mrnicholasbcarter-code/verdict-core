## Why

#1544: in `verdict orchestrate --capacity free,subscription` every worker attempt on a `claude/*` subscription route is denied (`opaque_route_disallowed`, detail "opaque/combo route is not a concrete auditable identity"), while the planner lane selects the same route. Cause: `verdict/free_tier_admit.py` `_COMBO_PREFIXES = {"claude", "combo"}`, so `_is_combo_identity()` classifies every `claude/*` id as an OmniRoute combo. The live catalog has 15 `claude/*` concrete subscription models and no `combo/*` ids.

## What Changes

- Remove `"claude"` from `_COMBO_PREFIXES`; `combo/*` stays an opaque combo prefix.
- Regression test: `claude/*` ids are not combo identities; `combo/*` still is.

## Impact

Admission fail-closed behavior for opaque and combo routes is unchanged. Concrete `claude/*` models become admissible to the free-tier/worker admission path subject to every other admission check.
