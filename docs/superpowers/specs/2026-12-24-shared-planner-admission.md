# Shared planner admission for story drafting (#1271, #1637)

The operator approved using the existing ADR-051 planner qualification for live design drafting. A frontier preference is not proof of band membership. No qualified non-metered route means `route_unavailable`, not a weaker draft. This implements Decision 2 in `openspec/changes/story-spec-drafting/design.md`; it does not authorize another live attempt.

## Approaches

Share inventory, fresh rating computation, exclusions and the planner selection call. Keeping an independent draft ranking would permit drift, and invoking the complete planning loop would generate a work graph before design approval. Neither is appropriate. Preserve ADR-051 frontier-first and its existing fallback only. Preserve worker eligibility and independent review, and keep approval polling independent of model availability. No new scheduler, spend permission, model names or threshold changes.
