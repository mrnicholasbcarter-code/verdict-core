"""#1801: an interrupted delivery never overlaps the push it left behind.

Real git, a disposable bare origin and a pre-push hook held on a barrier file. ``git`` and
``gh`` are shims on PATH: origin keeps its GitHub URL for repository identity while push and
ls-remote go to the bare repository, and nothing leaves the host.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from test_deliver_hands_off_service import Runner, repo, request, setup_run
from test_deliver_service import _make_run

from verdict.orchestration import deliver_guard
from verdict.orchestration.deliver_service import DeliverOutcome, DeliverStatus, deliver_run
from verdict.orchestration.deliver_worktree import DeliveryWorktree
from verdict.orchestration.receipt import write_run_receipt
from verdict.repository_identity import resolve_repository

pytestmark = pytest.mark.skipif(not Path("/proc").is_dir(), reason="needs /proc")

ROOT = Path(__file__).resolve().parents[1]

LAUNCHER = """
import json, sys
from pathlib import Path
from verdict.orchestration.deliver_service import DeliverRunRequest, deliver_run

result = deliver_run(
    DeliverRunRequest(
        run_dir=Path(sys.argv[1]),
        issue_number=int(sys.argv[3]),
        issue_title="test",
        repo_root=Path(sys.argv[2]),
        manual_unbound=True,
        run_ready_gate=False,
    ),
    read_run_binding=lambda _run: None,
)
print(json.dumps({"status": result.status.value, "reason": result.reason}))
"""

GIT_SHIM = """#!{python}
import os, sys
args = sys.argv[1:]
verbs = args[:5]
if "push" in verbs or "ls-remote" in verbs:
    args = [{bare!r} if a == "origin" else a for a in args]
os.execv({git!r}, [{git!r}, *args])
"""

GH_SHIM = """#!{python}
import sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print("[]")
elif args[:2] == ["pr", "create"]:
    with open({log!r}, "a") as handle:
        handle.write("create\\n")
    print("https://github.com/OWNER/REPO/pull/1")
"""

# One line per hook start: "<pid> <other hook still alive: 0|1>".
HOOK = """#!{python}
import os, signal, subprocess, sys, time
from pathlib import Path

box = Path({box!r})
mode = (box / "mode").read_text() if (box / "mode").exists() else ""


def alive(pid):
    try:
        stat = Path(f"/proc/{{pid}}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


log = box / "hooks"
earlier = log.read_text().split("\\n") if log.exists() else []
overlap = int(any(alive(line.split()[0]) for line in earlier if line))
with log.open("a") as handle:
    handle.write(f"{{os.getpid()}} {{overlap}}\\n")
if mode == "ignore-term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode in ("drop", "drop-cd"):
    os.closerange(3, 4096)
if mode == "drop-cd":
    os.chdir("/")
if mode == "leak":
    # Holds every inherited descriptor, outlives the hook and leaves its session.
    child = subprocess.Popen(
        ["sleep", "60"],
        close_fds=False,
        start_new_session=True,
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (box / "leaked").write_text(str(child.pid))
    sys.exit(0)
while not (box / "go").exists():
    time.sleep(0.02)
sys.exit(1 if (box / "reject").exists() else 0)
"""


def _wait(predicate: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


class Box:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = tmp_path / "box"
        self.path.mkdir()
        self.root, sha = repo(tmp_path)
        self.bare = tmp_path / "origin.git"
        self.run_dir = setup_run(tmp_path, sha)
        self.sha = sha
        self.issue = 1269
        self.home = tmp_path / "verdict-home"
        shims = self.path / "bin"
        shims.mkdir()
        git = subprocess.run(
            ["sh", "-c", "command -v git"], capture_output=True, text=True, check=True
        ).stdout.strip()
        scripts = {
            shims / "git": GIT_SHIM.format(python=sys.executable, bare=str(self.bare), git=git),
            shims / "gh": GH_SHIM.format(python=sys.executable, log=str(self.path / "gh")),
            self.root / ".git" / "hooks" / "pre-push": HOOK.format(
                python=sys.executable, box=str(self.path)
            ),
        }
        for path, text in scripts.items():
            path.write_text(text)
            path.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("VERDICT_HOME", str(self.home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
        monkeypatch.setenv("PYTHONPATH", str(ROOT))
        self.launchers: list[subprocess.Popen[str]] = []

    def start(self) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [sys.executable, "-c", LAUNCHER, str(self.run_dir), str(self.root), str(self.issue)],
            cwd=self.path,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.launchers.append(proc)
        return proc

    def retry(self) -> dict[str, str]:
        out, _ = self.start().communicate(timeout=60)
        result: dict[str, str] = json.loads(out.strip().splitlines()[-1])
        return result

    def hooks(self) -> list[tuple[int, int]]:
        log = self.path / "hooks"
        if not log.exists():
            return []
        return [(int(a), int(b)) for a, b in (x.split() for x in log.read_text().splitlines())]

    def interrupted(self, sig: signal.Signals, mode: str = "") -> int:
        """Start a delivery, signal its launcher while the hook waits; return the hook pid."""
        (self.path / "mode").write_text(mode)
        launcher = self.start()
        _wait(lambda: bool(self.hooks()))
        time.sleep(0.3)  # let the hook finish its setup
        launcher.send_signal(sig)
        assert launcher.wait(timeout=30) == -sig
        return self.hooks()[0][0]

    def release(self) -> None:
        (self.path / "go").touch()

    def lock_held(self) -> bool:
        key = resolve_repository(self.root).key
        path = self.home / "repos" / key / "deliver" / "run-1.lock"
        with path.open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def worktrees(self) -> list[Path]:
        return sorted(self.home.glob("repos/*/deliver/*/*/push/worktree"))

    def creates(self) -> int:
        log = self.path / "gh"
        return len(log.read_text().splitlines()) if log.exists() else 0

    def caller(self) -> tuple[str, str, str]:
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True
            ).stdout

        return (
            git("rev-parse", "HEAD"),
            git("status", "--porcelain"),
            (self.root / "file").read_text(),
        )

    def cleanup(self) -> None:
        self.release()
        for proc in self.launchers:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        leaked = self.path / "leaked"
        pids = [pid for pid, _ in self.hooks()]
        pids += [int(leaked.read_text())] if leaked.exists() else []
        for pid in pids:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    made = Box(tmp_path, monkeypatch)
    (made.root / "file").write_text("dirty caller\n")
    try:
        yield made
    finally:
        made.cleanup()


def test_live_launcher_refuses_a_second_delivery(box: Box) -> None:
    before = box.caller()
    first = box.start()
    _wait(lambda: bool(box.hooks()))
    assert box.retry()["reason"] == "delivery_in_progress"
    box.release()
    out, _ = first.communicate(timeout=60)
    assert json.loads(out.splitlines()[-1])["status"] == "delivered"
    assert len(box.hooks()) == 1
    assert box.caller() == before


def test_sigkill_keeps_the_push_exclusive_then_recovers_once(box: Box) -> None:
    before = box.caller()
    hook = box.interrupted(signal.SIGKILL)
    assert _alive(hook)
    assert box.lock_held()
    assert box.retry()["reason"] == "delivery_in_progress"
    assert len(box.hooks()) == 1
    assert box.worktrees()

    box.release()
    _wait(lambda: not _alive(hook) and not box.lock_held())
    assert box.retry()["status"] == "delivered"
    assert len(box.hooks()) == 1  # the published branch is reused, no second hook
    assert box.creates() == 1
    assert box.caller() == before


@pytest.mark.parametrize("mode", ["", "ignore-term"])
def test_sigterm_ends_the_push_before_a_retry_can_start(box: Box, mode: str) -> None:
    before = box.caller()
    hook = box.interrupted(signal.SIGTERM, mode)
    _wait(lambda: not _alive(hook), timeout=10)
    assert not box.lock_held()
    (box.path / "mode").write_text("")
    box.release()
    assert box.retry()["status"] == "delivered"
    assert [overlap for _, overlap in box.hooks()] == [0, 0]
    assert box.creates() == 1
    assert box.caller() == before


@pytest.mark.parametrize("mode", ["drop", "drop-cd"])
def test_hook_that_outlives_git_without_the_lock_still_blocks(box: Box, mode: str) -> None:
    hook = box.interrupted(signal.SIGKILL, mode)
    stat = Path(f"/proc/{hook}/stat").read_text()
    git_pid = int(stat.rsplit(")", 1)[1].split()[3])  # the session leader is git itself
    os.kill(git_pid, signal.SIGKILL)
    _wait(lambda: not _alive(git_pid) and not box.lock_held())

    assert box.retry()["reason"] == "delivery_in_progress"
    assert len(box.hooks()) == 1
    assert box.worktrees()

    box.release()
    _wait(lambda: not _alive(hook))
    assert box.retry()["status"] == "delivered"
    assert [overlap for _, overlap in box.hooks()] == [0, 0]


def test_descendant_holding_the_descriptor_keeps_the_lock_after_return(box: Box) -> None:
    (box.path / "mode").write_text("leak")
    assert box.retry()["status"] == "delivered"
    assert box.lock_held()  # delivery only closed its descriptor, it never unlocked
    assert box.retry()["reason"] == "delivery_in_progress"


def test_lock_is_free_after_a_successful_delivery_in_the_same_process(box: Box) -> None:
    box.release()

    def deliver() -> DeliverOutcome:
        return deliver_run(
            request(box.run_dir, box.root, manual_unbound=True, run_ready_gate=False),
            read_run_binding=lambda _run: None,
        )

    first = deliver()
    assert first.status is DeliverStatus.DELIVERED
    assert not box.lock_held()
    again = deliver()
    assert again.reason != "delivery_in_progress"


def test_different_run_ids_deliver_at_the_same_time(box: Box, tmp_path: Path) -> None:
    other = _make_run(tmp_path / "second")
    other = other.rename(other.with_name("run-2"))
    for file in other.rglob("*"):
        if file.is_file():
            file.write_text(
                file.read_text()
                .replace("run-1", "run-2")
                .replace("a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0", box.sha)
            )
    write_run_receipt(other)
    first = box.start()
    _wait(lambda: len(box.hooks()) == 1)
    box.run_dir, box.issue = other, 1270  # its own branch
    second = box.start()
    _wait(lambda: len(box.hooks()) == 2)  # neither waits for, or refuses, the other
    box.release()
    for launcher in (first, second):
        out, _ = launcher.communicate(timeout=60)
        assert json.loads(out.splitlines()[-1])["status"] == "delivered"


def test_old_push_running_record_refuses_until_its_attempt_directory_is_removed(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "deliver" / "r"
    worktree = run_dir / "attempt" / "push" / "worktree"
    _record(run_dir, worktree_path=str(worktree), push_session=...)
    assert not worktree.exists()  # removing the worktree alone does not clear it
    assert deliver_guard.earlier_push_may_be_live(run_dir)
    shutil.rmtree(run_dir / "attempt")
    assert not deliver_guard.earlier_push_may_be_live(run_dir)


def test_rejected_push_is_retried_through_the_hook(box: Box) -> None:
    (box.path / "reject").touch()
    box.release()
    assert box.retry()["reason"] == "vgate_rejected"
    assert box.retry()["reason"] == "vgate_rejected"
    assert [overlap for _, overlap in box.hooks()] == [0, 0]


def test_runner_that_cannot_hold_the_lock_stops_before_the_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Runner, "holds_push_lock", False, raising=False)
    root, sha = repo(tmp_path)
    runner = Runner(sha)
    result = deliver_run(
        request(setup_run(tmp_path, sha), root, manual_unbound=True, run_ready_gate=False),
        runner=runner,
        read_run_binding=lambda _run: None,
    )
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "delivery_protection_unavailable"
    assert not any(call[:2] == ["git", "push"] for call in runner.calls)


def _record(run_dir: Path, **fields: Any) -> None:
    worktree = DeliveryWorktree(
        run_dir.parent / "src", run_dir.parent / "h", "r", repository_key="k"
    )
    record = worktree._owner_record("push_running")
    record.update(fields)
    for key in [k for k, v in fields.items() if v is ...]:
        del record[key]
    attempt = run_dir / "attempt"
    attempt.mkdir(parents=True)
    (attempt / "owner.json").write_text(json.dumps(deliver_guard.sealed(record)))


@pytest.mark.parametrize(
    ("fields", "may_be_live"),
    [
        pytest.param({}, False, id="push-never-started"),
        pytest.param({"push_session": 0}, True, id="spawn-unconfirmed"),
        pytest.param({"push_session": ...}, True, id="record-without-session-field"),
        pytest.param({"push_session": "x"}, True, id="unreadable-session"),
        pytest.param({"push_session": os.getsid(0)}, True, id="live-session"),
        pytest.param({"push_session": os.getsid(0), "push_boot": "other"}, False, id="rebooted"),
        pytest.param({"push_session": 0, "state": "closed"}, False, id="closed"),
    ],
)
def test_owner_record_decides_whether_an_earlier_push_may_be_live(
    tmp_path: Path, fields: dict[str, Any], may_be_live: bool
) -> None:
    run_dir = tmp_path / "deliver" / "r"
    _record(run_dir, worktree_path=str(tmp_path / "gone" / "push" / "worktree"), **fields)
    assert deliver_guard.earlier_push_may_be_live(run_dir) is may_be_live


def test_tampered_owner_record_is_uncertain(tmp_path: Path) -> None:
    attempt = tmp_path / "r" / "attempt"
    attempt.mkdir(parents=True)
    (attempt / "owner.json").write_text("{not json")
    assert deliver_guard.earlier_push_may_be_live(tmp_path / "r")


def test_unrelated_unreadable_process_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(path: Any, *args: Any, **kwargs: Any) -> str:
        raise PermissionError(path)

    monkeypatch.setattr(os, "readlink", denied)
    run_dir = tmp_path / "r"
    _record(
        run_dir, push_session=2**22 + 1, worktree_path=str(tmp_path / "w" / "push" / "worktree")
    )
    assert not deliver_guard.earlier_push_may_be_live(run_dir)


def _hide_proc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A host with no /proc at all, such as macOS."""
    monkeypatch.setattr(deliver_guard, "_PROC", tmp_path / "no-proc")


def test_without_proc_delivery_still_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    _hide_proc(monkeypatch, tmp_path)
    root, sha = repo(tmp_path)
    runner = Runner(sha)
    result = deliver_run(
        request(setup_run(tmp_path, sha), root, manual_unbound=True, run_ready_gate=False),
        runner=runner,
        read_run_binding=lambda _run: None,
    )
    assert result.status is DeliverStatus.DELIVERED, result.reason
    assert any(call[:2] == ["git", "push"] for call in runner.calls)


def test_without_proc_only_the_run_lock_protects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "home"))
    root, _sha = repo(tmp_path)
    deliver = tmp_path / "home" / "repos" / resolve_repository(root).key / "deliver"
    _record(deliver / "r", worktree_path=str(tmp_path / "w"), push_session=0)
    assert not deliver_guard.delivery_is_quiet(root, "r")  # /proc exists: unsure, so refuse
    _hide_proc(monkeypatch, tmp_path)
    assert not deliver_guard.earlier_push_may_be_live(deliver / "r")
    assert deliver_guard.delivery_is_quiet(root, "r")
    with (deliver / "r.lock").open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not deliver_guard.delivery_is_quiet(root, "r")


@pytest.mark.parametrize("unreadable", ["proc", "listing", "boot_id", "session-stat"])
def test_unreadable_proc_is_not_absent_proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    run_dir = tmp_path / "deliver" / "r"
    _record(run_dir, worktree_path=str(tmp_path / "w"), push_session=os.getsid(0))
    boot = deliver_guard.boot_id()
    proc = tmp_path / "proc"
    (proc / "sys" / "kernel" / "random").mkdir(parents=True)
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text(boot)
    (proc / "1").mkdir()
    (proc / "1" / "stat").write_text("1 (init) S 0 1 1 0")
    monkeypatch.setattr(deliver_guard, "_PROC", proc)
    assert not deliver_guard.earlier_push_may_be_live(run_dir)  # readable: nothing is live

    method, target = {
        "proc": ("stat", proc),
        "listing": ("iterdir", proc),
        "boot_id": ("read_text", proc / "sys" / "kernel" / "random" / "boot_id"),
        "session-stat": ("read_bytes", proc / "1" / "stat"),
    }[unreadable]
    real = getattr(Path, method)

    def denied(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == target:
            raise PermissionError(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, denied)
    assert deliver_guard.earlier_push_may_be_live(run_dir)
