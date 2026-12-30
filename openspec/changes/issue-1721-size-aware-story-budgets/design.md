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
- **Charge a crash conservatively.** Before each step (draft call, validators, builder, reviewer, publication) the longest time it may take is saved, so a crash is charged to the end of the step it was in. A crash while publishing uses up the rest. An attempt that fails normally is charged what it used, a clock set backwards returns nothing, and time between attempts is not charged.

## Risks / Trade-offs

- Forty execution attempts can use much more quota than ten on a story that keeps failing. The 48-hour deadline and existing route limits still apply.
- Large stories may produce pull requests above the usual size. Intake still refuses `size:XL`.

## Security / trust implications

Labels come only from the verified intake decision. A size label now sets how much work a story may do, so intake refuses one that the operator did not apply, as it already did for `type/story`. Missing label evidence refuses.

## Routing / context / memory implications

None. Route choice, context packs and memory do not change.

## Migration / rollback

No migration. After a rollback, a story bound with a `draft` field keeps its ceilings and deadline; the older code ignores the field and applies its own draft limits. It also counts returned attempts, so it stops earlier, never later.

## ADR impact

No ADR change. The two-repair invariant and approval rules stay as they are.
