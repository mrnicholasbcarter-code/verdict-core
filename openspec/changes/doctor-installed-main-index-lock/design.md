# Doctor flags an installed-main index.lock design (#1444)

## Context

Git runs in the installed-main worktree on every reinstall; a leftover `index.lock` blocks it with no
message. Doctor already reads the acceptance unit, so it is the place to say so.

## Goals / Non-Goals

- Goal: a blocked reinstall is not silent; the row says what is blocking, how old it is and who holds it, if known.
- Non-goal: deciding that a lock is unused, removing it, or printing a removal command.

## Decisions

A scan of `/proc` from outside cannot prove that nothing holds a file: a thread can have a private file
table while its process leader shows none, a leader can exit before its threads, descriptor tables of other
users are refused, and `/proc` can be filtered (hidepid, a PID namespace, a container). Six review rounds
each found another such gap. So doctor makes no claim of staleness. The acceptance line of #1444 is only that
a blocked reinstall is not silent.

- The row appears whenever `index.lock` exists in the installed-main git directory (a linked worktree keeps
  its lock in its own admin directory, found with `git rev-parse`-equivalent resolution of the `.git` file).
- The initial `lstat` supplies both age and descriptor identity. A symlink, even dangling, blocks creation;
  report it as a note without following it. After scanning, recheck device, inode, modification time and
  size. If the inode is replaced, rescan that verified inode and recompute its age; a stable replacement
  receives its own age, holders and severity. Report in-place mutation or exhausted replacement retries as
  a retry note without age, holders or checks, final absence as vanished, and other inspection errors at either
  step as cannot inspect. This is a snapshot, not an atomic guarantee.
- For an unchanged entry, at least 600 s old is `failed` (a doctor issue), younger is a `note`. A holder
  found never changes severity.
- Holders are a best-effort addition. For every `/proc/<pid>/task/<tid>/fd/*` doctor `stat`s the descriptor
  (following the link) and compares device and inode with the lock's. Every thread is scanned because
  a thread can hold a file through a private table (`close_range(..., CLOSE_RANGE_UNSHARE)`) that the
  leader does not show. Every visible holder is reported as `pid P tid T (command)`. Unreadable processes,
  threads and descriptors are skipped: the result is a hint.
- A measured row says `held by ...` or `no holder found`, explains that Verdict cannot prove absence,
  suggests `fuser` and `lsof` and advises against removal. Paths and thread names are quoted and escaped;
  only simple paths appear in example commands.
- Doctor never removes the lock or offers a repair. The structured report carries report-only issue identity
  through the CLI, home, acceptance summary and startup flow; the identity is not inferred from issue text.
  Lock-only findings do not trigger repair inference or automatic-repair consent, while unrelated actionable
  findings retain the existing repair behavior.

## Removed, and why

Everything that existed only to certify the lock as unused: the COMPLETE/INCOMPLETE tri-state scan, the
`/proc` sanity checks (`self`, `hidepid` in `/proc/mounts`, own descriptor test), the kernel-thread exemption,
the name, `argv`, working-directory and environment heuristics for finding git processes, zombie and exit
handling, the identity comparison of two scans, the stale-age constant, and the `repair_path` / `rm` plumbing
(`REMOVE_INDEX_LOCK`, `index_lock_removal_command`, structured repair records, their presentation and
registry changes). With nothing certified, none of it can change an output; the code is smaller and cannot be
wrong in the way those checks could.

## Risks / Trade-offs

- `/proc` exists only on Linux. Elsewhere or when unreadable, the row reports `no holder found`, still
  flags the lock and still tells the user to run `fuser` and `lsof`.
- A failed row for a lock that a live git still holds is possible for locks older than 10 minutes; the row
  names any visible holders and directs the user to coordinate with the operator.

## Security / trust implications

Read-only: it stats the lock and, for the holder hint, lists and stats `/proc/<pid>/task/<tid>/fd` entries
and reads `comm`. No process environment, command line or credential is read. It deletes nothing and
opens no network connection.

## Routing / context / memory implications

None. No route, eligibility, context or memory path is read or changed.

## Migration / rollback

No migration and no stored state. Revert the commit to remove the row.

## ADR impact

None. No architectural decision or invariant changes.
