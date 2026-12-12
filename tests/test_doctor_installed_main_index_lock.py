"""Doctor row for an ``index.lock`` in the installed-main worktree (#1444).

A reinstall runs ``git`` in the installed-main worktree. A lock left behind blocks it, and
the failure shows only as a reinstall that does nothing. Doctor flags the lock, names any
thread found with it open, and never claims the lock is unused or offers to remove it:
a scan from outside cannot prove that no process holds a file. Real git layouts are built
in a temp directory; systemd is injected.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verdict import doctor_diagnostics as dd

UNIT = dd._INSTALLED_MAIN_UNIT
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
_FORBIDDEN = ("repair_path", "rm ", "rm --", "stale")

_CHILD = """
import ctypes, os, sys, threading
path, mode = sys.argv[1], sys.argv[2]
def hold():
    if mode == "thread":  # a private file table for this thread only (close_range UNSHARE)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.syscall(436, 1000000, 1000001, 2) != 0:
            print("unsupported", flush=True)
            return
    os.open(path, os.O_RDONLY)
    print("ready %d" % threading.get_native_id(), flush=True)
    sys.stdin.read()
if mode == "thread":
    worker = threading.Thread(target=hold)
    worker.start()
    worker.join()
else:
    hold()
"""


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture
def installed_main(tmp_path: Path) -> Path:
    """A linked worktree like ``~/.local/share/verdict/installed-main``."""
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "commit", "-q", "--allow-empty", "-m", "base")
    path = tmp_path / "installed-main"
    _git(main, "worktree", "add", "-q", "--detach", str(path))
    return path


@pytest.fixture
def lock_path(installed_main: Path) -> Path:
    return Path(_git(installed_main, "rev-parse", "--absolute-git-dir")) / "index.lock"


def _make_lock(lock: Path, *, age: timedelta) -> Path:
    lock.write_text("")
    stamp = (NOW - age).timestamp()
    os.utime(lock, (stamp, stamp))
    return lock


def _props(
    working_directory: Path, *, load_state: str = "loaded"
) -> Callable[[str], dict[str, str]]:
    def props(unit: str) -> dict[str, str]:
        assert unit == UNIT
        return {"LoadState": load_state, "WorkingDirectory": str(working_directory)}

    return props


def _rows(installed_main: Path, proc_root: Path, **kwargs: object) -> list[dict[str, str]]:
    return dd.installed_main_lock_rows(
        unit_props=_props(installed_main),
        now=NOW,
        proc_root=proc_root,
        **kwargs,  # type: ignore[arg-type]
    )


def _text(rows: list[dict[str, str]]) -> str:
    return " ".join(str(v) for row in rows for v in (*row.keys(), *row.values())).lower()


def _assert_flags_without_removal(rows: list[dict[str, str]], lock: Path) -> dict[str, str]:
    [row] = rows
    text = _text(rows)
    for word in _FORBIDDEN:
        assert word not in text, (word, row)
    assert str(lock) in row["detail"]
    assert "fuser" in row["detail"] and "lsof" in row["detail"]
    assert "cannot prove" in row["detail"]
    return row


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    spawned: list[subprocess.Popen[str]] = []
    yield spawned
    for child in spawned:  # each child leads its own group: kill the whole group
        with_group = child.pid
        with contextlib.suppress(ProcessLookupError):
            os.killpg(with_group, signal.SIGKILL)
        child.wait()
        for stream in (child.stdin, child.stdout):
            if stream is not None:
                stream.close()


def _holder(
    lock: Path, mode: str, children: list[subprocess.Popen[str]]
) -> tuple[subprocess.Popen[str], int]:
    """A child that holds ``lock`` open (in one thread if ``mode`` is thread); (child, tid)."""
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, str(lock), mode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    children.append(child)
    assert child.stdout is not None
    line = child.stdout.readline().split()  # blocks until the lock is open: no sleep as proof
    if line == ["unsupported"]:
        pytest.skip("close_range(CLOSE_RANGE_UNSHARE) is not available here")
    assert line[0] == "ready", line
    return child, int(line[1])


# --- what the row says -------------------------------------------------------------------


def test_an_old_lock_is_a_failed_row_that_names_the_checks(
    tmp_path: Path, installed_main: Path, lock_path: Path
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))

    row = _assert_flags_without_removal(_rows(installed_main, tmp_path / "no-proc"), lock_path)

    assert row["status"] == "failed"
    assert "180 min old" in row["detail"]
    assert f"fuser {lock_path}" in row["detail"]
    assert f"lsof {lock_path}" in row["detail"]


def test_a_young_lock_is_a_note(tmp_path: Path, installed_main: Path, lock_path: Path) -> None:
    _make_lock(lock_path, age=timedelta(seconds=30))

    row = _assert_flags_without_removal(_rows(installed_main, tmp_path / "no-proc"), lock_path)

    assert row["status"] == "note"


def test_no_lock_or_no_unit_gives_no_row(tmp_path: Path, installed_main: Path) -> None:
    assert _rows(installed_main, tmp_path) == []
    assert (
        dd.installed_main_lock_rows(
            unit_props=_props(installed_main, load_state="not-found"), now=NOW, proc_root=tmp_path
        )
        == []
    )


def test_the_lock_vanishing_before_the_report_is_said_not_crashed_on(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))

    def vanish(lock: str, proc_root: Path) -> list[str]:
        os.unlink(lock)
        return []

    monkeypatch.setattr(dd, "_lock_holders", vanish)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert "vanished" in row["detail"]
    assert "rm " not in _text([row]) and "repair_path" not in row


# --- holders found, best effort ----------------------------------------------------------


def test_a_holder_is_named_with_pid_tid_and_command_and_severity_does_not_loosen(
    installed_main: Path, lock_path: Path, children: list[subprocess.Popen[str]]
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    child, tid = _holder(lock_path, "main", children)

    row = _assert_flags_without_removal(_rows(installed_main, Path("/proc")), lock_path)

    assert f"held by pid {child.pid} tid {tid} (" in row["detail"]
    assert row["status"] == "failed"


def test_a_thread_with_a_private_file_table_is_found_by_the_task_scan(
    installed_main: Path, lock_path: Path, children: list[subprocess.Popen[str]]
) -> None:
    """The reviewer's reproduction: only a worker thread has the lock open; the leader shows none."""
    _make_lock(lock_path, age=timedelta(hours=3))
    child, tid = _holder(lock_path, "thread", children)
    assert tid != child.pid
    assert not any(
        os.path.samestat(os.stat(f"/proc/{child.pid}/fd/{fd}"), os.stat(lock_path))
        for fd in os.listdir(f"/proc/{child.pid}/fd")
    ), "the leader's own table must not show the lock for this to prove anything"

    row = _assert_flags_without_removal(_rows(installed_main, Path("/proc")), lock_path)

    assert f"held by pid {child.pid} tid {tid} (" in row["detail"]


def test_with_the_thread_scan_disabled_the_row_still_has_no_removal_text(
    installed_main: Path,
    lock_path: Path,
    children: list[subprocess.Popen[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    child, _ = _holder(lock_path, "thread", children)
    monkeypatch.setattr(dd, "_task_ids", lambda entry: [entry.name])

    row = _assert_flags_without_removal(_rows(installed_main, Path("/proc")), lock_path)

    assert "no holder found" in row["detail"]
    assert str(child.pid) not in row["detail"]
    assert row["status"] == "failed"


# --- /proc that cannot be read or tells nothing --------------------------------------------


def test_an_unreadable_empty_or_foreign_proc_still_flags_the_lock(
    tmp_path: Path, installed_main: Path, lock_path: Path
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    empty = tmp_path / "empty-proc"
    empty.mkdir()
    foreign = tmp_path / "foreign-proc"  # another user's process: its tables are refused
    (foreign / "4242").mkdir(parents=True)
    (foreign / "4242" / "fd").write_text("")  # listing it raises NotADirectoryError
    (foreign / "4242" / "comm").write_text("writer\n")

    for proc_root in (tmp_path / "missing-proc", empty, foreign):
        row = _assert_flags_without_removal(_rows(installed_main, proc_root), lock_path)
        assert row["status"] == "failed"
        assert "no holder found" in row["detail"]


# --- no scenario ever carries removal or staleness text ------------------------------------


def _scenario_none(lock: Path, tmp: Path, kids: list[subprocess.Popen[str]]) -> Path:
    return tmp / "no-proc"


def _scenario_holder(lock: Path, tmp: Path, kids: list[subprocess.Popen[str]]) -> Path:
    _holder(lock, "main", kids)
    return Path("/proc")


def _scenario_thread(lock: Path, tmp: Path, kids: list[subprocess.Popen[str]]) -> Path:
    _holder(lock, "thread", kids)
    return Path("/proc")


def _scenario_empty(lock: Path, tmp: Path, kids: list[subprocess.Popen[str]]) -> Path:
    (tmp / "empty").mkdir()
    return tmp / "empty"


@pytest.mark.parametrize("age", [timedelta(seconds=5), timedelta(minutes=11), timedelta(days=9)])
@pytest.mark.parametrize(
    "scenario", [_scenario_none, _scenario_holder, _scenario_thread, _scenario_empty]
)
def test_no_row_field_or_log_line_ever_says_stale_or_offers_removal(
    tmp_path: Path,
    installed_main: Path,
    lock_path: Path,
    children: list[subprocess.Popen[str]],
    caplog: pytest.LogCaptureFixture,
    scenario: Callable[[Path, Path, list[subprocess.Popen[str]]], Path],
    age: timedelta,
) -> None:
    _make_lock(lock_path, age=age)
    proc_root = scenario(lock_path, tmp_path, children)

    with caplog.at_level("DEBUG"):
        rows = _rows(installed_main, proc_root)

    _assert_flags_without_removal(rows, lock_path)
    for word in _FORBIDDEN:
        assert word not in caplog.text.lower()


def test_the_source_has_no_repair_or_staleness_vocabulary_for_the_lock() -> None:
    source = Path(dd.__file__).read_text()
    start = source.index("def installed_main_lock_rows")
    body = source[start : source.index("# Installed runtime provenance", start)]

    for word in ("repair_path", "REMOVE_INDEX_LOCK", "stale", "rm --"):
        assert word not in body
