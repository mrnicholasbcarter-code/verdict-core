"""Doctor row for a stale ``index.lock`` in the installed-main worktree (#1444).

A reinstall runs ``git`` in the installed-main worktree. A lock left by a killed git
command blocks it, and the failure shows only as a reinstall that does nothing. The
check reads real git layouts built in a temp directory; systemd is injected.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict import doctor_diagnostics as dd
from verdict.doctor_presentation import (
    REMOVE_INDEX_LOCK,
    index_lock_removal_command,
    repair_command,
    structured_repair,
)
from verdict.terminal_ui import TerminalUI

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
UNIT = "verdict-acceptance.service"


#: Options for every fixture git call, so a host's ``commit.gpgsign`` or ``core.hooksPath``
#: cannot reach a fixture even if the environment isolation below is ever lost.
_GIT_FIXTURE_OPTIONS = (
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "user.email=t@example.invalid",
    "-c",
    "user.name=t",
)


def _git_env(**extra: str) -> dict[str, str]:
    """Environment for a fixture git: no host or system config, no inherited ``GIT_*`` state."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    env.update(extra)
    return env


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *_GIT_FIXTURE_OPTIONS, *args],
        cwd=cwd,
        env=_git_env(),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def main_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "main"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    return repo


@pytest.fixture
def installed_main(tmp_path: Path, main_repo: Path) -> Path:
    """A linked worktree like ``~/.local/share/verdict/installed-main``."""
    path = tmp_path / "installed-main"
    _git(main_repo, "worktree", "add", "-q", "--detach", str(path))
    return path


def _props(
    working_directory: Path | None, *, load_state: str = "loaded"
) -> Callable[[str], dict[str, str]]:
    def props(unit: str) -> dict[str, str]:
        assert unit == UNIT
        values = {"LoadState": load_state}
        if working_directory is not None:
            values["WorkingDirectory"] = str(working_directory)
        return values

    return props


def _lock(path: Path, *, age: timedelta) -> Path:
    path.write_text("")
    stamp = (NOW - age).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _worktree_gitdir(worktree: Path) -> Path:
    pointer = (worktree / ".git").read_text().strip()
    assert pointer.startswith("gitdir: ")
    return Path(pointer.removeprefix("gitdir: "))


def _repairs(row: dict[str, str]) -> list[dict[str, str]]:
    """The structured repair the collector attaches for a row (as ``_collect`` does)."""
    if row["status"] != "failed" or "repair_path" not in row:
        return []
    return [{"kind": REMOVE_INDEX_LOCK, "finding": row["detail"], "path": row["repair_path"]}]


_EMPTY_PROC: list[Path] = []


def _trusted_proc(root: Path, *, mounts: str | None = None) -> Path:
    """Make ``root`` pass doctor's /proc sanity checks, as a complete, unfiltered /proc does.

    ``self`` names this process, ``mounts`` says ``root`` is a plain proc mount, and this
    process's own ``fd`` directory is the kernel's, so the lock doctor opens to test /proc
    really shows up in it. No other process is listed: the caller adds the ones it wants.
    """
    root.mkdir(exist_ok=True)
    (root / "self").symlink_to(str(os.getpid()))
    (root / "mounts").write_text(
        mounts if mounts is not None else f"proc {root} proc rw,nosuid,nodev,noexec,relatime 0 0\n"
    )
    own = root / str(os.getpid())
    own.mkdir()
    (own / "fd").symlink_to("/proc/self/fd")
    return root


def _proc_view(root: Path, *pids: int) -> Path:
    """A trusted /proc that lists only ``pids``, each the real kernel entry."""
    _trusted_proc(root)
    for pid in pids:
        (root / str(pid)).symlink_to(f"/proc/{pid}")
    return root


@pytest.fixture(autouse=True)
def _no_host_processes(tmp_path: Path) -> None:
    """Tests that do not care about processes see an empty process table, not the host's."""
    _EMPTY_PROC[:] = [_trusted_proc(tmp_path / "empty-proc")]


def _rows(working_directory: Path | None, proc_root: Path | None = None) -> list[dict[str, str]]:
    return dd.installed_main_lock_rows(
        unit_props=_props(working_directory), now=NOW, proc_root=proc_root or _EMPTY_PROC[0]
    )


def test_stale_lock_in_a_linked_worktree_is_a_failed_row(installed_main: Path) -> None:
    lock = _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))

    [row] = _rows(installed_main)

    assert row["status"] == "failed"
    assert row["unit"] == UNIT
    assert str(lock) in row["detail"]
    assert "180 min" in row["detail"]
    assert f"repair: rm -- {lock}" in row["detail"]


def test_the_lock_beside_the_main_repository_does_not_block_the_worktree(
    installed_main: Path, main_repo: Path
) -> None:
    _lock(main_repo / ".git" / "index.lock", age=timedelta(hours=3))

    assert _rows(installed_main) == []


def test_stale_lock_in_a_plain_checkout_is_a_failed_row(main_repo: Path) -> None:
    lock = _lock(main_repo / ".git" / "index.lock", age=timedelta(days=2))

    [row] = _rows(main_repo)

    assert row["status"] == "failed"
    assert str(lock) in row["detail"]
    assert "2880 min" in row["detail"]


def test_a_fresh_lock_is_a_note_because_git_may_be_running(installed_main: Path) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(seconds=20))

    [row] = _rows(installed_main)

    assert row["status"] == "note"
    assert "git may be running" in row["detail"]


def test_a_lock_at_exactly_the_limit_is_stale(installed_main: Path) -> None:
    limit = timedelta(seconds=dd.INSTALLED_MAIN_LOCK_STALE_SECONDS)
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=limit)

    [row] = _rows(installed_main)

    assert row["status"] == "failed"


def test_no_lock_gives_no_row(installed_main: Path) -> None:
    assert _rows(installed_main) == []


@pytest.mark.parametrize(
    "props",
    [
        pytest.param(_props(None), id="no-working-directory"),
        pytest.param(_props(Path("/nonexistent/installed-main")), id="directory-missing"),
        pytest.param(lambda unit: {}, id="systemd-unreadable"),
        pytest.param(_props(Path("/x"), load_state="not-found"), id="unit-not-loaded"),
    ],
)
def test_an_unknown_installed_main_gives_no_row(
    props: Callable[[str], dict[str, str]], tmp_path: Path
) -> None:
    assert dd.installed_main_lock_rows(unit_props=props, now=NOW) == []


def test_a_directory_that_is_not_a_git_checkout_gives_no_row(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "index.lock").write_text("")

    assert _rows(plain) == []


def test_a_dangling_gitdir_pointer_gives_no_row(tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n")

    assert _rows(broken) == []


def test_the_check_never_removes_the_lock(installed_main: Path) -> None:
    lock = _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))

    _rows(installed_main)

    assert lock.exists()


def test_a_stale_lock_makes_full_doctor_collection_report_an_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VERDICT_HOME", str(home / ".verdict"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("OMNIROUTE_BASE_URL", "http://127.0.0.1:1")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    import verdict.documentation_preflight as documentation_preflight

    monkeypatch.setattr(documentation_preflight, "discover_sources", lambda _root=None: ())
    monkeypatch.setattr(dd, "_omniroute_api_request", lambda *a, **k: None)
    monkeypatch.setattr(dd, "gateway_health_failure", lambda *a, **k: None)
    monkeypatch.setattr(dd, "host_prerequisite_rows", lambda: [])
    monkeypatch.setattr(dd, "_systemctl_show_props", lambda unit: {})
    monkeypatch.setattr(
        dd,
        "github_delivery_row",
        lambda *a, **k: {"label": "github_delivery", "status": "ok", "detail": "stub"},
    )
    detail = "verdict-acceptance.service: stale index.lock (3.0 h old): /w/index.lock"
    monkeypatch.setattr(
        dd,
        "installed_main_lock_rows",
        lambda: [
            {
                "label": "Installed main index.lock",
                "unit": UNIT,
                "status": "failed",
                "detail": detail,
            }
        ],
    )

    diag = dd._collect_doctor_diagnostics(False, interactive=False)

    assert ("Installed main index.lock", "failed", detail) in diag.sections
    assert detail in diag.issues


# --- a lock held by a live git process is not stale (#1444) -----------------------------


def _fake_proc(
    root: Path,
    pid: int,
    *,
    comm: bytes = b"git",
    cwd: Path | None,
    argv: list[bytes | str] | None = None,
    cmdline_readable: bool = True,
    environ: dict[str, str] | bytes | None = None,
    environ_readable: bool = True,
    holds: Path | None = None,
    fd_readable: bool | None = None,
) -> None:
    """One /proc/<pid> entry. ``cwd=None`` makes the cwd link unreadable (as another user's).

    The descriptor table is unreadable by default, as another user's is. ``holds`` makes it
    readable with the lock open; ``fd_readable=True`` makes it readable and empty (a process
    that was inspected and holds nothing); ``fd_readable=False`` forces it unreadable.
    """
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "comm").write_bytes(comm + b"\n")
    if fd_readable is False:
        (entry / "fd").write_text("")  # listing it raises NotADirectoryError
    elif fd_readable or holds is not None:
        (entry / "fd").mkdir()
        if holds is not None:  # a readable table with the lock open, as a real holder has
            (entry / "fd" / "3").symlink_to(holds)
    if cmdline_readable:
        parts = [a if isinstance(a, bytes) else a.encode() for a in (argv or ["git", "status"])]
        (entry / "cmdline").write_bytes(b"\0".join(parts) + b"\0")
    else:
        (entry / "cmdline").mkdir()  # reading it raises
    if not environ_readable:
        (entry / "environ").mkdir()  # reading it raises, as another user's would
    elif isinstance(environ, bytes):
        (entry / "environ").write_bytes(environ)
    else:
        pairs = (f"{k}={v}\0" for k, v in (environ or {}).items())
        (entry / "environ").write_bytes("".join(pairs).encode())
    if cwd is None:
        (entry / "cwd").write_text("")  # readlink raises: not a symlink
    else:
        (entry / "cwd").symlink_to(cwd)


@pytest.fixture
def stale(installed_main: Path) -> Path:
    return _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    return _trusted_proc(tmp_path / "proc")


def test_an_old_lock_with_a_live_git_process_in_the_worktree_is_a_note(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 4242, cwd=installed_main, argv=["git", "pull"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "4242" in row["detail"]


def test_a_git_in_a_subdirectory_of_the_worktree_counts(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    sub = installed_main / "src"
    sub.mkdir()
    _fake_proc(proc, 5, cwd=sub)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"


def test_dash_c_absolute_counts_even_when_the_cwd_is_unreadable(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 77, cwd=None, argv=["git", "-C", str(installed_main), "fetch"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "77" in row["detail"]


def test_dash_c_relative_to_the_process_cwd_counts(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 78, cwd=installed_main.parent, argv=["git", "-C", installed_main.name, "gc"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"


def test_the_cwd_counts_when_the_command_line_is_unreadable(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 79, cwd=installed_main, cmdline_readable=False)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "79" in row["detail"]


def test_a_git_pointed_at_the_lock_git_dir_counts_wherever_it_runs(
    tmp_path: Path, proc: Path, installed_main: Path, stale: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    gitdir = _worktree_gitdir(installed_main)
    _fake_proc(proc, 80, cwd=elsewhere, argv=["git", f"--git-dir={gitdir}", "status"])
    _fake_proc(proc, 81, cwd=elsewhere, argv=["git", "--git-dir", str(gitdir), "status"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "80" in row["detail"] and "81" in row["detail"]


def test_a_git_pointed_at_another_git_dir_does_not_count_even_from_the_worktree(
    proc: Path, installed_main: Path, main_repo: Path, stale: Path
) -> None:
    _fake_proc(
        proc,
        82,
        cwd=installed_main,
        argv=["git", f"--git-dir={main_repo / '.git'}", "gc"],
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_git_in_a_checkout_nested_inside_installed_main_does_not_count(
    proc: Path, installed_main: Path, main_repo: Path, stale: Path
) -> None:
    nested = installed_main / ".worktrees" / "x"
    _git(main_repo, "worktree", "add", "-q", "--detach", str(nested))
    plain = installed_main / "vendor" / "lib"
    plain.mkdir(parents=True)
    _git(plain, "init", "-q")
    _fake_proc(proc, 83, cwd=nested, fd_readable=True)
    _fake_proc(proc, 84, cwd=plain, fd_readable=True)
    _fake_proc(
        proc,
        85,
        cwd=installed_main.parent,
        argv=["git", "-C", str(nested), "status"],
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_git_in_the_main_repository_does_not_count(
    proc: Path, installed_main: Path, main_repo: Path, stale: Path
) -> None:
    _fake_proc(proc, 1, cwd=main_repo, fd_readable=True)
    _fake_proc(proc, 2, comm=b"bash", cwd=installed_main, argv=["bash"], fd_readable=True)
    (proc / "sys").mkdir()  # non-pid entries are ignored

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_non_utf8_process_name_does_not_crash_the_scan(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 6, comm=b"gi\xfft", cwd=installed_main, argv=[b"gi\xfft", b"status"])
    _fake_proc(proc, 7, cwd=installed_main, argv=[b"git", b"-c", b"x=\xff\xfe", b"gc"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "7" in row["detail"] and "6," not in row["detail"]


def test_an_unreadable_process_table_is_could_not_check_not_stale(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    [row] = _rows(installed_main, proc_root=tmp_path / "no-such-proc")

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "stale" not in row["detail"].split("could not check")[0]
    assert "repair:" not in row["detail"]


def test_a_git_process_that_cannot_be_inspected_is_could_not_check_not_stale(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 90, cwd=None)  # another user's git: its cwd cannot be read

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "90" in row["detail"]


def test_a_process_whose_name_cannot_be_read_is_could_not_check_not_stale(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    entry = proc / "91"
    entry.mkdir()
    (entry / "comm").mkdir()

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]


def test_a_found_git_process_wins_over_one_that_could_not_be_inspected(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 92, cwd=None)
    _fake_proc(proc, 93, cwd=installed_main)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "93" in row["detail"]


def test_the_failed_row_ends_with_a_repair_the_text_view_prints(
    installed_main: Path, stale: Path
) -> None:
    [row] = _rows(installed_main)

    assert row["status"] == "failed"
    assert row["detail"].endswith(f"; repair: rm -- {shlex.quote(str(stale))}")
    assert structured_repair(row["detail"], _repairs(row)) == f"rm -- {shlex.quote(str(stale))}"
    assert repair_command(row["detail"]) == "verdict setup --recommended"
    assert "10 min" in _rows_for_age(installed_main)["detail"]


def _rows_for_age(installed_main: Path) -> dict[str, str]:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(seconds=600))
    [row] = _rows(installed_main)
    return row


def test_the_repair_path_is_clean_and_absolute_for_a_relative_gitdir_pointer(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    gitdir = _worktree_gitdir(installed_main)
    messy = os.path.relpath(gitdir, installed_main)
    assert ".." in messy
    (installed_main / ".git").write_text(f"gitdir: {messy}\n")

    [row] = _rows(installed_main)

    assert row["status"] == "failed"
    assert "/../" not in row["detail"]
    assert structured_repair(row["detail"], _repairs(row)) == f"rm -- {shlex.quote(str(stale))}"


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_blocking_git_in_the_worktree_is_seen(installed_main: Path) -> None:
    child = _hold_lock(
        _worktree_gitdir(installed_main) / "index.lock", cwd=installed_main, env=_git_env()
    )
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        _assert_holder(row, child.pid)
    finally:
        _release(child)
    [after] = _rows(installed_main, proc_root=Path("/proc"))
    assert str(child.pid) not in after["detail"]


def test_an_unsearchable_gitdir_pointer_is_not_a_git_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Python 3.10-3.13 ``Path.is_dir`` raises PermissionError under an unsearchable dir."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: /locked/admin\n")
    real = Path.is_dir

    def refusing(self: Path) -> bool:
        if str(self) == "/locked/admin":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "is_dir", refusing)

    assert dd._git_dir_of(checkout) is None
    assert _rows(checkout) == []


# --- the rm repair is only ever the lock removal (#1498) ---------------------------------


def test_a_truncated_acceptance_reason_still_maps_to_acceptance_status() -> None:
    reason = "Live acceptance is red: verdict-acceptance.service: stale index.lock (180 min old); repair: rm -- /ho"

    assert repair_command(reason) == "verdict acceptance status"
    assert repair_command(reason + ")") == "verdict acceptance status"


@pytest.mark.parametrize(
    "text",
    [
        "gateway node repair: rm -rf ~; offline",
        "gateway node repair: rm -rf ~",
        "x repair: rm -- /etc/passwd",
        "x repair: rm -- /tmp/a /tmp/b/index.lock",
        "x repair: rm -- /tmp/b/index.lock.bak",
    ],
)
def test_free_text_naming_rm_is_not_returned_as_a_repair(text: str) -> None:
    assert not repair_command(text).startswith("rm")


# --- review of #1498: repairs come from structured findings only -------------------------


def _frame(
    detail: str, repairs: list[dict[str, str]] | None = None, *, summary: bool = False
) -> str:
    import io

    from rich.console import Console

    output = io.StringIO()
    ui = TerminalUI(Console(file=output, width=200, force_terminal=False))
    if summary:
        ui.doctor_summary([detail], [], repairs)
    else:
        ui.doctor_finding("Installed main index.lock", "failed", detail, repairs)
    return output.getvalue()


@pytest.mark.parametrize(
    "text",
    [
        "x; repair: rm -- /srv/app/.git/index.lock",
        "x; repair: rm -- '/srv/app/.git/index.lock'",
        "x; repair: rm -- .git/index.lock",
        "x; repair: rm -- ../../index.lock",
        "x; repair: rm -- relative/dir/index.lock",
        "x; repair: rm -- /srv/a$(touch /tmp/pwn)/index.lock",
        "x; repair: rm -- /srv/a`id`/index.lock",
        "x; repair: rm -- /srv/a&&rm${IFS}-rf${IFS}~/index.lock",
        "x; repair: rm -- /srv/a|sh/index.lock",
        "x; repair: rm -- /srv/a>/index.lock",
        "x; repair: rm -- /srv/a\nrm -rf ~\n/index.lock",
        "x; repair: rm -- ~/index.lock",
    ],
)
def test_untrusted_repair_text_never_becomes_an_rm_command(text: str) -> None:
    assert not repair_command(text).startswith("rm")
    assert "Repair: rm" not in _frame(text)
    assert "Repair: rm" not in _frame(text, summary=True)


def test_a_forged_structured_record_for_another_finding_is_ignored() -> None:
    forged = [{"kind": REMOVE_INDEX_LOCK, "finding": "something else", "path": "/a/index.lock"}]
    text = "x; repair: rm -- /a/index.lock"

    assert structured_repair(text, forged) is None
    assert "Repair: rm" not in _frame(text, forged)


@pytest.mark.parametrize(
    "path",
    [
        "relative/index.lock",
        ".git/index.lock",
        "/a/../b/index.lock",
        "/a/./index.lock",
        "/a//index.lock",
        "/a/index.lock/",
        "/a/index.lock.bak",
        "/a/notindex.lock",
        "/a/in\ndex.lock",
        "/a/b\n/index.lock",
        "/a/\x00/index.lock",
        "",
        None,
        42,
    ],
)
def test_only_a_validated_absolute_lock_path_gets_a_removal_command(path: object) -> None:
    assert index_lock_removal_command(path) is None


@pytest.mark.parametrize(
    "path",
    ["/srv/app/.git/index.lock", "/srv/a b/.git/index.lock", "/srv/a;b/$(x)'q'/.git/index.lock"],
)
def test_the_removal_command_quotes_the_path_and_round_trips(path: str) -> None:
    command = index_lock_removal_command(path)

    assert command == f"rm -- {shlex.quote(path)}"
    assert shlex.split(command) == ["rm", "--", path]


def test_a_structured_finding_prints_the_quoted_removal_in_both_views(
    tmp_path: Path, main_repo: Path
) -> None:
    odd = tmp_path / "a b;c"
    odd.mkdir()
    repo = odd / "main"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    lock = _lock(repo / ".git" / "index.lock", age=timedelta(hours=3))

    [row] = _rows(repo)
    repairs = _repairs(row)

    assert repairs == [{"kind": REMOVE_INDEX_LOCK, "finding": row["detail"], "path": str(lock)}]
    expected = f"Repair: rm -- {shlex.quote(str(lock))}"
    assert expected in _frame(row["detail"], repairs)
    assert expected in _frame(row["detail"], repairs, summary=True)


def test_a_lock_path_that_cannot_be_validated_gets_a_finding_and_no_command(
    installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dd, "index_lock_removal_command", lambda path: None)

    [row] = _rows(installed_main)

    assert row["status"] == "failed"
    assert "repair" not in row
    assert "repair_path" not in row
    assert "repair:" not in row["detail"]


def test_the_collector_attaches_the_structured_repair(
    installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _rows(installed_main)
    monkeypatch.setattr(dd, "installed_main_lock_rows", lambda: rows)
    # the same stub setup the other collector tests use
    work = installed_main.parent / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(dd, "_omniroute_api_request", lambda *a, **k: None)
    monkeypatch.setattr(dd, "gateway_health_failure", lambda *a, **k: None)
    monkeypatch.setattr(dd, "host_prerequisite_rows", lambda: [])
    monkeypatch.setattr(dd, "_systemctl_show_props", lambda unit: {})
    import verdict.documentation_preflight as documentation_preflight

    monkeypatch.setattr(documentation_preflight, "discover_sources", lambda _root=None: ())

    diag = dd._collect_doctor_diagnostics(False, interactive=False, preflight_timeout=1.0)

    assert [r["path"] for r in diag.repairs] == [str(stale)]
    assert diag.repairs[0]["finding"] in diag.issues


# --- review of #1498: which git is running, and what could not be told ------------------


def _git_blocking(*args: str, cwd: Path, settles_at: Path) -> subprocess.Popen[bytes]:
    """A real ``git`` that holds the index lock (aged 3 h) once it has applied its ``-C`` options."""
    lock = _worktree_gitdir(settles_at) / "index.lock"
    return _hold_lock(
        lock,
        cwd=cwd,
        env=_git_env(),
        argv=["git", *args, "update-index", "--stdin"],
        settles_at=settles_at,
    )


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_git_after_a_relative_dash_c_is_seen_at_its_new_cwd(installed_main: Path) -> None:
    sub = installed_main / "sub"
    sub.mkdir()
    child = _git_blocking("-C", "..", cwd=sub, settles_at=installed_main)
    try:
        # git has applied ``-C ..``: its cwd is the worktree, not ``sub``.
        assert os.readlink(f"/proc/{child.pid}/cwd") == os.path.realpath(installed_main)

        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note"
        assert str(child.pid) in row["detail"]
        assert "repair" not in row
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_git_after_two_relative_dash_c_is_seen(tmp_path: Path, installed_main: Path) -> None:
    (installed_main / "a" / "b").mkdir(parents=True)
    child = _git_blocking(
        "-C", "a", "-C", "b", "-C", "../..", cwd=installed_main, settles_at=installed_main
    )
    try:
        assert os.readlink(f"/proc/{child.pid}/cwd") == os.path.realpath(installed_main)

        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note"
        assert str(child.pid) in row["detail"]
    finally:
        child.kill()
        child.wait()


def test_dash_c_values_apply_cumulatively_to_the_launch_directory(
    tmp_path: Path, installed_main: Path
) -> None:
    lock_dir = os.path.realpath(_worktree_gitdir(installed_main))
    here = os.path.realpath(installed_main.parent)
    outside = tmp_path / "outside"
    (outside / "x").mkdir(parents=True)
    git = ["git", "-C", "outside", "-C", "x", "-C", "../../installed-main"]

    # Not moved yet (still at the launch directory), partly moved, fully moved.
    assert dd._uses_git_dir(here, [*git, "status"], lock_dir) is True
    assert dd._uses_git_dir(str(outside), [*git, "status"], lock_dir) is True
    assert dd._uses_git_dir(str(outside / "x"), [*git, "status"], lock_dir) is True
    assert dd._uses_git_dir(str(installed_main), [*git, "status"], lock_dir) is True
    # Chained relative values are not each taken against our own working directory.
    assert dd._uses_git_dir(here, ["git", "-C", "outside", "-C", "x"], lock_dir) is False


def test_relative_dash_c_is_not_taken_against_our_own_cwd(
    tmp_path: Path, installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = os.path.realpath(_worktree_gitdir(installed_main))
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "installed-main").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)  # doctor's own cwd, where ``installed-main`` would resolve

    result = dd._uses_git_dir(str(elsewhere), ["git", "-C", "installed-main", "status"], lock_dir)

    assert result is False


def test_explicit_git_dir_through_a_linked_worktree_gitfile_counts(
    tmp_path: Path, proc: Path, installed_main: Path, main_repo: Path, stale: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    gitfile = installed_main / ".git"
    _fake_proc(proc, 120, cwd=elsewhere, argv=["git", f"--git-dir={gitfile}", "status"])
    _fake_proc(proc, 121, cwd=elsewhere, argv=["git", "--git-dir", str(gitfile), "status"])
    _fake_proc(
        proc,
        122,
        cwd=tmp_path,
        argv=["git", "-C", "elsewhere", "--git-dir", os.path.relpath(gitfile, elsewhere), "gc"],
    )
    # A gitfile of the main repository's does not point at the lock directory.
    _fake_proc(
        proc,
        123,
        cwd=elsewhere,
        argv=["git", f"--git-dir={main_repo / '.git'}", "gc"],
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    for pid in ("120", "121", "122"):
        assert pid in row["detail"]
    assert "123" not in row["detail"]


def test_explicit_git_dir_gitfile_that_cannot_be_read_is_unknown(
    tmp_path: Path, installed_main: Path
) -> None:
    lock_dir = os.path.realpath(_worktree_gitdir(installed_main))
    broken = tmp_path / "broken.git"
    broken.write_text("not a gitfile")

    assert dd._uses_git_dir(str(tmp_path), ["git", f"--git-dir={broken}", "gc"], lock_dir) is None


def _returns_promptly(call: Callable[..., Any], *args: object) -> Any:
    """Run ``call`` on a thread; fail if it blocks, otherwise return or re-raise its outcome."""
    import threading

    outcome: list[tuple[str, object]] = []

    def run() -> None:
        try:
            outcome.append(("value", call(*args)))
        except BaseException as exc:
            outcome.append(("error", exc))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "blocked reading a special file"
    kind, value = outcome[0]
    if kind == "error":
        raise value  # type: ignore[misc]
    return value


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_a_fifo_as_the_git_marker_is_not_read_and_not_a_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "co"
    checkout.mkdir()
    os.mkfifo(checkout / ".git")

    assert _returns_promptly(dd._git_dir_of, checkout) is None
    with pytest.raises(dd._GitMetadataUnknownError):
        _returns_promptly(dd._locate_git_dir, checkout)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_a_fifo_swapped_in_for_a_gitfile_is_not_blocked_on(tmp_path: Path) -> None:
    fifo = tmp_path / "gitfile"
    os.mkfifo(fifo)

    with pytest.raises(dd._GitMetadataUnknownError):
        _returns_promptly(dd._read_gitfile, fifo)


@pytest.mark.skipif(not Path("/dev/zero").exists(), reason="needs /dev/zero")
def test_a_device_as_the_git_marker_is_not_read(tmp_path: Path) -> None:
    checkout = tmp_path / "co"
    checkout.mkdir()
    (checkout / ".git").symlink_to("/dev/zero")

    assert _returns_promptly(dd._git_dir_of, checkout) is None


def test_an_oversized_gitfile_is_not_read_whole(tmp_path: Path, installed_main: Path) -> None:
    checkout = tmp_path / "co"
    checkout.mkdir()
    pointer = f"gitdir: {_worktree_gitdir(installed_main)}\n"
    (checkout / ".git").write_text(pointer + "#" * 1_000_000)

    assert dd._git_dir_of(checkout) is None


def test_a_gitfile_to_a_regular_file_is_not_a_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "co"
    checkout.mkdir()
    target = tmp_path / "plain"
    target.write_text("")
    (checkout / ".git").write_text(f"gitdir: {target}\n")

    assert dd._git_dir_of(checkout) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_a_special_marker_above_a_git_cwd_is_unknown_never_stale(
    tmp_path: Path, proc: Path, installed_main: Path, stale: Path
) -> None:
    odd = tmp_path / "odd"
    (odd / "sub").mkdir(parents=True)
    os.mkfifo(odd / ".git")
    _fake_proc(proc, 130, cwd=odd / "sub")

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "130" in row["detail"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
def test_inaccessible_metadata_is_unknown_not_a_negative_match(
    tmp_path: Path, proc: Path, installed_main: Path, stale: Path
) -> None:
    locked = tmp_path / "locked"
    (locked / "sub").mkdir(parents=True)
    _fake_proc(proc, 131, cwd=locked / "sub")
    locked.chmod(0)
    try:
        lock_dir = os.path.realpath(_worktree_gitdir(installed_main))
        assert dd._git_dir_used_from(os.path.realpath(locked / "sub"), lock_dir) is None
        assert dd._uses_git_dir(str(locked / "sub"), ["git", "status"], lock_dir) is None

        [row] = _rows(installed_main, proc_root=proc)
    finally:
        locked.chmod(0o700)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "131" in row["detail"]


def test_inaccessible_metadata_is_unknown_when_stat_is_refused(
    tmp_path: Path, installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same as above without relying on file modes (also holds when the tests run as root)."""
    lock_dir = os.path.realpath(_worktree_gitdir(installed_main))
    start = tmp_path / "somewhere" / "sub"
    start.mkdir(parents=True)
    real = os.stat

    def refusing(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if str(path) == str(start / ".git"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refusing)

    assert dd._git_dir_used_from(os.path.realpath(start), lock_dir) is None
    assert dd._uses_git_dir(str(start), ["git", "log"], lock_dir) is None


def test_a_decided_state_still_wins_over_an_unknown_one(
    tmp_path: Path, installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = os.path.realpath(_worktree_gitdir(installed_main))

    # cwd unreadable, but an absolute -C that lands in the worktree is decisive for the
    # state in which git has applied it, and the other state is unknown: found wins.
    assert dd._uses_git_dir(None, ["git", "-C", str(installed_main), "gc"], lock_dir) is True
    # A relative -C with an unreadable cwd cannot be decided at all.
    assert dd._uses_git_dir(None, ["git", "-C", "rel", "gc"], lock_dir) is None


@pytest.mark.parametrize(
    "case", ["no-proc-table", "unreadable-cwd", "unreadable-comm", "special-marker", "bad-gitfile"]
)
def test_unknown_never_recommends_removal(
    case: str, tmp_path: Path, proc: Path, installed_main: Path, stale: Path
) -> None:
    proc_root = proc
    if case == "no-proc-table":
        proc_root = tmp_path / "missing-proc"
    elif case == "unreadable-cwd":
        _fake_proc(proc, 140, cwd=None)
    elif case == "unreadable-comm":
        (proc / "141").mkdir()
        (proc / "141" / "comm").mkdir()
    elif case == "special-marker":
        if not hasattr(os, "mkfifo"):
            pytest.skip("needs mkfifo")
        odd = tmp_path / "odd"
        (odd / "sub").mkdir(parents=True)
        os.mkfifo(odd / ".git")
        _fake_proc(proc, 142, cwd=odd / "sub")
    else:
        bad = tmp_path / "bad"
        (bad / "sub").mkdir(parents=True)
        (bad / ".git").write_text("gitdir: /no/such/place\n")
        _fake_proc(proc, 143, cwd=bad / "sub")

    [row] = _rows(installed_main, proc_root=proc_root)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "repair" not in row
    assert "repair_path" not in row
    assert "repair:" not in row["detail"]
    assert "rm " not in row["detail"]
    assert _repairs(row) == []
    assert structured_repair(row["detail"], _repairs(row)) is None
    assert "Repair: rm" not in _frame(row["detail"], _repairs(row))


# --- review of #1498: a git dir chosen through the environment ----------------------------


def _real_git_holding_env_selected_lock(
    tmp_path: Path, git_dir: Path
) -> tuple[subprocess.Popen[bytes], Path]:
    """A real ``git update-index --stdin`` that took ``index.lock`` through GIT_DIR.

    It runs in an unrelated directory with no ``--git-dir`` and no ``-C``: nothing in its
    cwd or command line names the git directory. Git takes the lock before it reads
    stdin and holds it until stdin closes, so the pipe keeps the writer alive.
    """
    elsewhere = tmp_path / "elsewhere"
    work_tree = tmp_path / "separate-work-tree"
    elsewhere.mkdir()
    work_tree.mkdir()
    lock = git_dir / "index.lock"
    child = subprocess.Popen(
        ["git", "update-index", "--stdin"],
        cwd=elsewhere,
        env=_git_env(GIT_DIR=str(git_dir), GIT_WORK_TREE=str(work_tree)),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not lock.exists():
            assert child.poll() is None, "git exited before it took the lock"
            assert time.monotonic() < deadline, "git never took the lock"
            time.sleep(0.02)
        stamp = (NOW - timedelta(hours=3)).timestamp()
        os.utime(lock, (stamp, stamp))
    except BaseException:
        child.kill()
        child.wait()
        raise
    return child, lock


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_git_holding_the_lock_through_git_dir_env_is_seen(
    tmp_path: Path, installed_main: Path
) -> None:
    child, lock = _real_git_holding_env_selected_lock(tmp_path, _worktree_gitdir(installed_main))
    try:
        assert os.readlink(f"/proc/{child.pid}/cwd") != os.path.realpath(installed_main)

        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note"
        assert str(child.pid) in row["detail"]
        assert "repair:" not in row["detail"]
        assert "repair_path" not in row
        assert lock.exists()
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.kill()
        child.wait()


def test_git_dir_in_the_environment_counts_wherever_git_runs(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    git_dir = _worktree_gitdir(installed_main)
    _fake_proc(proc, 130, cwd=elsewhere, environ={"GIT_DIR": str(git_dir)})
    _fake_proc(
        proc, 131, cwd=elsewhere, environ={"GIT_DIR": str(git_dir.parent.parent)}, fd_readable=True
    )
    _fake_proc(proc, 132, cwd=elsewhere, environ={"PATH": "/usr/bin"}, fd_readable=True)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "130" in row["detail"]
    assert "131" not in row["detail"]
    assert "132" not in row["detail"]


def test_relative_git_dir_in_the_environment_is_taken_against_the_cwd(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    git_dir = _worktree_gitdir(installed_main)
    start = tmp_path / "start"
    start.mkdir()
    _fake_proc(proc, 133, cwd=start, environ={"GIT_DIR": os.path.relpath(git_dir, start)})

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "133" in row["detail"]


def test_a_command_line_git_dir_overrides_the_environment(
    tmp_path: Path, installed_main: Path, main_repo: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {"GIT_DIR": str(_worktree_gitdir(installed_main))}
    _fake_proc(
        proc,
        134,
        cwd=elsewhere,
        argv=["git", f"--git-dir={main_repo / '.git'}", "gc"],
        environ=env,
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_work_tree_in_the_environment_selects_the_checkout(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 135, cwd=elsewhere, environ={"GIT_WORK_TREE": str(installed_main)})

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "135" in row["detail"]


def test_index_file_in_the_environment_inside_the_git_dir_counts(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    index = _worktree_gitdir(installed_main) / "index"
    _fake_proc(proc, 136, cwd=elsewhere, environ={"GIT_INDEX_FILE": str(index)})
    _fake_proc(
        proc,
        137,
        cwd=elsewhere,
        environ={"GIT_INDEX_FILE": str(tmp_path / "scratch-index")},
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "136" in row["detail"]
    assert "137" not in row["detail"]


def test_a_non_utf8_environment_is_read_not_fatal(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    git_dir = str(_worktree_gitdir(installed_main)).encode()
    _fake_proc(proc, 138, cwd=elsewhere, environ=b"JUNK=\xff\xfe\0GIT_DIR=" + git_dir + b"\0\xff\0")

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "138" in row["detail"]


def test_an_unreadable_environment_is_unknown_never_stale(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 139, cwd=elsewhere, environ_readable=False)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "could not check" in row["detail"]
    assert "139" in row["detail"]
    assert "repair" not in row
    assert "repair_path" not in row
    assert "repair:" not in row["detail"]
    assert _repairs(row) == []


# --- review round 3: what a relative path means, what a process is called, what vanished ----


def _hold_lock(
    lock: Path,
    *,
    age: timedelta | None = timedelta(hours=3),
    cwd: Path,
    env: dict[str, str],
    argv: list[str] | None = None,
    executable: Path | None = None,
    settles_at: Path | None = None,
) -> subprocess.Popen[bytes]:
    """A real ``git update-index --stdin`` that holds ``lock`` (aged) until killed.

    ``settles_at`` waits until git has moved its working directory there, so the process
    is observed after it has left the directory it started in.
    """
    child = subprocess.Popen(
        argv or ["git", "update-index", "--stdin"],
        executable=None if executable is None else str(executable),
        cwd=cwd,
        env=env,
        start_new_session=True,  # so the filters and aliases it starts die with it
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            assert child.poll() is None, "git exited before it took the lock"
            assert time.monotonic() < deadline, "git never took the lock"
            moved = settles_at is None or (
                os.readlink(f"/proc/{child.pid}/cwd") == os.path.realpath(settles_at)
            )
            if lock.exists() and moved:
                break
            time.sleep(0.02)
        if age is not None:
            stamp = (NOW - age).timestamp()
            os.utime(lock, (stamp, stamp))
    except BaseException:
        _release(child)
        raise
    return child


def _release(child: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)  # git and anything it started (a slow filter)
    child.kill()
    child.wait()
    if child.stdin is not None:
        child.stdin.close()
    assert not Path(f"/proc/{child.pid}").exists(), "a git process outlived its test"


def _assert_holder(row: dict[str, str], pid: int) -> None:
    """A live git is known to hold the lock: a note naming it, with no way to repair."""
    assert row["status"] == "note", row
    assert str(pid) in row["detail"]
    assert "repair" not in row
    assert "repair_path" not in row
    assert "repair:" not in row["detail"]
    assert _repairs(row) == []


def _assert_unknown_holder(row: dict[str, str], pid: int) -> None:
    assert row["status"] == "note"
    assert str(pid) in row["detail"]
    assert "could not check" in row["detail"]
    assert "repair" not in row
    assert "repair_path" not in row
    assert "repair:" not in row["detail"]
    assert _repairs(row) == []


_NEEDS_PROC = pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")


@_NEEDS_PROC
def test_a_real_git_with_a_relative_git_dir_that_changed_directory_is_unknown_not_stale(
    tmp_path: Path, installed_main: Path
) -> None:
    """Git resolved GIT_DIR at startup, then moved to the work tree; the cwd now is not it."""
    git_dir = _worktree_gitdir(installed_main)
    start = tmp_path / "start"
    work_tree = tmp_path / "deeper" / "separate-work-tree"  # not a sibling of ``start``
    start.mkdir()
    work_tree.mkdir(parents=True)
    child = _hold_lock(
        git_dir / "index.lock",
        cwd=start,
        settles_at=work_tree,
        env=_git_env(GIT_DIR=os.path.relpath(git_dir, start), GIT_WORK_TREE=str(work_tree)),
    )
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        _assert_holder(row, child.pid)
        assert (git_dir / "index.lock").exists()
    finally:
        _release(child)


@_NEEDS_PROC
def test_a_real_git_with_a_relative_index_file_that_changed_directory_is_unknown_not_stale(
    tmp_path: Path, installed_main: Path
) -> None:
    """GIT_INDEX_FILE is resolved at startup too; the git dir it names is another repository."""
    git_dir = _worktree_gitdir(installed_main)
    other = tmp_path / "other-repo"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    start = tmp_path / "start"
    work_tree = tmp_path / "deeper" / "separate-work-tree"  # not a sibling of ``start``
    start.mkdir()
    work_tree.mkdir(parents=True)
    child = _hold_lock(
        git_dir / "index.lock",
        cwd=start,
        settles_at=work_tree,
        env=_git_env(
            GIT_DIR=str(other / ".git"),
            GIT_WORK_TREE=str(work_tree),
            GIT_INDEX_FILE=os.path.relpath(git_dir / "index", start),
        ),
    )
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        _assert_holder(row, child.pid)
        assert (git_dir / "index.lock").exists()
    finally:
        _release(child)


def _lock_dir(installed_main: Path) -> str:
    return os.path.realpath(_worktree_gitdir(installed_main))


def test_a_relative_git_dir_or_index_file_that_does_not_match_is_unknown_not_no(
    tmp_path: Path, installed_main: Path
) -> None:
    lock_dir = _lock_dir(installed_main)
    start = str(tmp_path)  # unrelated to the lock, and not where git started
    assert dd._uses_git_dir(start, ["git", "gc"], lock_dir, {"GIT_DIR": "rel/.git"}) is None
    assert dd._uses_git_dir(start, ["git", "gc"], lock_dir, {"GIT_INDEX_FILE": "idx"}) is None
    assert dd._uses_git_dir(start, ["git", "gc"], lock_dir, {"GIT_WORK_TREE": "wt"}) is None
    assert dd._uses_git_dir(start, ["git", "--git-dir=rel", "gc"], lock_dir, {}) is None
    assert dd._uses_git_dir(start, ["git", "--git-dir", "rel", "gc"], lock_dir, {}) is None
    assert dd._uses_git_dir(start, ["git", "--work-tree=rel", "gc"], lock_dir, {}) is None
    # A relative -C is unpinned once something else (a work tree) can move git afterwards.
    assert (
        dd._uses_git_dir(
            start, ["git", "-C", "rel", "gc"], lock_dir, {"GIT_WORK_TREE": str(tmp_path)}
        )
        is None
    )


def test_absolute_paths_and_overridden_relative_ones_still_give_a_definite_no(
    tmp_path: Path, installed_main: Path, main_repo: Path
) -> None:
    lock_dir = _lock_dir(installed_main)
    start = str(tmp_path)
    absolute = {"GIT_DIR": str(main_repo / ".git"), "GIT_INDEX_FILE": str(tmp_path / "idx")}
    assert dd._uses_git_dir(start, ["git", "gc"], lock_dir, absolute) is False
    # A command-line --git-dir wins over a relative GIT_DIR, so the relative one is moot.
    overridden = ["git", f"--git-dir={main_repo / '.git'}", "gc"]
    assert dd._uses_git_dir(start, overridden, lock_dir, {"GIT_DIR": "rel/.git"}) is False
    # A relative -C alone is pinned by the directory discovery ends in: still decided.
    assert dd._uses_git_dir(start, ["git", "-C", "rel", "gc"], lock_dir, {}) is False


def test_a_relative_value_that_already_matches_is_still_a_positive(
    tmp_path: Path, installed_main: Path
) -> None:
    lock_dir = _lock_dir(installed_main)
    git_dir = _worktree_gitdir(installed_main)
    rel = os.path.relpath(git_dir, tmp_path)
    assert dd._uses_git_dir(str(tmp_path), ["git", "gc"], lock_dir, {"GIT_DIR": rel}) is True


def test_an_unknown_relative_holder_is_unknown_in_the_row(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 150, cwd=elsewhere, environ={"GIT_DIR": "../anywhere/.git"})

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_holder(row, 150)


@_NEEDS_PROC
@pytest.mark.parametrize(
    ("argv0", "binary"),
    [("git", "renamed-binary"), ("/opt/tools/git", "other-binary"), ("scm", "scm")],
    ids=["argv0-is-git", "argv0-path-is-git", "subcommand-only"],
)
def test_a_real_git_under_another_process_name_is_seen_by_its_argv(
    tmp_path: Path, installed_main: Path, argv0: str, binary: str
) -> None:
    real_git = shutil.which("git")
    assert real_git is not None
    link = tmp_path / "bin" / binary
    link.parent.mkdir()
    link.symlink_to(os.path.realpath(real_git))
    lock = _worktree_gitdir(installed_main) / "index.lock"
    child = _hold_lock(
        lock,
        cwd=installed_main,
        env=_git_env(),
        argv=[argv0, "update-index", "--stdin"],
        executable=link,
    )
    try:
        comm = Path(f"/proc/{child.pid}/comm").read_text().strip()
        assert comm != "git" and not comm.startswith("git-"), comm

        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note", row
        assert str(child.pid) in row["detail"]
        assert "repair" not in row
        assert lock.exists()
    finally:
        _release(child)


def test_an_inspected_process_that_only_looks_like_git_by_argv_is_not_noise(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # Neither is git, and both were inspected: their open files were read and are not the lock.
    _fake_proc(
        proc,
        151,
        comm=b"systemctl",
        cwd=elsewhere,
        argv=["systemctl", "status", "x"],
        environ_readable=False,
        fd_readable=True,
    )
    _fake_proc(
        proc,
        152,
        comm=b"python3",
        cwd=elsewhere,
        argv=["python3", "add.py", "status"],
        fd_readable=True,
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_git_named_by_argv_but_not_by_comm_is_unknown_when_it_cannot_be_inspected(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(
        proc,
        153,
        comm=b"wrapper",
        cwd=elsewhere,
        argv=["/usr/libexec/git", "gc"],
        environ_readable=False,
    )

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_holder(row, 153)


@pytest.fixture
def flaky_environ(monkeypatch: pytest.MonkeyPatch):
    """Make reading one process's environ raise FileNotFoundError, as an exiting process does."""
    state: dict[str, Any] = {"pid": None, "then": None}
    real = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self.name == "environ" and self.parent.name == str(state["pid"]):
            if state["then"] is not None:
                state["then"](self.parent)
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    return state


def test_a_process_whose_environ_vanishes_but_is_still_listed_is_unknown_not_stale(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path, flaky_environ: dict[str, Any]
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 160, cwd=elsewhere, environ={})
    flaky_environ["pid"] = 160

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_holder(row, 160)


def test_a_lock_that_disappears_during_the_scan_gives_no_row(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path, flaky_environ: dict[str, Any]
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 166, cwd=elsewhere, environ={})
    flaky_environ["pid"] = 166

    def git_finishes(entry: Path) -> None:
        shutil.rmtree(entry)
        stale.unlink()

    flaky_environ["then"] = git_finishes

    assert _rows(installed_main, proc_root=proc) == []


def test_fixture_git_ignores_a_hostile_host_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "hostile-home"
    home.mkdir()
    config = home / ".gitconfig"
    config.write_text(
        "[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n"
        "[gpg]\n\tprogram = /nonexistent/gpg\n[core]\n\thooksPath = /nonexistent/hooks\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-a-repo"))
    repo = tmp_path / "repo"
    repo.mkdir()

    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")

    seen = subprocess.run(
        ["git", "config", "--show-origin", "--list"],
        cwd=repo,
        env=_git_env(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert str(home) not in seen


def test_a_listed_entry_that_says_gone_but_is_not_dead_is_unknown(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    _fake_proc(proc, 9, cwd=None)
    (proc / "9" / "comm").unlink()  # comm raises FileNotFoundError, yet 9 is still listed

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_holder(row, 9)


def test_a_holder_is_found_by_its_open_descriptor_whatever_it_is_called(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    _fake_proc(
        proc, 140, comm=b"zzz", argv=["zzz"], cwd=tmp_path, holds=stale, environ_readable=False
    )

    [row] = _rows(installed_main, proc_root=proc)

    _assert_holder(row, 140)


def test_a_process_with_readable_descriptors_that_do_not_hold_the_lock_is_not_a_holder(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    other = tmp_path / "other-file"
    other.write_text("x")
    # Looks exactly like git (name, argv, cwd), but holds a different file: no holder at all.
    _fake_proc(proc, 141, cwd=installed_main, argv=["git", "update-index"], holds=other)

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def _real_git_binary(tmp_path: Path, name: str) -> Path:
    real = shutil.which("git")
    assert real is not None
    link = tmp_path / "bin" / name
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(os.path.realpath(real))
    return link


@_NEEDS_PROC
def test_a_renamed_git_running_add_with_a_slow_clean_filter_is_a_holder(
    tmp_path: Path, installed_main: Path
) -> None:
    """``add`` is a generic word and the binary is not called git: only the descriptor tells."""
    binary = _real_git_binary(tmp_path, "scm")
    (installed_main / "f.txt").write_text("x")
    _git(installed_main, "config", "filter.slow.clean", "sleep 30; cat")
    (installed_main / ".gitattributes").write_text("f.txt filter=slow\n")
    child = _hold_lock(
        _worktree_gitdir(installed_main) / "index.lock",
        cwd=installed_main,
        env=_git_env(),
        argv=["scm", "add", "f.txt"],
        executable=binary,
    )
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note", row
        assert "repair" not in row
        assert _repairs(row) == []
    finally:
        _release(child)


@_NEEDS_PROC
def test_a_holder_that_is_a_child_of_a_renamed_git_running_an_alias_is_found(
    tmp_path: Path, installed_main: Path
) -> None:
    binary = _real_git_binary(tmp_path, "scm")
    _git(installed_main, "config", "alias.zz", "!git update-index --stdin")
    child = _hold_lock(
        _worktree_gitdir(installed_main) / "index.lock",
        cwd=installed_main,
        env=_git_env(PATH=f"{binary.parent}{os.pathsep}{os.environ['PATH']}"),
        argv=["scm", "zz"],
        executable=binary,
    )
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note", row
        assert "repair" not in row
        assert _repairs(row) == []
    finally:
        _release(child)


def _spawn_idle(
    argv: list[str], *, cwd: Path, executable: str = "/bin/cat"
) -> subprocess.Popen[bytes]:
    """An idle process (``cat`` blocked reading its stdin) that has exec'd with ``argv``.

    It is in its own session so cleanup can kill the whole group. Returns once /proc shows
    the new command line, i.e. the exec happened: no sleep stands in for that.
    """
    child = subprocess.Popen(
        argv,
        executable=executable,
        cwd=cwd,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        want = b"\0".join(a.encode() for a in argv) + b"\0"
        deadline = time.monotonic() + 10
        while Path(f"/proc/{child.pid}/cmdline").read_bytes() != want:
            assert time.monotonic() < deadline, "the process never exec'd"
            time.sleep(0.01)
    except BaseException:
        _release(child)
        raise
    return child


@_NEEDS_PROC
def test_cat_pretending_to_be_git_is_not_a_holder(tmp_path: Path, installed_main: Path) -> None:
    lock = _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    liar = _spawn_idle(["git", "-"], cwd=installed_main)
    try:
        other = _spawn_idle(["other", "fetch", "-"], cwd=tmp_path)
    except BaseException:
        _release(liar)
        raise
    try:
        # A /proc view of exactly these two: they are inspected (own, readable) and hold
        # nothing, whatever argv[0] says.
        view = _proc_view(tmp_path / "view", liar.pid, other.pid)

        [row] = _rows(installed_main, proc_root=view)

        assert row["status"] == "failed", row
        assert lock.exists()
    finally:
        _release(liar)
        _release(other)


@_NEEDS_PROC
def test_a_killed_git_that_is_not_reaped_holds_nothing(
    tmp_path: Path, installed_main: Path
) -> None:
    """A zombie has no descriptors: it holds nothing, however /proc shows the rest of it."""
    lock = _worktree_gitdir(installed_main) / "index.lock"
    child = _hold_lock(lock, cwd=installed_main, env=_git_env())
    try:
        child.kill()  # not waited for: it stays a zombie until reaped
        deadline = time.monotonic() + 10
        while "State:\tZ" not in Path(f"/proc/{child.pid}/status").read_text():
            assert time.monotonic() < deadline, "git never became a zombie"
            time.sleep(0.02)
        seen = os.stat(lock)

        view = _proc_view(tmp_path / "view", child.pid)
        scan = dd._scan_live_git(
            os.path.realpath(_worktree_gitdir(installed_main)), view, (seen.st_dev, seen.st_ino)
        )
        [row] = _rows(installed_main, proc_root=view)

        assert child.pid not in scan.pids
        assert scan.complete, scan
        assert row["status"] == "failed", row
    finally:
        _release(child)


def _replace_lock_after_scan(
    monkeypatch: pytest.MonkeyPatch, lock: Path, replacements: list[Callable[[], None]]
) -> None:
    """Run each replacement right after a scan has finished, before the verdict reads the lock."""
    real_scan = dd._scan_live_git
    queue = list(replacements)

    def scan(*args: Any, **kwargs: Any) -> Any:
        result = real_scan(*args, **kwargs)
        if queue:
            queue.pop(0)()
        return result

    monkeypatch.setattr(dd, "_scan_live_git", scan)


@_NEEDS_PROC
def test_a_stale_lock_replaced_after_the_scan_by_a_live_holders_is_not_judged_by_the_old_age(
    installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(hours=3))
    holders: list[subprocess.Popen[bytes]] = []

    def a_live_git_takes_a_new_lock() -> None:
        lock.unlink()
        holders.append(_hold_lock(lock, cwd=installed_main, env=_git_env(), age=None))

    _replace_lock_after_scan(monkeypatch, lock, [a_live_git_takes_a_new_lock])
    try:
        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note", row
        assert "repair" not in row
        assert _repairs(row) == []
        assert lock.exists()
    finally:
        for holder in holders:
            _release(holder)


def test_a_lock_replaced_again_is_unknown_with_no_repair(
    installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(hours=3))
    generation = iter(range(1, 10))

    def another_old_lock() -> None:
        lock.unlink()
        lock.write_text("")
        stamp = int((NOW - timedelta(hours=3)).timestamp() * 1e9) + next(generation) * 10**9
        os.utime(lock, ns=(stamp, stamp))

    _replace_lock_after_scan(monkeypatch, lock, [another_old_lock, another_old_lock])

    [row] = _rows(installed_main, proc_root=Path("/proc"))

    assert row["status"] == "note", row
    assert "could not check" in row["detail"]
    assert _repairs(row) == []


def test_a_lock_that_is_replaced_by_an_identical_inode_is_still_a_different_lock(
    installed_main: Path, tmp_path: Path
) -> None:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(hours=3))
    before = dd._lock_identity(str(lock))
    lock.unlink()
    lock.write_text("")  # commonly takes the freed inode number again
    os.utime(lock, ns=(1, 2))

    assert dd._lock_identity(str(lock)) != before


def test_a_lock_removed_after_the_scan_gives_no_row(
    installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(hours=3))
    _replace_lock_after_scan(monkeypatch, lock, [lock.unlink])

    assert _rows(installed_main, proc_root=Path("/proc")) == []


# --- review of c98aef5d: an unread process or an untrusted /proc is unknown, never stale ------

_REMOVAL_WORDS = ("rm ", "rm --", "remove", "delete", "unlink", "repair")


def _assert_unknown_without_removal_advice(row: dict[str, str]) -> None:
    """Unknown: a note, no failed row, no repair_path, no rm command, no advice to remove."""
    assert row["status"] == "note", row
    assert "repair" not in row
    assert "repair_path" not in row
    assert _repairs(row) == []
    text = " ".join(str(v) for v in row.values()).lower()
    for word in _REMOVAL_WORDS:
        assert word not in text, (word, row)
    assert "could not check" in row["detail"]


def _deny_fd_listing(
    monkeypatch: pytest.MonkeyPatch, *denied: Path, error: type[OSError] = PermissionError
) -> None:
    """Make ``os.listdir`` of exactly these ``<pid>/fd`` directories fail; nothing else changes."""
    real = os.listdir
    paths = {str(p) for p in denied}

    def listdir(path: Any = ".") -> list[str]:
        if str(path) in paths:
            raise error(13, "injected: open files cannot be read", str(path))
        return real(path)

    monkeypatch.setattr(dd.os, "listdir", listdir)


@_NEEDS_PROC
def test_a_symlinked_writer_running_a_slow_filter_whose_fd_table_is_denied_is_unknown(
    tmp_path: Path, installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review's reproduction: name and arguments say nothing of git, the table is denied.

    ``writer -c filter.slow.clean=... add file``: a name that is not git and a generic ``add``.
    Not being root is not needed: the permission failure is injected on that one process.
    """
    writer = _real_git_binary(tmp_path, "writer")
    (installed_main / "file").write_text("x")
    _git(installed_main, "config", "filter.slow.clean", "sleep 30; cat")
    (installed_main / ".gitattributes").write_text("file filter=slow\n")
    child = _hold_lock(
        _worktree_gitdir(installed_main) / "index.lock",
        cwd=installed_main,
        env=_git_env(),
        argv=["writer", "-c", "filter.slow.clean=sleep 30; cat", "add", "file"],
        executable=writer,
    )
    try:
        view = _proc_view(tmp_path / "view", child.pid)
        _deny_fd_listing(monkeypatch, view / str(child.pid) / "fd")

        [row] = _rows(installed_main, proc_root=view)

        _assert_unknown_without_removal_advice(row)
        assert "1 process could not be inspected" in row["detail"]
        assert f"pid {child.pid}" in row["detail"]
        assert child.poll() is None  # the same running holder, lock still in place
    finally:
        _release(child)


@_NEEDS_PROC
def test_the_same_writer_with_readable_descriptors_is_still_found_by_its_descriptor(
    tmp_path: Path, installed_main: Path
) -> None:
    writer = _real_git_binary(tmp_path, "writer")
    (installed_main / "file").write_text("x")
    _git(installed_main, "config", "filter.slow.clean", "sleep 30; cat")
    (installed_main / ".gitattributes").write_text("file filter=slow\n")
    child = _hold_lock(
        _worktree_gitdir(installed_main) / "index.lock",
        cwd=installed_main,
        env=_git_env(),
        argv=["writer", "-c", "filter.slow.clean=sleep 30; cat", "add", "file"],
        executable=writer,
    )
    try:
        view = _proc_view(tmp_path / "view", child.pid)

        [row] = _rows(installed_main, proc_root=view)

        _assert_holder(row, child.pid)
    finally:
        _release(child)


@pytest.mark.parametrize(
    "error", [PermissionError, OSError, NotADirectoryError], ids=["eacces", "eio", "enotdir"]
)
@_NEEDS_PROC
def test_an_unreadable_same_user_process_is_unknown_whatever_the_read_error(
    tmp_path: Path, installed_main: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    lock = _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    mine = _spawn_idle(["sleeper", "-"], cwd=tmp_path)  # same uid, nothing like git
    try:
        assert os.stat(f"/proc/{mine.pid}").st_uid == os.getuid()
        view = _proc_view(tmp_path / "view", mine.pid)
        _deny_fd_listing(monkeypatch, view / str(mine.pid) / "fd", error=error)

        [row] = _rows(installed_main, proc_root=view)

        _assert_unknown_without_removal_advice(row)
        assert "1 process could not be inspected" in row["detail"]
        assert lock.exists()
    finally:
        _release(mine)


@pytest.mark.parametrize(
    ("comm", "argv"),
    [
        (b"systemctl", ["systemctl", "status", "x"]),
        (b"python3", ["python3", "add.py", "status"]),
        (b"writer", ["writer", "-c", "x=y", "add", "file"]),
        (b"git", ["git", "-C", "/somewhere/else", "status"]),
    ],
    ids=["systemctl", "python", "renamed-git", "git-elsewhere"],
)
def test_an_unreadable_unrelated_process_is_unknown_not_skipped(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path, comm: bytes, argv: list[str]
) -> None:
    """No name or argument may skip a process whose open files were not read."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _fake_proc(proc, 401, comm=comm, cwd=elsewhere, argv=argv)  # fd table unreadable

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_without_removal_advice(row)
    assert "1 process could not be inspected" in row["detail"]
    assert "pid 401" in row["detail"]


def test_an_unreadable_kernel_thread_does_not_make_the_scan_incomplete(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    """Kernel threads are unreadable to a non-root user and have no descriptors to hold a lock."""
    _fake_proc(proc, 440, comm=b"kworker/0:1", cwd=None, argv=[])
    (proc / "440" / "status").write_text("Name:\tkworker/0:1\nState:\tI (idle)\nKthread:\t1\n")

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed", row


@pytest.mark.parametrize(
    "status", ["Name:\tcat\nState:\tS (sleeping)\nKthread:\t0\n", "Name:\tcat\n", None]
)
def test_an_unreadable_process_that_is_not_a_kernel_thread_is_unknown_even_if_it_says_so(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path, status: str | None
) -> None:
    """Another user's user-space process: the default is INCOMPLETE. ``comm`` cannot excuse it."""
    _fake_proc(proc, 441, comm=b"kworker/0:1", cwd=None, argv=[])  # named like a kernel thread
    if status is not None:
        (proc / "441" / "status").write_text(status)

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_without_removal_advice(row)
    assert "pid 441" in row["detail"]


def test_every_unreadable_process_is_counted(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    for pid in (410, 411, 412):
        _fake_proc(proc, pid, comm=b"other", cwd=tmp_path, argv=["other"])
    _fake_proc(proc, 413, comm=b"other", cwd=tmp_path, argv=["other"], fd_readable=True)

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_without_removal_advice(row)
    assert "3 processes could not be inspected" in row["detail"]
    assert "pid 413" not in row["detail"]


def test_a_process_that_exited_during_the_scan_does_not_make_it_incomplete(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    # Listed, then gone: its directory has no fd table and no status, as after exit.
    (proc / "420").symlink_to(tmp_path / "no-such-process")

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed", row


def test_a_zombie_is_inspected_enough_it_holds_nothing(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    _fake_proc(proc, 421, comm=b"git", cwd=installed_main)
    (proc / "421" / "status").write_text("Name:\tgit\nState:\tZ (zombie)\n")

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed", row


def test_a_descriptor_that_cannot_be_resolved_does_not_hide_a_later_one_that_is_the_lock(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    _fake_proc(proc, 430, comm=b"other", cwd=tmp_path, argv=["other"], holds=stale)
    (proc / "430" / "fd" / "0").symlink_to(proc / "430" / "fd" / "0")  # ELOOP when followed

    [row] = _rows(installed_main, proc_root=proc)

    _assert_holder(row, 430)


def test_a_descriptor_that_cannot_be_resolved_leaves_the_process_unknown(
    tmp_path: Path, installed_main: Path, stale: Path, proc: Path
) -> None:
    _fake_proc(proc, 431, comm=b"other", cwd=tmp_path, argv=["other"], fd_readable=True)
    (proc / "431" / "fd" / "0").symlink_to(proc / "431" / "fd" / "0")  # ELOOP when followed

    [row] = _rows(installed_main, proc_root=proc)

    _assert_unknown_without_removal_advice(row)
    assert "pid 431" in row["detail"]


# --- /proc is tested before it is trusted ------------------------------------------------


def test_an_empty_proc_directory_is_not_a_complete_scan(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    empty = tmp_path / "bare-proc"
    empty.mkdir()

    [row] = _rows(installed_main, proc_root=empty)

    _assert_unknown_without_removal_advice(row)
    assert "/proc cannot be trusted" in row["detail"]


def test_a_proc_whose_self_is_another_pid_is_not_trusted(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    """A PID-namespaced or fake /proc: ``self`` is not this process."""
    root = tmp_path / "other-ns-proc"
    _trusted_proc(root)
    (root / "self").unlink()
    (root / "self").symlink_to(str(os.getpid() + 1))

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)
    assert "not this process" in row["detail"]


def test_a_proc_that_does_not_show_our_own_open_lock_is_not_trusted(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    """Filtered /proc: our own descriptor table is empty, so a holder could be missing too."""
    root = tmp_path / "filtered-proc"
    _trusted_proc(root)
    own_fd = root / str(os.getpid()) / "fd"
    own_fd.unlink()
    own_fd.mkdir()

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)
    assert "own open files" in row["detail"]


def test_a_proc_whose_own_descriptor_table_cannot_be_read_is_not_trusted(
    tmp_path: Path, installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _trusted_proc(tmp_path / "denied-proc")
    _deny_fd_listing(monkeypatch, root / str(os.getpid()) / "fd")

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)
    assert "cannot be read" in row["detail"]


def test_a_proc_that_is_not_a_proc_mount_is_not_trusted(
    tmp_path: Path, installed_main: Path, stale: Path
) -> None:
    root = _trusted_proc(tmp_path / "wrong-fs")
    (root / "mounts").write_text("tmpfs /somewhere tmpfs rw 0 0\n")

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)


@pytest.mark.parametrize("value", ["1", "2", "4", "noaccess", "invisible", "ptraceable", "9"])
def test_a_hidepid_proc_is_incomplete_unless_root(
    tmp_path: Path, installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    root = tmp_path / "hidepid-proc"
    _trusted_proc(
        root, mounts=f"proc {root} proc rw,nosuid,nodev,noexec,relatime,hidepid={value},gid=0 0 0\n"
    )
    monkeypatch.setattr(dd.os, "geteuid", lambda: 1000)

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)
    assert f"hidepid={value}" in row["detail"]

    monkeypatch.setattr(dd.os, "geteuid", lambda: 0)

    [as_root] = _rows(installed_main, proc_root=root)

    assert as_root["status"] == "failed", as_root


@pytest.mark.parametrize("value", ["0", "off"])
def test_hidepid_zero_is_a_complete_view(
    tmp_path: Path, installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    root = tmp_path / "open-proc"
    _trusted_proc(root, mounts=f"proc {root} proc rw,hidepid={value} 0 0\n")
    monkeypatch.setattr(dd.os, "geteuid", lambda: 1000)

    [row] = _rows(installed_main, proc_root=root)

    assert row["status"] == "failed", row


def test_the_topmost_proc_mount_decides_hidepid(
    tmp_path: Path, installed_main: Path, stale: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "remounted-proc"
    _trusted_proc(
        root,
        mounts=f"proc {root} proc rw 0 0\\nproc {root} proc rw,hidepid=2 0 0\\n".replace(
            "\\n", "\n"
        ),
    )
    monkeypatch.setattr(dd.os, "geteuid", lambda: 1000)

    [row] = _rows(installed_main, proc_root=root)

    _assert_unknown_without_removal_advice(row)


@_NEEDS_PROC
def test_the_real_proc_passes_the_sanity_check(installed_main: Path, stale: Path) -> None:
    seen = os.stat(stale)

    assert dd._proc_untrusted(str(stale), Path("/proc"), (seen.st_dev, seen.st_ino)) is None


@_NEEDS_PROC
@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every process")
def test_a_real_process_of_another_user_that_cannot_be_read_is_unknown(
    installed_main: Path, stale: Path
) -> None:
    """Not root: another user's processes are refused and the answer is unknown, not stale."""
    foreign = [
        p
        for p in Path("/proc").iterdir()
        if p.name.isdigit() and p.stat().st_uid != os.getuid() and not os.access(p / "fd", os.R_OK)
    ]
    if not foreign:
        pytest.skip("no process of another user whose descriptors are refused")

    [row] = _rows(installed_main, proc_root=Path("/proc"))

    _assert_unknown_without_removal_advice(row)
    assert "could not be inspected" in row["detail"]


# --- no unknown output tells the user to remove the lock ----------------------------------


def test_the_replaced_lock_unknown_output_has_no_removal_advice(
    installed_main: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _worktree_gitdir(installed_main) / "index.lock"
    _lock(lock, age=timedelta(hours=3))
    generation = iter(range(1, 10))

    def another_old_lock() -> None:
        lock.unlink()
        lock.write_text("")
        stamp = int((NOW - timedelta(hours=3)).timestamp() * 1e9) + next(generation) * 10**9
        os.utime(lock, ns=(stamp, stamp))

    _replace_lock_after_scan(monkeypatch, lock, [another_old_lock, another_old_lock])

    [row] = _rows(installed_main)

    _assert_unknown_without_removal_advice(row)


def test_the_source_has_no_removal_advice_for_unknown() -> None:
    source = Path(dd.__file__).read_text()

    assert "remove it only" not in source
