# Spec Delta

## ADDED Requirements

### Requirement: A counted agentic failure starts a recovery streak

The health cache SHALL record a recovery state on an exact-route entry. A counted failure SHALL set the route recovering with a pass streak of 0, the failure time and the failure source. Every agentic-probe failure SHALL count, including `agentic_fail`, `timeout`, `upstream`, `http_error`, `malformed_response`, an answered failure with category `ok`, and any category not on the ignore list. The ignore list is `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale` and `model_mismatch`, and a billing revocation. A result on the ignore list SHALL neither count nor reset the streak. A timeout on the first turn SHALL count, even when the existing rule keeps the older proof and its timestamp. The failure time SHALL be the start of the probe. The failure time SHALL only move forward: a later failure sets it to the later of the stored and the new time. The source of the latest failure SHALL replace the stored source, and on equal times the stored source SHALL be kept.

#### Scenario: Turn-1 timeout keeps the proof and starts recovery

- **GIVEN** an exact route with an agentic pass older than the new result
- **WHEN** an agentic probe records a timeout on its first turn
- **THEN** `agentic_ok` and `agentic_checked_at` keep their earlier values
- **AND** the entry is recovering with a streak of 0 and the failure time of the probe start

#### Scenario: Later-turn timeout starts recovery

- **GIVEN** an exact route with an agentic pass
- **WHEN** an agentic probe answers turn 1 and times out on a later turn
- **THEN** the proof is revoked as today
- **AND** the entry is recovering with a streak of 0

#### Scenario: Answered tool failure starts recovery

- **GIVEN** an exact route with an agentic pass
- **WHEN** an agentic probe records category `agentic_fail` because the model answered and did not call the tool
- **THEN** the entry is recovering with a streak of 0

#### Scenario: Unknown category counts

- **GIVEN** an exact route with an agentic pass
- **WHEN** an agentic probe fails with a category the code does not name
- **THEN** the entry is recovering with a streak of 0

#### Scenario: Ignored categories neither count nor reset

- **GIVEN** a route that is recovering with a streak of 1
- **WHEN** an agentic probe records `rate_limited`, `authentication`, `payment_required`, `permission`, `not_found`, `gone`, `catalog_stale` or `model_mismatch`
- **THEN** the streak stays 1 and the failure time does not change

#### Scenario: Later failure from another source replaces the source

- **GIVEN** a route recovering from an acceptance failure at 10:00
- **WHEN** an agentic probe that started at 11:00 records a counted failure
- **THEN** the failure time is 11:00 and the source is `agentic_probe`
- **AND** a failure recorded with an earlier time leaves the failure time and source unchanged

#### Scenario: Session failure on a route with no entry does not start recovery

- **GIVEN** a route with no health entry
- **WHEN** a session failure is recorded for it and the cache is saved and reloaded
- **THEN** the route is not recovering

#### Scenario: Ignored category on a healthy route does not start recovery

- **GIVEN** an exact route with a fresh agentic pass and no recovery state
- **WHEN** an agentic probe records `catalog_stale`
- **THEN** the route is not recovering

### Requirement: The agentic tool test advances the streak

A passing agentic probe result SHALL raise the streak of a recovering route by one, only when the probe started after the latest recorded failure time. A probe that started at or before the failure time, including a tie, SHALL NOT count. At 2 consecutive passes the route SHALL stop recovering and the streak, failure time and failure source SHALL be cleared. Both the identify screen and the prove-at-rest agentic phase SHALL count, and both SHALL pass the probe start time. Gateway traffic, single-call and liveness probes, billing revocations and session evidence SHALL carry the recovery fields over unchanged: they SHALL NOT start, advance, clear or set recovery.

#### Scenario: Two passes end recovery

- **GIVEN** a recovering route with a streak of 0
- **WHEN** two agentic probes that started after the failure pass in order
- **THEN** after the first the streak is 1 and the route is still recovering
- **AND** after the second the route is not recovering and the failure time is cleared

#### Scenario: Prove-at-rest probe counts

- **GIVEN** a recovering route with a streak of 1
- **WHEN** the prove-at-rest agentic phase records a passing probe that started after the failure
- **THEN** the route is no longer recovering

#### Scenario: Failure between passes resets

- **GIVEN** a recovering route with a streak of 1
- **WHEN** a counted failure is recorded
- **THEN** the streak is 0 and the failure time is the new failure's time

#### Scenario: Pass that started before the failure does not count

- **GIVEN** a probe that started at 10:00 and finished at 10:05
- **AND** an acceptance failure recorded at 10:03
- **WHEN** the probe records a pass
- **THEN** the route is recovering with a streak of 0

#### Scenario: Equal start time goes to the failure

- **GIVEN** a recorded failure at 10:00
- **WHEN** a passing probe that started at 10:00 is recorded
- **THEN** the streak does not rise

#### Scenario: A screen probe superseded by a newer write still moves the streak

- **GIVEN** a route recovering from a failure at 09:00
- **AND** an identify screen probe that started at 10:00
- **AND** another writer saved a newer entry for the route at 10:01 while the probe ran
- **WHEN** the probe passes
- **THEN** the screen reports `skipped_newer_evidence` and the newer entry's proof fields are unchanged
- **AND** the streak is 1
- **AND** when the newer entry was a counted failure at 10:01, the streak does not rise

#### Scenario: Traffic, single-call, billing and session results leave recovery alone

- **GIVEN** a recovering route with a streak of 1
- **WHEN** gateway traffic succeeds, a single-call probe passes, a billing revocation is recorded, and a session pass is recorded
- **THEN** the streak is still 1 and the route is still recovering

#### Scenario: Single-call result does not clear a recovering route

- **GIVEN** a legacy failed entry that was classified as recovering
- **WHEN** a single-call probe passes
- **THEN** the route is still recovering

### Requirement: Entries written before recovery state are classified once

An entry read from a file that lacks the recovery field SHALL be classified once, when it is loaded, from its stored category. An entry built in memory SHALL be explicitly not recovering until a counted failure sets it. The classification MAY store the flag on an entry of any capacity; it SHALL act only on FREE and UNKNOWN routes, through `agentic_recovery_applies`. With `agentic_ok` true it is not recovering. With `agentic_ok` false, `agentic_checked_at` set and a counted category it is recovering with a streak of 0, a failure time equal to `agentic_checked_at` and the source `legacy_agentic_failure`. With `agentic_ok` false and an ignored category it is not recovering. With no `agentic_checked_at` it is not recovering. The result SHALL be stored explicitly on the next save, and no other writer SHALL change it afterwards except by the rules of this capability. Loading, saving and merging such an entry SHALL NOT fail or change its listing at install.

#### Scenario: Qualified legacy entry stays listed

- **GIVEN** an entry saved before this change with a fresh `agentic_ok` true
- **WHEN** it is loaded and `agentic_capability()` is evaluated
- **THEN** `qualified` is true and `recovering` is absent

#### Scenario: Counted legacy failure needs two passes

- **GIVEN** an entry saved before this change with `agentic_ok` false, an `agentic_checked_at` and category `timeout`
- **WHEN** one agentic probe passes after that time
- **THEN** the route is recovering with a streak of 1 and is not qualified

#### Scenario: Ignored legacy failure needs one pass

- **GIVEN** an entry saved before this change with `agentic_ok` false and category `catalog_stale`
- **WHEN** one agentic probe passes
- **THEN** the route is qualified

#### Scenario: Legacy entry without an agentic time is not recovering

- **GIVEN** an entry saved before this change with no `agentic_checked_at`
- **WHEN** it is loaded
- **THEN** the route is not recovering

#### Scenario: New entry is explicitly not recovering

- **GIVEN** a probe pass on a route with no entry
- **WHEN** the cache is saved and reloaded
- **THEN** the stored field is `false`, not absent, and the route is not classified again

#### Scenario: Classification is stable across later writes

- **GIVEN** a legacy failed entry classified as recovering
- **WHEN** a single-call result with another category is recorded and the cache is saved and reloaded
- **THEN** the route is still recovering with the same failure time

### Requirement: A failed acceptance independent check records a recovery failure

When every attempt of the acceptance independent check on a listed route fails on a real model reply, acceptance SHALL record a counted agentic failure for that exact route, with source `acceptance_independent_check` and the start time of the final failing attempt, in addition to the rescreen request. A model-behaviour failure is a timeout, a missing tool call or wrong tool output. Acceptance SHALL NOT record a cache hit or fallback reply, an HTTP 400 or 422 or other request error, a 404, a 5xx, a connection error or an account-level outcome. It SHALL NOT change `agentic_ok`, `agentic_checked_at`, session fields or health state, and SHALL NOT make a provider call. If more than `max(2, 25%)` of the measured sampled listed routes fail in one run, whatever the class of each failure, acceptance SHALL record none. The write SHALL save through `merge_and_save`, in its own error handling, separate from the rescreen request. A cache error SHALL NOT fail the run. The acceptance detail fields are specified in `acceptance-independent-check`. A stale failure time SHALL be ignored.

#### Scenario: All-fail listed route enters recovery

- **GIVEN** a listed route whose tool-check attempts all fail on a model reply
- **WHEN** `eligibility_check` completes
- **THEN** the route is recovering with source `acceptance_independent_check`
- **AND** its rescreen hint is queued
- **AND** its `agentic_ok` and `agentic_checked_at` are unchanged

#### Scenario: Account-level outcome records nothing

- **GIVEN** a listed route whose tool check returns an account-level outcome
- **WHEN** `eligibility_check` completes
- **THEN** the route has no recovery state

#### Scenario: Cache hit, request error and gateway error record nothing

- **GIVEN** a listed route whose tool check fails with a cache hit, an HTTP 400, 404 or 422, a 5xx or a connection error
- **WHEN** `eligibility_check` completes
- **THEN** the route has no recovery state
- **AND** its rescreen hint is still queued

#### Scenario: Mass failure is suppressed

- **GIVEN** a run that measured 8 sampled listed routes and 3 of them fail every attempt, one on a model reply and two with a 502
- **WHEN** `eligibility_check` completes
- **THEN** no route gets a recovery state
- **AND** its rescreen hints are still queued

#### Scenario: Two failures in eight are recorded

- **GIVEN** a run that measured 8 sampled listed routes and 2 of them fail every attempt on a model reply
- **WHEN** `eligibility_check` completes
- **THEN** both routes are recovering
- **AND** nothing is suppressed

#### Scenario: Cache error does not fail the run

- **GIVEN** a failing listed route and a cache that raises on save
- **WHEN** `eligibility_check` completes
- **THEN** the run does not fail
- **AND** the rescreen hint is still queued

#### Scenario: Stale failure time is ignored, an equal time is recorded

- **GIVEN** a route whose entry has a failure time or `agentic_checked_at` of 10:00
- **WHEN** acceptance records a failure at 09:59
- **THEN** the entry is unchanged
- **AND** a failure recorded at 10:00 is applied

#### Scenario: Minimal entry cannot supersede a probe

- **GIVEN** a failing listed route with no health entry
- **WHEN** acceptance records the failure
- **THEN** the new entry reads as unprobed and recovering
- **AND** its `checked_at` is older than any probe result

### Requirement: Health entries keep unknown keys on a round trip

`HealthEntry` SHALL keep any key it does not know when it is loaded and write it back when it is saved. An older field set SHALL NOT be lost when a newer writer's fields pass through. The kept keys SHALL be held in a form that a frozen entry can carry and hash: a tuple of key and value pairs.

#### Scenario: Unknown key survives a save

- **GIVEN** a stored entry with a key that no field names
- **WHEN** the cache is loaded and saved
- **THEN** the key and its value are still in the file

#### Scenario: Unknown key survives every writer that rebuilds the entry

- **GIVEN** a stored entry with a key that no field names
- **WHEN** a probe result, a liveness result, passive traffic, a passive failure, agentic evidence and an acceptance failure are each recorded for it, and `merge_and_save` merges it
- **THEN** the key and its value are still on the entry after each write
