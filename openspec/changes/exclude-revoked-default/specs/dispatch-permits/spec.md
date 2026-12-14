# Spec Delta

## ADDED Requirements

### Requirement: Ordinary default selection respects scoped revocations

Ordinary live default chat and responses selection within the existing shortlist with dispatch context SHALL exclude actively revoked route scopes before confirmation without expanding its existing budget or weakening final dispatch checks.

#### Scenario: Preferred route revoked
- **WHEN** an ordinary default choice contains a revoked preferred route and an independently admissible alternative in that shortlist
- **THEN** only the alternative may be confirmed and selected and the exclusion is recorded

#### Scenario: No surviving candidates
- **WHEN** every candidate is actively revoked for this scope
- **THEN** no upstream send occurs

#### Scenario: Scope and time isolation
- **WHEN** a revocation belongs to another profile, gateway, provider or protocol or is inactive under the existing recovery rule
- **THEN** that revocation does not exclude the candidate

#### Scenario: Late revocation
- **WHEN** a scope is revoked after selection but before permit commit
- **THEN** dispatch remains denied
