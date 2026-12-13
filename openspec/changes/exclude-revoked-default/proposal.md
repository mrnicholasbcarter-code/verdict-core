## Why

In #1528 a fresh confirmation of an identity-revoked model displaced usable routes. Relay correctly refused the selected model, but no alternative could be selected after that point.

## What Changes

- Remove actively revoked scopes before the ordinary live chat and responses default chooser spends its bounded confirmation budget.
- Retain scoped exclusions and every final permit check. Do not relax pinned requests, change provider identity matching or add sends.

## Impact

- Affected specs: dispatch-permits
- Affected code: ordinary live default admission in verdict/intelligence.py and its focused tests.
