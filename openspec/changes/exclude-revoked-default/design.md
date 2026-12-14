# Design

## Context

A positive passport and an active dispatch revocation can coexist. A confirmation alone cannot clear an identity fence. Before this change the default chooser could confirm and select a revoked route, which the relay then refused.

## Goals / Non-Goals

Goals: ordinary default chat and Responses requests skip actively revoked scopes and use an admissible shortlisted alternative when one exists.

Non-Goals: Messages, execution-path requests and worker assignments; refilling a shortlist emptied by exclusions; changing provider identity matching; clearing or expiring revocations.

## Decisions

- Filter inside the confirmation gate after Top-K truncation (`shortlist_for`), via an `is_revoked` callback, so it applies on the candidate-pool, cached-confirm and unpooled serve paths alike.
- Build scope with the same gateway origin, catalog provider, model, route and task profile as the relay; reuse `revocation_is_active`; never reset state.
- Record `NamedDrop(route, "dispatch_revoked")` per removed route. Preserve order, capacity policy, explicit pins and confirmation limits. No survivor means no send.
- Final proof creation and atomic permit validation stay authoritative against races.

## Risks / Trade-offs

Scope drift could exclude unrelated traffic; tests cover profile, gateway, provider and protocol isolation, recovery expiry, explicit requests and a revocation racing dispatch. Not refilling means a request whose shortlist is all revoked fails closed even if a lower-ranked route would work; that is deliberate to keep the confirmation budget bounded.

## Security / trust implications

Only subtracts candidates. No new trust is granted, no revocation is cleared, and relay and permit checks are unchanged, so a mismatched identity still cannot be dispatched.

## Routing / context / memory implications

Changes which shortlisted route serves an ordinary default request when the preferred one is revoked. Reads the dispatch health cache once per selection. No context or memory changes.

## Migration / rollback

No data migration. Roll back by reverting the commit; relay and permit enforcement remain independent, so rollback restores the previous fail-at-relay behaviour.

## ADR impact

None. Consistent with the existing dispatch-permit and scoped-revocation decisions.
