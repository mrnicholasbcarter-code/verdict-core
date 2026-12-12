# Doctor flags a stale installed-main index.lock design (#1444)

## Context

A reinstall runs `git` in the installed-main worktree, the `WorkingDirectory` of
`verdict-acceptance.service`. A lock left by a killed git command blocks every later git
command there, so a reinstall does nothing and nothing says why. `verdict doctor` already
builds an "Installed services" section from unit properties; this adds one row to it.

## Goals / Non-Goals

- **Goal:** a failed doctor row, with the path, age and `rm` command, for a stale lock.
- **Goal:** no false alarm for a lock a running git command holds.
- **Non-goal:** removing the lock. Doctor only reports.
- **Non-goal:** part (a) of #1444, the alert after 3 hours of red acceptance.

## Decisions

- Resolve the checkout's own git directory from `.git` (a directory, or a `gitdir:` file for
  a linked worktree) instead of running `git`, because git is the tool the lock blocks.
- Stale means at least 600 s old and no live `git` process in the checkout. Live processes
  come from a read-only `/proc` scan (name `git` or `git-*`; working directory inside the
  checkout, or an absolute path argument inside it such as `-C`). `proc_root` and the
  systemd properties are injectable so tests run on real git layouts without a host.
- Younger locks, and old locks with a live git process, are notes, not failures.

## Risks / Trade-offs

- Git writes no owner into `index.lock`, so the age and process test is a heuristic. The
  failed detail still says to remove the lock only if no git command is running.
- `/proc` exists only on Linux; elsewhere the scan finds nothing and the age test alone
  decides, which can only make a held lock look stale, never hide a stale one.

## Security / trust implications

Read-only: it stats one file and reads `/proc/<pid>/{comm,cmdline,cwd}` of the operator's
own processes. It deletes nothing, opens no network connection and reads no credentials.

## Routing / context / memory implications

None. No route, eligibility, context or memory path is read or changed.

## Migration / rollback

No migration and no stored state. Revert the commit to remove the row.

## ADR impact

None. No architectural decision or invariant changes.
