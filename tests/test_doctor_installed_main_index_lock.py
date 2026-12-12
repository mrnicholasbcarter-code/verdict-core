"""Doctor row for a stale ``index.lock`` in the installed-main worktree (#1444).

A reinstall runs ``git`` in the installed-main worktree. A lock left by a killed git
command blocks it, and the failure shows only as a reinstall that does nothing. The
check reads real git layouts built in a temp directory; systemd is injected.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verdict import doctor_diagnostics as dd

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


def _rows(working_directory: Path | None, **kwargs: object) -> list[dict[str, str]]:
    return dd.installed_main_lock_rows(unit_props=_props(working_directory), now=NOW, **kwargs)


def test_stale_lock_in_a_linked_worktree_is_a_failed_row(installed_main: Path) -> None:
    lock = _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))

    [row] = _rows(installed_main)

    assert row["status"] == "failed"
    assert row["unit"] == UNIT
    assert str(lock) in row["detail"]
    assert "3.0 h" in row["detail"]
    assert f"rm {lock}" in row["detail"]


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
    assert "48.0 h" in row["detail"]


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


def _fake_proc(root: Path, pid: int, *, comm: str, cwd: Path, cmdline: list[str]) -> None:
    entry = root / str(pid)
    entry.mkdir(parents=True)
    (entry / "comm").write_text(comm + "\n")
    (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in cmdline) + b"\0")
    (entry / "cwd").symlink_to(cwd)


def test_an_old_lock_with_a_live_git_process_in_the_worktree_is_a_note(
    tmp_path: Path, installed_main: Path
) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    proc = tmp_path / "proc"
    _fake_proc(proc, 4242, comm="git", cwd=installed_main, cmdline=["git", "pull"])

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"
    assert "4242" in row["detail"]
    assert "git" in row["detail"]


def test_a_live_git_process_named_by_dash_c_counts(tmp_path: Path, installed_main: Path) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc = tmp_path / "proc"
    _fake_proc(
        proc, 77, comm="git", cwd=elsewhere, cmdline=["git", "-C", str(installed_main), "fetch"]
    )

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "note"


def test_unrelated_processes_do_not_hide_a_stale_lock(
    tmp_path: Path, installed_main: Path, main_repo: Path
) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    proc = tmp_path / "proc"
    _fake_proc(proc, 1, comm="git", cwd=main_repo, cmdline=["git", "status"])
    _fake_proc(proc, 2, comm="bash", cwd=installed_main, cmdline=["bash"])
    (proc / "self").mkdir()  # non-pid entries are ignored
    (proc / "9").mkdir()  # a process that vanished mid-scan (no files) is ignored

    [row] = _rows(installed_main, proc_root=proc)

    assert row["status"] == "failed"


def test_an_unreadable_process_table_still_reports_the_stale_lock(
    tmp_path: Path, installed_main: Path
) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))

    [row] = _rows(installed_main, proc_root=tmp_path / "no-such-proc")

    assert row["status"] == "failed"


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="needs Linux /proc")
def test_a_real_git_process_in_the_worktree_is_seen(tmp_path: Path, installed_main: Path) -> None:
    _lock(_worktree_gitdir(installed_main) / "index.lock", age=timedelta(hours=3))
    fake_git = tmp_path / "bin" / "git"
    fake_git.parent.mkdir()
    fake_git.symlink_to(Path(shutil.which("sleep") or "/bin/sleep"))
    child = subprocess.Popen([str(fake_git), "30"], cwd=installed_main)
    try:
        deadline = time.monotonic() + 5
        while Path(f"/proc/{child.pid}/comm").read_text().strip() != "git":
            assert time.monotonic() < deadline, "child never became git"
            time.sleep(0.02)

        [row] = _rows(installed_main)

        assert row["status"] == "note"
        assert str(child.pid) in row["detail"]
    finally:
        child.kill()
        child.wait()
    [after] = _rows(installed_main)
    assert after["status"] == "failed"
