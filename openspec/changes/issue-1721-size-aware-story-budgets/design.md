## Context

The story ledger's `story_bound` entry already stores the ceilings, start time and deadline, and every later debit is checked against it. Drafting kept its own fixed limits and counted only attempts durably.

## Goals / Non-Goals

Goals: choose limits once from verified evidence; make draft calls and time durable; leave earlier stories alone.

Non-goals: separate counters for infrastructure and malformed failures (#1722), a larger repair limit, any spend change.

## Decisions

- **Choose at binding.** The controller derives limits only when the ledger has no `story_bound` entry, and before it takes a lease. A refused size therefore leaves nothing behind.
- **Store draft limits in the same entry.** A `draft` field holds attempts, revisions, calls and seconds. An entry without it keeps the old limits: 3 attempts, each with 2 revisions, 8 calls and 40 minutes.
- **Count draft calls and time across attempts.** 24 calls and 2 hours equal the old maximum of three attempts, so ten attempts do not raise that maximum. Each call is saved before it is sent.
- **Returned attempts keep their cost.** When an attempt is not charged, its calls and time still count.
- **Charge a crash conservatively.** A crashed attempt is charged up to its last call plus one full 10-minute call. Time between attempts is not charged.

## Risks / Trade-offs

- Forty execution attempts can use much more quota than ten on a story that keeps failing. The 48-hour deadline and existing route limits still apply.
- Large stories may produce pull requests above the usual size. Intake still refuses `size:XL`.

## Security / trust implications

Labels come only from the verified intake decision, which already checks who applied them. Missing label evidence refuses.

## Routing / context / memory implications

None. Route choice, context packs and memory do not change.

## Migration / rollback

No migration. After a rollback, a story bound with a `draft` field keeps its ceilings and deadline; the older code ignores the field and applies its own draft limits.

## ADR impact

No ADR change. The two-repair invariant and approval rules stay as they are.
