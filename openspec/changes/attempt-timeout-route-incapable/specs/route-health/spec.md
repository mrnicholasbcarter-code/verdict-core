# Spec Delta

## ADDED Requirements

### Requirement: Attempt timeouts are not route-incapable evidence
The system SHALL record an attempt timeout as run-local evidence with an expiry and SHALL NOT
record it as machine-wide route-incapable.

#### Scenario: Timeout in one run
- **WHEN** an attempt on a route ends by timeout
- **THEN** other runs on the machine do not treat the route as cooling because of it

### Requirement: Provider failures keep machine scope
The system SHALL keep machine-wide scope for probe failures and provider-reported failures.

#### Scenario: Provider rate limit
- **WHEN** a provider reports a rate limit for a route
- **THEN** every run on the machine sees the route as cooling until it expires

### Requirement: Health cache writes are serialized and fail closed
The system SHALL hold a cross-process lock around each cache read-modify-write and SHALL treat
an unreadable cache as unknown, never as healthy.

#### Scenario: Two writers
- **WHEN** two processes record results at the same time
- **THEN** both results are present afterwards

#### Scenario: Corrupt cache file
- **WHEN** the cache file cannot be parsed
- **THEN** no route is reported healthy because of it
