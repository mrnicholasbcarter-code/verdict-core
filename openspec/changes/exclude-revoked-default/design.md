## Context

A positive passport and an active dispatch revocation can coexist. A confirmation alone cannot clear an identity fence.

## Decision
Scope is ordinary default chat and responses only. Skip Messages, execution-path requests and assignments. Filter after Top-K truncation; alternatives are guaranteed only within the already available shortlist. Never refill an empty shortlist. Resolve provider from the same catalog as final proof creation.

Filter the existing bounded ordinary candidate set before confirmation using the same gateway origin, catalog provider, model, route and task profile as the relay. Read the dispatch cache once per selection. Reuse revocation_is_active; never reset state. Record an exclusion per removed candidate. Preserve order, capacity policy, explicit pins and confirmation limits. No eligible remainder means no send. Keep final proof creation and atomic permit validation authoritative against races.

## Alternatives

Retrying after denial would add dispatch attempts. Filtering only after confirmation can strand the request when only one candidate was confirmed. Clearing revocations on a new passport would defeat the identity fence.

## Risks and rollback

Scope drift could exclude unrelated traffic. Test profile isolation, expiry, explicit requests and racing revocation. Revert the prefilter if necessary; permit enforcement remains independent.
