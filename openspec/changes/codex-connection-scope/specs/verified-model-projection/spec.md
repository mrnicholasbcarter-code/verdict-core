# Spec Delta: Verified model projection
## ADDED Requirements

### Requirement: Codex limits follow the selectable account and quota bucket

Verdict SHALL evaluate Codex cooldowns for the requested route on each applicable connection before relying on its quota or billing facts. A qualified route key applies to its canonical route. The `spark` bucket covers Spark and Bengalfox models; `codex` covers other Codex models. Unknown scope or invalid expiry SHALL NOT be evidence of availability. Expired windows SHALL NOT block. Concurrent windows on one path end at the last applicable expiry; where all viable paths are cooling the reported retry time SHALL be the earliest safe recovery of those paths, subject to wider limits.

#### Scenario: The other quota bucket is cooling
- **WHEN** a connection has a current Spark cooldown but no restriction on the ordinary Codex bucket
- **THEN** that cooldown alone does not reject an ordinary Codex model, and the inverse holds for a Spark model

#### Scenario: A healthy sibling serves an unbound route
- **WHEN** one account is cooling and a different, entitled, policy-compatible account can serve the unbound route
- **THEN** the cooling account alone does not exclude the route, independently of connection order
- **AND** a route bound to the cooling account does not use a sibling

#### Scenario: All eligible accounts are cooling
- **WHEN** account A is blocked for two and five minutes and account B for three minutes, with no wider restriction
- **THEN** the route is unavailable until the three-minute recovery, regardless of ordering

### Requirement: Availability cannot combine incompatible account facts

Admission, capacity filtering, ranking and pre-dispatch revalidation SHALL use consistent connection scope. Only accounts within the route's bindings may contribute. The gateway's possible choices SHALL be compatible with the selected authorization and billing policy. Verdict SHALL NOT assume that a route proof pins an account. Unknown quota stays unknown. A sibling SHALL NOT erase authentication, permission, payment or applicable route, pool or provider restrictions. Existing proof, tier, spend and confirmation gates remain required.

#### Scenario: Quota belongs to the cooling account
- **WHEN** the only account above the quota floor is cooling and the remaining account is measured below the floor
- **THEN** the route cannot be selected by combining their facts

#### Scenario: An unsafe alternative is possible
- **WHEN** a sibling is unauthorized, selection could use an incompatible billing class, or the required scope cannot be verified
- **THEN** that sibling cannot establish permission to dispatch

#### Scenario: The viable sibling is lost before launch
- **WHEN** the evidence supporting sibling availability disappears or becomes inconsistent after selection
- **THEN** Verdict blocks or reselects before worker dispatch without a new probe or additional spend authority
