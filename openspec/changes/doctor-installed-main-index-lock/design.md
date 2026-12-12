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
  come from a read-only `/proc` scan (name `git` or `git-*`, compared as bytes). Each candidate's
  git directory is resolved from its working directory, `-C`, `--work-tree` and `--git-dir`,
  and from `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE` in its `/proc/<pid>/environ`
  (an option wins over its variable), and compared with the lock's git directory, so a `git` in a checkout nested inside
  installed-main does not count and one pointed at the lock's own git directory does. `proc_root` and the
  systemd properties are injectable so tests run on real git layouts without a host.
- Younger locks, and old locks with a live git process, are notes, not failures.
- Unknown is never stale: an unreadable `/proc`, or a `git` process that cannot be inspected
  (another user's), or whose environment cannot be read and whose working directory and arguments do not already show the lock's git directory (the environment could have selected it), makes the row a note that says it could not check, with no issue.
- The failed row ends `; repair: rm -- <path>` like the other rows, and `rm` is added to the
  commands `repair_command` accepts, so text mode prints that line and not the generic
  `verdict setup --recommended`.

## Risks / Trade-offs

- Git writes no owner into `index.lock`, so the age and process test is a heuristic. The
  failed detail still says to remove the lock only if no git command is running.
- `/proc` exists only on Linux. Elsewhere it cannot be read, so the row is a note that says it
  could not check: a stale lock is then reported but not escalated to a failure.

## Security / trust implications

Read-only: it stats one file and reads `/proc/<pid>/{comm,cmdline,cwd,environ}` of every process it
can see, including other users' (some of those reads are refused and are reported as
"could not check"). Only the `GIT_*` entries of a process environment are kept and none is shown. It deletes nothing, opens no network connection and reads no credentials.

## Routing / context / memory implications

None. No route, eligibility, context or memory path is read or changed.

## Migration / rollback

No migration and no stored state. Revert the commit to remove the row.

## ADR impact

None. No architectural decision or invariant changes.
