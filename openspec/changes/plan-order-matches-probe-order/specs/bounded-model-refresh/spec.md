# Spec Delta

## ADDED Requirements

### Requirement: The manual refresh plan SHALL list routes in the order they will be probed

The numbered route list of a manual refresh plan SHALL follow the order the
coordinator probes those routes: priority band first, then providers in turn,
each provider's routes by rank and then route id. The plan SHALL NOT
group the numbered list by capacity class. The capacity groups disclosed for
consent are unchanged. The route cap SHALL still keep prepaid routes ahead of
UNKNOWN and METERED ones when it drops routes, and ordering SHALL NOT add or
remove a route.

#### Scenario: Printed order equals probe order
- **GIVEN** a plan with a METERED route and an UNKNOWN route whose probe order differs from capacity-group order
- **WHEN** the plan is printed and then executed with concurrency 1
- **THEN** the routes are numbered in the order the transport sees them
- **AND** the set of probed routes equals the set of printed routes

#### Scenario: The route cap still drops costly routes first
- **GIVEN** more eligible routes than the route cap, including METERED routes
- **WHEN** the plan is built
- **THEN** the routes dropped by the cap are the ones latest in capacity-group order

#### Scenario: The plan lists only the alias-family member the coordinator probes
- **GIVEN** two routes in one alias family and one other route
- **WHEN** the plan is printed and then executed
- **THEN** the plan lists the same routes the transport sees, with one member of the family
- **AND** the plan lists no route the coordinator will not probe

#### Scenario: The route cap applies before alias collapse and does not back-fill
- **GIVEN** a route cap of 2 and three eligible routes, two of them in one alias family and ranked ahead of the third
- **WHEN** the plan is printed and then executed
- **THEN** the cap keeps the two alias-family members, and alias collapse then drops the duplicate
- **AND** the freed slot is not back-filled by the third route
- **AND** the printed plan and the routes the transport sees are the same single route
