# Change: Exclude revoked routes before default selection

## Why

In #1528 a fresh confirmation of an identity-revoked model displaced usable routes. The relay correctly refused the selected model, but by then no alternative could be chosen, so the request failed with HTTP 503.

## What Changes

- Remove actively revoked route scopes from the ordinary live chat and Responses default shortlist, after Top-K truncation and before confirmation.
- Keep scoped exclusions and every final permit check. Do not relax pinned requests, change provider identity matching or add sends.

## Capabilities

### Modified Capabilities

- `dispatch-permits`: ordinary default selection respects scoped revocations within the existing shortlist.

## Impact

- Affected specs: dispatch-permits
- Affected code: `verdict/admit_prove_confirm.py` (shortlist filter), `verdict/intelligence.py` (callback for ordinary requests), `verdict/free_tier_admit.py` (reason mapping) and focused tests.

## Evidence boundary

- KNOWN: on Dec 13 23:23 UTC installed ce57b8fd selected a revoked AGY route and the relay returned 503 "missing route-bound admission proof" (req-bb26dfabe40b45948d37e5535629b4f1).
- KNOWN: the relay's revocation check and permit validation are correct and unchanged.
- INFERRED: excluding revoked scopes earlier lets an admissible shortlisted alternative serve the request.
- NOT AVAILABLE: installed-main proof of a default request served by the alternative (post-merge task 2.1).

## Acceptance criteria

- A revoked preferred route with an admissible alternative in the shortlist: only the alternative is confirmed and selected, and the exclusion is recorded.
- Every shortlisted route revoked: no upstream send.
- Revocations for another profile, gateway, provider or protocol, or inactive under the recovery rule, do not exclude.
- A revocation landing after selection but before permit commit is still denied.
