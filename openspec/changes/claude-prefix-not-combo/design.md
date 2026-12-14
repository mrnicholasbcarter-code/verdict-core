## Context

`free_tier_admit._COMBO_PREFIXES` was added with `claude` in 9c61a62f (2026-09-17, #505). It feeds `_is_combo_identity()`, which drops catalog identities as `opaque_route_disallowed` (line ~1599) and a sort key (line ~1505). The live catalog now lists `claude/*` as concrete subscription models.

## Goals / Non-Goals

**Goals:** worker-lane admission stops dropping concrete `claude/*` models as combos.
**Non-Goals:** relaxing any other admission rule; changing `is_opaque_route_id` (it already returns false for these ids).

## Decisions

**Remove only `claude`.** `combo` stays. The sibling `_ALIAS_PREFIXES` is untouched.

## Risks / Trade-offs

If an OmniRoute combo is ever named `claude/<x>` it would no longer be dropped by this check. Every other admission check still applies, and the catalog currently contains no such combo.

## Security / trust implications

None: a route must still pass every other admission, identity and receipt check.

## Routing / context / memory implications

Subscription `claude/*` routes become admissible to worker assignment, which is the intended path for the FINISH-PLAN unattended story.

## Migration / rollback

Revert the one-line constant change.

## ADR impact

None.
