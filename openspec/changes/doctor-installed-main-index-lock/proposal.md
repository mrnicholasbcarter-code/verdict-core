# Doctor flags a stale index.lock in the installed-main worktree

## Why

Refs #1444. A reinstall runs `git` in the installed-main worktree (the acceptance
unit's `WorkingDirectory`). A lock left by a killed git command blocks every later
git command there, so the reinstall fails or does nothing and nothing says why. The
operator decided on 2026-12-11 that `verdict doctor` must flag it.

## What Changes

- `verdict doctor` gains an "Installed main index.lock" row. It finds the installed-main
  worktree from `verdict-acceptance.service`'s `WorkingDirectory`, resolves that
  checkout's own git directory (a linked worktree keeps its lock in its own admin
  directory, not beside the main repository's) and looks for `index.lock`.
- A lock at least 10 minutes old, with no running `git` command on that git directory (a
  read-only scan of `/proc`), is `failed`: doctor lists it as an issue and exits
  non-zero. The detail names the lock path, its age and the `rm` command.
- A younger lock, or an older one while a live `git` process runs in the checkout, is a
  `note`: git may be running. When `/proc` or a `git` process cannot be inspected the row is a
  `note` that says it could not check (unknown is never stale).
- Doctor only reports. It never removes the lock.
- No row when the unit is not loaded, has no `WorkingDirectory`, the directory is not
  a git checkout, or there is no lock.

This is fast lane: a revert undoes it, and it touches no eligibility, spend,
credentials or invariant.

## Evidence boundary

- KNOWN: the operator decided on 2026-12-11 (issue #1444 comment) that `verdict doctor`
  flags a stale `index.lock` in the installed-main worktree; the behaviour above is covered
  by `tests/test_doctor_installed_main_index_lock.py` on real git layouts.
- INFERRED: that a lock older than 600 s with no live `git` process in the checkout is
  stale. Git offers no owner record in `index.lock`, so this is a heuristic and the row
  says "if no git command is running".
- NOT AVAILABLE: the host's installed-main state before merge. The live check is task 2.1.

## Acceptance criteria

- A 3 h old lock in a linked worktree with no git process: `failed` row, one doctor issue,
  detail names path, `3.0 h` and `rm <path>`.
- A fresh lock, no lock, or an old lock held by a live `git` process: no failure.
- The lock file is never removed by doctor.
- `openspec validate doctor-installed-main-index-lock --strict` and the vendored validator pass.

## Capabilities

### New Capabilities
- `doctor-installed-main-index-lock`: the doctor row for a stale installed-main `index.lock`.

### Modified Capabilities

## Impact

`verdict/doctor_diagnostics.py`, `tests/test_doctor_installed_main_index_lock.py`.
