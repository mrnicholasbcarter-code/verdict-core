# Spec Delta

## ADDED Requirements

### Requirement: A counted agentic failure starts a recovery streak

The health cache SHALL record a recovery state on an exact-route entry. A counted failure SHALL set the route recovering with a pass streak of 0, the failure time and the failure source. A counted failure is an agentic probe result that did not pass the tool test, with category `ok`, `timeout` or `upstream`. A timeout on the first turn SHALL count, even when the existing rule keeps the older proof and its timestamp. Results in the categories `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale` and `model_mismatch`, and any other category, SHALL neither count nor reset the streak.

#### Scenario: Turn-1 timeout keeps the proof and starts recovery

- **GIVEN** an exact route with an agentic pass older than the new result
- **WHEN** the screen's tool test records a timeout on its first turn
- **THEN** `agentic_ok` and `agentic_checked_at` keep their earlier values
- **AND** the entry is recovering with a streak of 0 and the failure time of the timeout

#### Scenario: Later-turn timeout starts recovery

- **GIVEN** an exact route with an agentic pass
- **WHEN** the screen's tool test answers turn 1 and times out on a later turn
- **THEN** the proof is revoked as today
- **AND** the entry is recovering with a streak of 0

#### Scenario: Rate limit neither counts nor resets

- **GIVEN** a route that is recovering with a streak of 1
- **WHEN** the screen's tool test records a 429
- **THEN** the streak stays 1 and the failure time does not change

### Requirement: Only the screen's tool test advances the streak

A passing agentic probe result, strictly newer than the entry's `agentic_checked_at`, SHALL raise the streak of a recovering route by one. At 2 consecutive passes the route SHALL stop recovering and the recovery fields SHALL be cleared. Gateway traffic, single-call and liveness probes, and session evidence SHALL carry the recovery fields over unchanged. Session evidence SHALL NOT start recovery, advance the streak or end recovery.

#### Scenario: Two passes end recovery

- **GIVEN** a recovering route with a streak of 0
- **WHEN** two screen tool tests pass in order
- **THEN** after the first the streak is 1 and the route is still recovering
- **AND** after the second the route is not recovering

#### Scenario: Failure between passes resets

- **GIVEN** a recovering route with a streak of 1
- **WHEN** a counted failure is recorded
- **THEN** the streak is 0 and the failure time is the new failure's time

#### Scenario: Traffic and session evidence do not count

- **GIVEN** a recovering route with a streak of 1
- **WHEN** gateway traffic succeeds, a single-call probe passes, and a session pass is recorded
- **THEN** the streak is still 1 and the route is still recovering

### Requirement: Entries written before recovery state keep their listing

An entry with no recovery field SHALL be read as follows. With `agentic_ok` true it is not recovering. With `agentic_ok` false and `agentic_checked_at` set it is recovering with a streak of 0 and a failure time equal to `agentic_checked_at`. With no `agentic_checked_at` it is not recovering. Loading, saving and merging such an entry SHALL NOT fail or change its listing.

#### Scenario: Qualified legacy entry stays listed

- **GIVEN** an entry saved before this change with a fresh `agentic_ok` true
- **WHEN** it is loaded and `agentic_capability()` is evaluated
- **THEN** `qualified` is true and `recovering` is absent

#### Scenario: Failed legacy entry needs two passes

- **GIVEN** an entry saved before this change with `agentic_ok` false and an `agentic_checked_at`
- **WHEN** one screen tool test passes
- **THEN** the route is recovering with a streak of 1 and is not qualified

### Requirement: A failed acceptance independent check records a recovery failure

When every attempt of the acceptance independent check on a listed route fails, acceptance SHALL record a counted agentic failure for that exact route, with source `acceptance_independent_check` and the check's time, in addition to the rescreen request. It SHALL NOT change `agentic_ok`, `agentic_checked_at`, session fields or health state, and SHALL NOT make a provider call. An account-level outcome SHALL NOT be recorded. A cache error SHALL NOT fail the acceptance run, and the detail SHALL name the routes recorded or the error type.

#### Scenario: All-fail listed route enters recovery

- **GIVEN** a listed route whose tool-check attempts all return `"fail"`
- **WHEN** `eligibility_check` completes
- **THEN** the route is recovering with source `acceptance_independent_check`
- **AND** its rescreen hint is queued
- **AND** its `agentic_ok` and `agentic_checked_at` are unchanged

#### Scenario: Account-level outcome records nothing

- **GIVEN** a listed route whose tool check returns an account-level outcome
- **WHEN** `eligibility_check` completes
- **THEN** the route has no recovery state
