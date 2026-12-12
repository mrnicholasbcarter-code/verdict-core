# Spec Delta

## MODIFIED Requirements

### Requirement: Passive report orders per-task route pools
The passive report SHALL include `task_pools` for `research`, `specification`,
`implementation`, `review` and `integration`. Hard admission SHALL come before ordering: a
route SHALL NOT be opaque (`auto/*`, `combo/*`), SHALL be in the catalog, live reachable, on a provider with a usable connection, not
cooling down, and without a latest traffic status of 401, 403 or 404. An admitted route with
fresh tool proof for itself or an alias of the same backend model SHALL be `eligible`, unless the route is a FREE or UNKNOWN route recovering from an agentic failure; such a route SHALL be `fallback` with the reason `agentic_recovering`. An
admitted route without fresh tool proof SHALL be `fallback`, which is probation that needs
bounded qualification and SHALL never be dispatch-authorized. Other routes SHALL be counted by
blocking reason only. Eligible and fallback rows SHALL be ordered by task rating
strongest first with unknown last, then route id. Capacity class SHALL be a
membership filter only (``--capacity``), never an order key. Rows sharing a
backend model SHALL collapse to the first row, which lists the others as
`aliases`. The report SHALL keep `dispatch_authorized` false. Passive identify SHALL read tool
proof from the health cache without writing it; an unreadable cache SHALL be reported as
`tool_proof_error: health_cache_unavailable`.

#### Scenario: Stronger rating outranks cheaper capacity
- **WHEN** a subscription route and a free route are both eligible for implementation
- **THEN** the higher task rating is listed first regardless of capacity class

#### Scenario: Capacity filter still narrows membership
- **WHEN** `--capacity free` is passed and a subscription route is eligible
- **THEN** the subscription route is excluded from the pool entirely

#### Scenario: No fresh tool proof is fallback only
- **WHEN** an admitted route has missing, stale or negative tool proof
- **THEN** it is listed under `fallback`, not `eligible`
- **AND** `task_pools.dispatch_authorized` is false

#### Scenario: Aliases collapse to one row
- **WHEN** two route ids resolve to the same backend model
- **THEN** the pool lists one row and names the other route id in `aliases`

#### Scenario: Opaque routes never enter a pool
- **WHEN** an `auto/*` or `combo/*` route is in the catalog and live candidates, with or without fresh tool proof
- **THEN** it is neither eligible nor fallback
- **AND** it is counted under `opaque_route`

#### Scenario: Unknown liveness is not admitted
- **WHEN** the candidates source failed
- **THEN** no route is eligible or fallback
- **AND** the routes are counted under a liveness blocking reason

#### Scenario: Recovering route is fallback
- **WHEN** an admitted route has a fresh agentic pass and is recovering from a failure
- **THEN** it is listed under `fallback` with the reason `agentic_recovering`, not `eligible`
- **AND** a sibling alias with a fresh pass does not make it `eligible`
