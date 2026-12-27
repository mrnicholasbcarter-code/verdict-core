# Codex connection scope

## Context

[Approved design A](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1724#issuecomment-8127816923) addresses a provider-wide exclusion caused by a connection-specific cooldown. OmniRoute chooses the serving account. Route proof does not pin that choice.

## Goals / Non-Goals

Keep qualified subscriptions available when a compatible sibling can serve the requested bucket. Do not introduce another fallback mechanism, additional probes, paid authority or changes to tier order.

## Decisions

Resolve account, workspace and pool bindings before applying route and bucket restrictions. Spark and Bengalfox use the Spark bucket; other Codex models use the Codex bucket. Take the last applicable reset per path, then the earliest safe path recovery subject to wider limits.

Use the same selectable connections for quota, authorization and price. Keep unknown quota unknown. Revalidate rescued paths before dispatch and block or reselect on missing or inconsistent evidence.

## Risks / Trade-offs

A simple check for any available account can combine one account’s quota with another’s availability. Reject ambiguous choices rather than treating that combination as a usable subscription.

## Security / trust implications

Retain opaque identity markers and sanitized gateway facts only. A sibling cannot override authentication, permission, payment, route, provider or applicable pool denials. Existing proof and confirmation requirements still apply.

## Routing / context / memory implications

Only compatible paths contribute to route eligibility and ranking. Context handling and memory policy are unchanged.

## Migration / rollback

No persistent data migration is required. Reverting the change restores the former conservative exclusion; use the same sanitized cases to check the effect.

## ADR impact

No new authority or architectural boundary is introduced. Existing qualification, spending and dispatch rules remain in force.
