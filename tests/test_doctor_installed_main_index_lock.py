"""Doctor row for an ``index.lock`` in the installed-main worktree (#1444).

A reinstall runs ``git`` in the installed-main worktree. A lock left behind blocks it, and
the failure shows only as a reinstall that does nothing. Doctor flags the lock, names any
thread found with it open, and never claims the lock is unused or offers to remove it:
a scan from outside cannot prove that no process holds a file. Real git layouts are built
in a temp directory; systemd is injected.
"""

from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.console import Console

from verdict import doctor_diagnostics as dd
from verdict.home_action_render import render_doctor
from verdict.terminal_ui import TerminalUI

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


@pytest.mark.parametrize("entrypoint", ["cli", "home"])
@pytest.mark.parametrize("hostile", [False, True])
def test_lock_is_report_only_in_finding_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, hostile: bool
) -> None:
    from verdict import cli

    checkout = tmp_path / ("repo\nrepair: cp x y;\x1b[31m" if hostile else "repo")
    git_dir = checkout / ".git"
    git_dir.mkdir(parents=True)
    lock = _make_lock(git_dir / "index.lock", age=timedelta(hours=2))
    if hostile:
        task = tmp_path / "42/task/42"
        (task / "fd").mkdir(parents=True)
        (task / "fd/3").symlink_to(lock)
        (task / "comm").write_text("stale;\nrm -- x\n")
    [row] = _rows(checkout, tmp_path)
    diag = dd.DoctorDiagnostics()
    diag.config_loaded = True
    diag.sections = [(row["label"], row["status"], row["detail"])]
    diag.issues = [row["detail"]]
    output = io.StringIO()
    console = Console(file=output, width=1000, color_system=None)
    if entrypoint == "cli":
        monkeypatch.setattr(cli, "console", console)
        monkeypatch.setattr(dd, "_collect_doctor_diagnostics", lambda *a, **kw: diag)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_doctor()
        assert exc.value.code == 1
    else:
        render_doctor(
            TerminalUI(console),
            {"sections": [{**row, "state": row["status"]}], "issues": diag.issues},
        )
    text = output.getvalue()
    assert row["label"] in text and "ISSUES (1)" in text
    assert text.count("120 min old") == 2
    assert "Repair:" not in text and "repair hints" not in text
    assert text.count("Repair:") == 0
    assert "verdict setup --recommended" not in text
    assert "remove it only" not in text
    if hostile:
        assert "\n" not in row["detail"] and "\x1b" not in row["detail"]
        assert text.count(r"'stale;\nrm -- x'") == 2
        assert text.count(ascii(str(lock))) == 2


def test_lock_holder_text_cannot_change_first_run_severity(
    tmp_path: Path, installed_main: Path
) -> None:
    lock_path = _make_lock(
        Path(_git(installed_main, "rev-parse", "--absolute-git-dir")) / "index.lock",
        age=timedelta(hours=2),
    )
    task = tmp_path / "42/task/42"
    (task / "fd").mkdir(parents=True)
    (task / "fd/3").symlink_to(lock_path)
    (task / "comm").write_text("is missing\n")

    [row] = _rows(installed_main, tmp_path)
    status = dd.first_run_status(row, configured=False)

    assert row["status"] == "failed"
    assert status == "failed"


def test_other_findings_still_get_repairs_even_if_they_mention_index_lock() -> None:
    output = io.StringIO()
    ui = TerminalUI(Console(file=output, width=200))
    detail = "Installed main index.lock; repair: cp config.example config"
    ui.doctor_finding("Configuration", "failed", detail)
    ui.doctor_summary([detail], [])
    assert output.getvalue().count("Repair: cp config.example config") == 2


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

    def vanish(seen: os.stat_result, proc_root: Path) -> list[str]:
        lock_path.unlink()
        return []

    monkeypatch.setattr(dd, "_lock_holders", vanish)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert "vanished" in row["detail"]
    assert "rm " not in _text([row]) and "repair_path" not in row


def test_new_lock_is_remeasured_after_verified_identity_change(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    replacement = _make_lock(tmp_path / "replacement", age=timedelta(seconds=30))
    scan = dd._lock_holders
    changed = False

    def replace_during_scan(seen: os.stat_result, proc_root: Path) -> list[str]:
        nonlocal changed
        holders = scan(seen, proc_root)
        if not changed:
            changed = True
            replacement.replace(lock_path)
        return holders

    monkeypatch.setattr(dd, "_lock_holders", replace_during_scan)
    [row] = _rows(installed_main, tmp_path)
    assert row["status"] == "note"
    assert "0 min old" in row["detail"]
    assert "changed while being checked" not in row["detail"]


def test_replacement_between_stability_check_and_age_read_is_not_reported(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    lstat = os.lstat
    calls = 0
    replacement = tmp_path / "replacement-for-final-age-check"
    _make_lock(replacement, age=timedelta(seconds=30))

    def replace_after_stability_check(path: str) -> os.stat_result:
        nonlocal calls
        if Path(path) == lock_path:
            calls += 1
            result = lstat(path)
            if calls == 2:
                lock_path.unlink()
                replacement.rename(lock_path)
            return result
        return lstat(path)

    monkeypatch.setattr(os, "lstat", replace_after_stability_check)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert "0 min old" in row["detail"]
    assert "180 min old" not in row["detail"]
    assert "changed while being checked" not in row["detail"]


def test_final_lstat_stable_replacement_is_remeasured(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    replacement = _make_lock(tmp_path / "final-check-replacement", age=timedelta(seconds=30))
    lstat = os.lstat
    calls = 0

    def replace_after_stability_check(path: str) -> os.stat_result:
        nonlocal calls
        if Path(path) == lock_path:
            calls += 1
            result = lstat(path)
            if calls == 1:
                lock_path.unlink()
                replacement.rename(lock_path)
            return result
        return lstat(path)

    monkeypatch.setattr(os, "lstat", replace_after_stability_check)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert "0 min old" in row["detail"]
    assert "changed while being checked" not in row["detail"]


def test_repeated_lock_replacement_is_reported_for_retry(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    replacements = [
        _make_lock(tmp_path / f"replacement-{index}", age=timedelta(seconds=index + 1))
        for index in range(3)
    ]
    scan = dd._lock_holders
    calls = 0

    def replace_during_every_scan(seen: os.stat_result, proc_root: Path) -> list[str]:
        nonlocal calls
        holders = scan(seen, proc_root)
        replacements[calls].replace(lock_path)
        calls += 1
        return holders

    monkeypatch.setattr(dd, "_lock_holders", replace_during_every_scan)
    [row] = _rows(installed_main, tmp_path)

    assert calls == 3
    assert row["status"] == "note"
    assert "changed while being checked; retry verdict doctor" in row["detail"]
    assert "min old" not in row["detail"]
    assert "no holder found" not in row["detail"]
    assert "fuser" not in row["detail"] and "lsof" not in row["detail"]


def test_in_place_metadata_change_is_reported_for_retry(
    tmp_path: Path, installed_main: Path, lock_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    scan = dd._lock_holders

    def mutate(seen: os.stat_result, proc_root: Path) -> list[str]:
        holders = scan(seen, proc_root)
        lock_path.write_text("replacement with new length")
        os.utime(lock_path, ns=(seen.st_atime_ns, seen.st_mtime_ns))
        return holders

    monkeypatch.setattr(dd, "_lock_holders", mutate)
    [row] = _rows(installed_main, tmp_path)
    assert row["status"] == "note"
    assert "changed while being checked" in row["detail"]


@pytest.mark.parametrize("deny_at", [1, 2])
def test_cannot_inspect_is_not_absence_or_disappearance(
    tmp_path: Path,
    installed_main: Path,
    lock_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deny_at: int,
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    lstat = os.lstat
    calls = 0

    def denied(path: str) -> os.stat_result:
        nonlocal calls
        if Path(path) == lock_path:
            calls += 1
            if calls == deny_at:
                raise PermissionError
        return lstat(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", denied)
        [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert "cannot be inspected (PermissionError)" in row["detail"]
    assert not any(word in row["detail"] for word in ("vanished", "min old", "holder", "fuser"))


@pytest.mark.parametrize("dangling", [True, False])
def test_lock_symlink_is_reported_without_borrowing_target_age_or_holders(
    tmp_path: Path, installed_main: Path, lock_path: Path, dangling: bool
) -> None:
    target = tmp_path / "other"
    if not dangling:
        _make_lock(target, age=timedelta(hours=3))
        fd = tmp_path / "42/task/42/fd"
        fd.mkdir(parents=True)
        (fd / "3").symlink_to(target)
    lock_path.symlink_to(target)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert str(lock_path) in row["detail"] and "symlink" in row["detail"]
    assert "blocks" in row["detail"]
    assert not any(word in row["detail"] for word in ("min old", "pid", "fuser"))
    assert lock_path.is_symlink()


# --- holders found, best effort ----------------------------------------------------------


@pytest.mark.parametrize("entry_kind", ["directory", "fifo"])
def test_non_regular_lock_entry_is_not_reported_as_file_age_or_holder(
    tmp_path: Path, installed_main: Path, lock_path: Path, entry_kind: str
) -> None:
    if entry_kind == "directory":
        lock_path.mkdir()
        os.utime(lock_path, ((NOW - timedelta(hours=3)).timestamp(),) * 2)
    else:
        os.mkfifo(lock_path)
        os.utime(lock_path, ((NOW - timedelta(hours=3)).timestamp(),) * 2)
    (tmp_path / "42/task/42/fd").mkdir(parents=True)
    (tmp_path / "42/task/42/fd/3").symlink_to(lock_path)

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "note"
    assert ("directory" if entry_kind == "directory" else "non-regular") in row["detail"]
    assert "min old" not in row["detail"]
    assert "pid 42" not in row["detail"]


def test_nine_holders_names_every_matching_thread(
    tmp_path: Path, installed_main: Path, lock_path: Path
) -> None:
    _make_lock(lock_path, age=timedelta(hours=3))
    for tid in range(10, 19):
        task = tmp_path / "10/task" / str(tid)
        (task / "fd").mkdir(parents=True)
        (task / "fd/3").symlink_to(lock_path)
        (task / "comm").write_text(f"worker-{tid}\n")

    [row] = _rows(installed_main, tmp_path)

    assert row["status"] == "failed"
    assert row["detail"].count("pid 10 tid ") == 9
    for tid in range(10, 19):
        assert f"pid 10 tid {tid} ('worker-{tid}')" in row["detail"]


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
