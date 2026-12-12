"""Doctor row for a stale ``index.lock`` in the installed-main worktree (#1444).

A reinstall runs ``git`` in the installed-main worktree. A lock left by a killed git
command blocks it, and the failure shows only as a reinstall that does nothing. The
check reads real git layouts built in a temp directory; systemd is injected.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verdict import doctor_diagnostics as dd
from verdict.doctor_presentation import repair_command

NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
UNIT = "verdict-acceptance.service"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=cwd,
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


def _props(working_directory: Path | None, *, load_state: str = "loaded"):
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


_EMPTY_PROC: list[Path] = []


@pytest.fixture(autouse=True)
def _no_host_processes(tmp_path: Path) -> None:
    """Tests that do not care about processes see an empty process table, not the host's."""
    empty = tmp_path / "empty-proc"
    empty.mkdir()
    _EMPTY_PROC[:] = [empty]


def _rows(working_directory: Path | None, **kwargs: object) -> list[dict[str, str]]:
    kwargs.setdefault("proc_root", _EMPTY_PROC[0])
    return dd.installed_main_lock_rows(unit_props=_props(working_directory), now=NOW, **kwargs)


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
def test_an_unknown_installed_main_gives_no_row(props, tmp_path: Path) -> None:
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
) -> None:
    """One /proc/<pid> entry. ``cwd=None`` makes the cwd link unreadable (as another user's)."""
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "comm").write_bytes(comm + b"\n")
    if cmdline_readable:
        parts = [a if isinstance(a, bytes) else a.encode() for a in (argv or ["git", "status"])]
        (entry / "cmdline").write_bytes(b"\0".join(parts) + b"\0")
    else:
        (entry / "cmdline").mkdir()  # reading it raises
    if cwd is None:
        (entry / "cwd").write_text("")  # readlink raises: not a symlink
    else:
        (entry / "cwd").symlink_to(cwd)


@pytest.fixture
def stale(installed_main: Path) -> Path:
    return _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    root.mkdir()
    return root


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
    _fake_proc(proc, 82, cwd=installed_main, argv=["git", f"--git-dir={main_repo / '.git'}", "gc"])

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
    _fake_proc(proc, 83, cwd=nested)
    _fake_proc(proc, 84, cwd=plain)
    _fake_proc(proc, 85, cwd=installed_main.parent, argv=["git", "-C", str(nested), "status"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_git_in_the_main_repository_does_not_count(
    proc: Path, installed_main: Path, main_repo: Path, stale: Path
) -> None:
    _fake_proc(proc, 1, cwd=main_repo)
    _fake_proc(proc, 2, comm=b"bash", cwd=installed_main, argv=["bash"])
    (proc / "self").mkdir()  # non-pid entries are ignored
    (proc / "9").mkdir()  # a process that vanished mid-scan (no files) is ignored

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_a_non_utf8_process_name_does_not_crash_the_scan(
    proc: Path, installed_main: Path, stale: Path
) -> None:
    _fake_proc(proc, 6, comm=b"gi\xfft", cwd=installed_main)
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
    assert repair_command(row["detail"]) == f"rm -- {shlex.quote(str(stale))}"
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
    assert repair_command(row["detail"]) == f"rm -- {shlex.quote(str(stale))}"


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_blocking_git_in_the_worktree_is_seen(installed_main: Path, stale: Path) -> None:
    child = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=installed_main,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            assert child.poll() is None, "git exited before it could be observed"
            if Path(f"/proc/{child.pid}/comm").read_text().strip() == "git":
                break
            assert time.monotonic() < deadline, "child never became git"
            time.sleep(0.02)

        [row] = _rows(installed_main, proc_root=Path("/proc"))

        assert row["status"] == "note"
        assert str(child.pid) in row["detail"]
    finally:
        child.kill()
        child.wait()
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


def test_a_lock_path_with_a_semicolon_is_returned_whole() -> None:
    path = "/srv/a;b/.git/index.lock"

    assert repair_command(f"x; repair: rm -- {shlex.quote(path)}") == f"rm -- {shlex.quote(path)}"
