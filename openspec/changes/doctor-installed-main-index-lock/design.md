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
- Stale means at least 600 s old and a COMPLETE scan that found no holder. Holders are found by
  identity, not by name: a read-only `/proc` scan stats every `/proc/<pid>/fd/*` (following the
  link); a process with a descriptor whose `(st_dev, st_ino)` equals the lock's holds it, whatever
  binary, alias or filter it runs and even when it is a child of the process that was started. A
  descriptor that cannot be resolved does not end the scan of that table: a later one may be the lock.
- The scan is tri-state. **COMPLETE**: `/proc` passed the sanity checks below, and every process's open
  files were read, or the process exited (or is a zombie) during the scan, or it is a kernel thread
  (`Kthread: 1` in its world-readable `status`; it has no user-space descriptors). **INCOMPLETE**:
  at least one other process could not be read, or `/proc` failed a check. Only COMPLETE with no
  holder may be stale and carry repair text. INCOMPLETE is *unknown*.
- Name and argument heuristics may only raise stale to unknown. They never skip a process and
  never lower the result. A process whose open files were not read makes the scan INCOMPLETE whatever
  its name, `argv[0]`, subcommand, working directory or environment say; they are used only to word the
  reason ("looks like git on this git directory"). `cat` can set `argv[0]=git` and a symlink named
  `writer` can run `add` with a slow clean filter, so the command line proves nothing either way. A
  readable table that does not show the lock is inspected and excludes that process.
- Processes of other users that cannot be read: **INCOMPLETE**, with no narrower rule. A non-root user
  cannot see their descriptors, and a lock held by a root or other-user writer is indistinguishable
  from no holder. Only root (or a `ptrace`-capable user) can reach COMPLETE on a multi-user host; on
  such a host the row stays a note. A COMPLETE verdict needs enough visibility, never a guess.
- `/proc` is tested before it is trusted, so an empty, filtered or foreign `/proc` cannot pass as a
  complete scan of none. The scan is INCOMPLETE unless all of these hold: (1) `/proc/self` resolves to
  `os.getpid()` (a PID-namespaced or fake `/proc` fails); (2) `/proc/mounts` lists the mount of that
  `/proc` and it has no `hidepid` other than `0`/`off`, unless the user is root (`hidepid>=1`, `noaccess`,
  `invisible`, `ptraceable` or any value not known to be harmless counts; the topmost mount of the
  same path wins; an unreadable `/proc/mounts` is INCOMPLETE); (3) this process opens the lock itself
  (read-only, non-blocking), its own `/proc/<pid>/fd` is readable and lists that descriptor, and
  `stat` through it gives the lock's `(st_dev, st_ino)`. These are the simplest checks that make an empty,
  hidepid, namespaced or incompatible `/proc` fail: each one needs the kernel's real per-process view.
  `proc_root` and the systemd properties are injectable so tests run on real git layouts without a host.
- Younger locks, and old locks with a live git process, are notes, not failures.
- Relative paths in a process's options or environment have no knowable meaning from `/proc` alone (git
  resolves them against its startup directory, `/proc/<pid>/cwd` shows where it is now), which is one more
  reason the command line never decides anything: the open-file table does.
- The lock is identified by `(st_dev, st_ino, st_mtime_ns, st_ctime_ns, st_size)`, never by inode number
  alone: a replacement lock commonly reuses the freed inode. The identity and age are taken before the scan
  and compared after it. If it changed or the lock is gone, doctor measures once more; a lock that
  changed again is a note that says it could not check, with no repair text; a lock that is gone gives no
  row. The age of an old lock is never applied to its replacement.
- A process that exits during the scan holds nothing; a listed process whose `/proc` entry raises "no
  such process" yet is neither gone nor a zombie is unknown.
- Unknown is never stale, and gives no removal advice. An INCOMPLETE scan, an unreadable `/proc`, or a
  lock replaced twice during the check makes the row a `note` that says why it could not check (for
  example "3 processes could not be inspected (pid 1 (open files unreadable); ...)" or "/proc cannot be
  trusted: ..."), with no failed row, no issue, no `repair_path`, no `repair:` and no `rm` command, and
  no sentence telling the user to remove the lock. Removal advice exists only in the failed row of a COMPLETE
  scan, which ends `; repair: rm -- <path>` and says the lock is stale.
- The failed row ends `; repair: rm -- <path>` like the other rows, and `rm` is added to the
  commands `repair_command` accepts, so text mode prints that line and not the generic
  `verdict setup --recommended`.

## Risks / Trade-offs

- Git writes no owner into `index.lock`, so the age and process test is a heuristic. The
  failed row is therefore given only on a COMPLETE scan, and its text says if no git command is running,
  remove it.
- `/proc` exists only on Linux. Elsewhere it fails its checks, so the row is a note that says it
  could not check: a stale lock is then reported but not escalated to a failure.
- As a non-root user on a host with other users' processes, the scan is INCOMPLETE and the row is
  a note, so a truly stale lock is not escalated. That is the safe side of the trade: a failed row
  with `rm` advice for a lock a hidden writer holds is the worse error. Run doctor as root (or with
  enough privilege to read every process) to get a verdict.

## Security / trust implications

Read-only: it stats and opens (read-only, non-blocking) one file, reads `/proc/mounts` and the
`/proc/<pid>/fd` table of every process, and `status` of an unreadable one; `comm`, `cmdline`, `cwd` and `environ`
only to word the reason for an unreadable one. Other users' processes are refused and are reported as
"could not be inspected". Only the `GIT_*` entries of a process environment are kept and none is shown. It deletes nothing, opens no network connection and reads no credentials.

## Routing / context / memory implications

None. No route, eligibility, context or memory path is read or changed.

## Migration / rollback

No migration and no stored state. Revert the commit to remove the row.

## ADR impact

None. No architectural decision or invariant changes.
