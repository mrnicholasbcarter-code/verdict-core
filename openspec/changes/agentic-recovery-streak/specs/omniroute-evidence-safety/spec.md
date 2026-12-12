# Spec Delta

## MODIFIED Requirements

### Requirement: A cached or emergency-fallback probe reply SHALL NOT count as proof
A probe reply that OmniRoute marks as a cache hit or an emergency fallback SHALL NOT count as healthy, ready, liveness, tool or agentic proof. The probe SHALL fail closed with the named reason. Prove-at-rest probes SHALL decide this before any health or capability persistence: they SHALL write no route health or capability entry for it and SHALL NOT refresh existing proof, which ages out by its own TTL. The probe runner SHALL NOT count it toward quarantine. Acceptance SHALL NOT record a recovery failure for it.

#### Scenario: Cached reply on a route with earlier proof
- **WHEN** a prove-at-rest cycle re-probes a route whose earlier proof is still usable but due for refresh, and the chat reply is marked as a cache hit or emergency fallback
- **THEN** the stored entry for the route is unchanged
- **AND** no tool request is sent

#### Scenario: Agentic screen with a fallback turn
- **WHEN** an identify screen's third agentic turn is marked as an emergency fallback
- **THEN** the screen result is `omniroute_emergency_fallback`
- **AND** the screen never enters the health-cache write path for that route

#### Scenario: Cached liveness probe
- **WHEN** the probe runner receives a 200 reply marked as a cache hit
- **THEN** the observation is not ready
- **AND** its error class is `omniroute_cache_hit`
- **AND** the consecutive failure count does not grow

#### Scenario: Cached tool probe
- **WHEN** the prove-at-rest chat phase passes and the tool phase reply is marked as a cache hit
- **THEN** the full probe writes no health
- **AND** its no-write reason is `omniroute_cache_hit`

#### Scenario: Emergency fallback on an agentic turn
- **WHEN** an agentic probe turn is marked as an emergency fallback
- **THEN** no agentic capability entry is written for the route

#### Scenario: Acceptance tool check on a cached turn
- **WHEN** the acceptance tool check receives a reply marked as a cache hit on turn 1
- **THEN** the route outcome is `fail` with detail `turn1: omniroute_cache_hit`
- **AND** no recovery failure is recorded for the route

#### Scenario: Eligibility health probe on a fallback reply
- **WHEN** the eligibility health probe receives a reply marked as an emergency fallback
- **THEN** the result is unhealthy with category `omniroute_emergency_fallback`
