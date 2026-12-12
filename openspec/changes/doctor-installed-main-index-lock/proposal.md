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
- A lock at least 10 minutes old, with no live `git` process in that checkout (a
  read-only scan of `/proc`), is `failed`: doctor lists it as an issue and exits
  non-zero. The detail names the lock path, its age and the `rm` command.
- A younger lock, or an older one while a live `git` process runs in the checkout, is a
  `note`: git may be running.
- Doctor only reports. It never removes the lock.
- No row when the unit is not loaded, has no `WorkingDirectory`, the directory is not
  a git checkout, or there is no lock.

This is fast lane: a revert undoes it, and it touches no eligibility, spend,
credentials or invariant.

## Capabilities

### New Capabilities
- `doctor-installed-main-index-lock`: the doctor row for a stale installed-main `index.lock`.

### Modified Capabilities

## Impact

`verdict/doctor_diagnostics.py`, `tests/test_doctor_installed_main_index_lock.py`.
