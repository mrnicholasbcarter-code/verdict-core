# Doctor flags an index.lock in the installed-main worktree

## Why

Refs #1444. A reinstall runs `git` in the installed-main worktree (the acceptance unit's
`WorkingDirectory`). A lock left by a killed git command blocks every later git command there, so the
reinstall fails or does nothing and nothing says why. The operator decided on 2026-12-11 that
`verdict doctor` must flag it, so a blocked reinstall is not silent.

Six review rounds each found another way a scan of `/proc` from outside could conclude that no process
holds the lock (a thread with a private file table, a leader that exited before its threads, hidden
descriptor tables, a filtered `/proc`). Nothing outside the kernel can prove that no process holds a
file, so doctor no longer tries to certify a lock as unused.

## What Changes

- `verdict doctor` gains an "Installed main index.lock" row. It finds the installed-main worktree from
  `verdict-acceptance.service`'s `WorkingDirectory`, resolves that checkout's own git directory and looks
  for `index.lock`.
- For an unchanged, inspectable lock the row states the path and age and names every visible holder.
  At least 10 minutes old is `failed` (an issue, non-zero exit); younger is a `note`. A holder
  never changes severity. A symlink, inspection error, in-place mutation or disappearance gets an explanatory
  note; a stable replacement inode is rescanned and reported with its own evidence.
- The measured row says that Verdict cannot prove absence of holders, names `fuser` and `lsof` as checks
  and advises against removal. Neither the finding nor the summary suggests a repair.
- Doctor never claims a lock is stale, never emits a `repair_path` or `repair:` text and never prints a
  removal command. It never removes the lock.
- No row when the unit is not loaded, has no `WorkingDirectory`, the directory is not a git checkout, or
  there is no lock.

This is fast lane: a revert undoes it, and it touches no eligibility, spend, credentials or invariant.

## Evidence boundary

- KNOWN: the operator decided on 2026-12-11 (issue #1444 comment) that `verdict doctor` flags the lock;
  the behaviour above is covered by `tests/test_doctor_installed_main_index_lock.py` on real git layouts.
- NOT CLAIMED: that any lock is unused. Holder detection is a best-effort hint.
- NOT AVAILABLE: the host's installed-main state before merge. The live check is task 2.1.

## Acceptance criteria

- A 3 h old lock in a linked worktree: `failed` row, one doctor issue, detail names path, `180 min`,
  `fuser` and `lsof`, and contains no `rm`, `repair` or "stale".
- A younger lock: `note` with the same wording.
- A lock held by a thread with a private file table is reported as held by that thread.
- With `/proc` unreadable, empty or filtered the row still flags the lock.
- The lock file is never removed by doctor.
- `openspec validate doctor-installed-main-index-lock --strict` passes.

## Capabilities

### New Capabilities
- `doctor-installed-main-index-lock`: the doctor row for an installed-main `index.lock`.

### Modified Capabilities

## Impact

`verdict/doctor_diagnostics.py`, `tests/test_doctor_installed_main_index_lock.py`, `docs/CLI_REFERENCE.md`.
