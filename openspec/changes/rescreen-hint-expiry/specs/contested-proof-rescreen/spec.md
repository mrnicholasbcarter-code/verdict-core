# Spec Delta

## ADDED Requirements

### Requirement: Rescreen hints expire after 24 hours

A rescreen hint SHALL stop counting 24 hours after it was queued, whether or not the screen ever sends that route a turn. `HealthCache.rescreen_requests()` SHALL NOT return an expired hint. Every cache save SHALL leave expired hints out of the file. A hint whose timestamp cannot be read, or is more than one hour in the future, SHALL be dropped. Queuing a hint for a route that already has one SHALL restart its 24 hours. `HealthCache.complete_rescreen` SHALL still remove a hint at once after the screen sends that route a turn.

A hint is a scheduling hint only. Expiring or keeping one SHALL NOT write or change any health entry, proof record, eligibility result or dispatch permission.

Hints already in the cache when this requirement ships SHALL be cleared by the same rule: the first cache save drops every hint older than 24 hours. No migration step and no operator action is required, and a later save changes nothing further.

#### Scenario: A hint older than 24 hours is dropped on read

- **GIVEN** a cache holding a hint queued 24 hours and one second ago and a hint queued 23 hours 59 minutes ago
- **WHEN** `rescreen_requests()` is read
- **THEN** only the newer route is returned

#### Scenario: A hint older than 24 hours is dropped on save

- **GIVEN** a cache file holding an expired hint and a fresh hint
- **WHEN** any writer saves the cache (`save` or `merge_and_save`), even one that never touches hints
- **THEN** the file holds the fresh hint and not the expired one
- **AND** the file holds no `rescreen_requests` key when no hint is live

#### Scenario: The existing backlog clears itself once

- **GIVEN** a cache file holding hundreds of hints older than 24 hours and one hint two hours old
- **WHEN** the first writer saves the cache
- **THEN** only the two-hour-old hint remains
- **AND** a second save leaves the file byte for byte unchanged

#### Scenario: The screen still consumes a hint

- **GIVEN** a fresh hint for a route
- **WHEN** the screen sends that route a turn and calls `complete_rescreen`
- **THEN** the hint is removed
- **AND** other fresh hints remain

#### Scenario: Hints never change health

- **GIVEN** a cache with a healthy route entry and an expired hint
- **WHEN** the cache is saved
- **THEN** the route entry is unchanged
