"""Closeout's one spawn function, its scrub and its judge (tasks 6.1 to 6.3; D4, D6).

Every real-child test builds its own temporary installed main (a root with a symlinked
virtualenv and a stub ``verdict/__main__.py``) and runs a small script through it, so
nothing here depends on another test helper. Every pid a test creates is killed in the
fixture's teardown, so a failing assertion leaves no process behind.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from verdict.closeout import execute
from verdict.closeout.allowlist import RefusalError
from verdict.security import redact_text

# Runs the file named by ``argv[1]``: lets one stub main serve any scenario script.
SCRIPT_MAIN = "import sys\nexec(compile(open(sys.argv[1]).read(), sys.argv[1], 'exec'))\n"

# Reports how it was started, for the scenario of the allowlisted command.
INFO_MAIN = """\
import json, os, sys
print(json.dumps({
    "orig_argv": sys.orig_argv,
    "cwd": os.getcwd(),
    "stdin": sys.stdin.read(),
    "session_leader": os.getsid(0) == os.getpid(),
    "group_leader": os.getpgrp() == os.getpid(),
}))
"""

# The test's own stand-in for a stream with no end.
ENDLESS = """\
import sys
line = "x" * 1023 + "\\n"
while True:
    sys.{stream}.write(line)
    sys.{stream}.flush()
"""

AKIA = "AKIAQWERTYUIOP1234ZX"
OMA = "oma_live_" + ("Zq8Lr2Vx5Ns9Td4Wm7Hc1Yb6Gf3Kj0Pa" * 2)[:43]
SK = "sk-Ab3Cd4Ef5Gh6Ij7Kl8Mn9Op0Qr"
BEARER = "q1w2e3r4t5y6u7i8o9p0a1s2d3f4"
GRACE = 2.0
MARGIN = 3.0
MIB = 1024 * 1024


def _gone(pid: int, wait: float = 2.0) -> bool:
    """True once the process is not running; a zombie counts as gone."""
    deadline = time.monotonic() + wait
    while True:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return True
        if state in {"Z", "X"}:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


@pytest.fixture
def reap() -> Iterator[Callable[[int], None]]:
    """Register a pid; teardown kills it and its group whatever the test did."""
    pids: list[int] = []
    yield pids.append
    for pid in pids:
        for kill in (os.killpg, os.kill):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                kill(pid, signal.SIGKILL)


def make_root(tmp_path: Path, main: str = SCRIPT_MAIN, name: str = "main") -> Path:
    """A temporary installed main: symlink virtualenv, ``pyvenv.cfg``, stub package."""
    root = tmp_path / name
    (root / ".venv" / "bin").mkdir(parents=True)
    base = Path(getattr(sys, "_base_executable", sys.executable))
    (root / ".venv" / "bin" / "python").symlink_to(base)
    (root / ".venv" / "pyvenv.cfg").write_text(f"home = {base.parent}\n")
    (root / "verdict").mkdir()
    (root / "verdict" / "__init__.py").write_text("")
    (root / "verdict" / "__main__.py").write_text(main)
    return root


def run_script(root: Path, body: str, **kwargs: object) -> execute.SpawnResult:
    """Run ``body`` as a child of the ``verdict`` kind in ``root``."""
    (root / "scenario.py").write_text(textwrap.dedent(body))
    options: dict[str, object] = {"timeout": 10.0}
    options.update(kwargs)
    return execute.spawn("verdict", ["scenario.py"], root=root, **options)  # type: ignore[arg-type]


def text_of(result: execute.SpawnResult) -> str:
    return execute.scrub_output(result.stdout, result.stderr, cut=result.cut, home="/nonexistent")


class TestSpawn:
    def test_allowlisted_command_runs_from_installed_main(self, tmp_path: Path) -> None:
        root = make_root(tmp_path, main=INFO_MAIN)
        result = execute.spawn("verdict", ["doctor", "--json"], root=root, timeout=10)
        assert result.failure is None
        assert result.exit_code == 0
        interpreter = str(root / ".venv" / "bin" / "python")
        assert list(result.command) == [interpreter, "-m", "verdict", "doctor", "--json"]
        seen = json.loads(result.stdout)
        assert seen["orig_argv"] == [interpreter, "-m", "verdict", "doctor", "--json"]
        assert Path(seen["cwd"]).resolve() == root.resolve()
        assert seen["stdin"] == ""
        assert seen["session_leader"] is True
        assert seen["group_leader"] is True

    def test_other_kinds_run_in_the_root_without_a_shell(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        result = execute.spawn("git", ["rev-parse", "--show-toplevel"], root=root, timeout=10)
        assert result.failure is None
        assert result.stdout.decode().strip() == str(root.resolve())
        assert list(result.command)[:2] == ["git", "rev-parse"]
        # An argument list is never a string, and a kind is one of the five.
        with pytest.raises(TypeError):
            execute.spawn("git", "status", root=root, timeout=1)
        with pytest.raises(ValueError, match="kind"):
            execute.spawn("curl", ["-s", "x"], root=root, timeout=1)

    def test_missing_program_is_a_spawn_error_not_a_crash(self, tmp_path: Path) -> None:
        root = tmp_path / "repo"
        root.mkdir()
        result = execute.spawn(
            "gh_api", ["x"], root=root, timeout=5, environ={"PATH": str(tmp_path / "empty")}
        )
        assert result.failure == "spawn_error"
        assert result.exit_code is None

    def test_symlinked_virtualenv_interpreter_runs_from_installed_main(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        main = "import sys, verdict\nprint(sys.prefix)\nprint(verdict.__file__)\n"
        root = make_root(tmp_path, main=main)
        interpreter = root / ".venv" / "bin" / "python"
        assert interpreter.is_symlink()
        assert not Path(os.readlink(interpreter)).resolve().is_relative_to(root.resolve())
        decoy = tmp_path / "decoy"
        (decoy / "verdict").mkdir(parents=True)
        (decoy / "verdict" / "__init__.py").write_text("")
        (decoy / "verdict" / "__main__.py").write_text("print('decoy')\n")
        monkeypatch.setenv("PYTHONPATH", str(decoy))
        monkeypatch.setenv("PYTHONSAFEPATH", "1")
        result = execute.spawn("verdict", [], root=root, timeout=10)
        assert result.failure is None, result.stderr
        prefix, package = result.stdout.decode().split("\n")[:2]
        assert Path(prefix).resolve() == (root / ".venv").resolve()
        assert Path(package).resolve().is_relative_to(root.resolve())
        assert result.command[0] == str(interpreter)

    @pytest.mark.parametrize(
        "fault", ["missing", "dangling", "not_executable", "no_pyvenv_cfg", "venv_symlinked_out"]
    )
    def test_unusable_virtualenv_is_refused(self, tmp_path: Path, fault: str) -> None:
        root = make_root(tmp_path)
        venv = root / ".venv"
        if fault == "missing":
            for path in sorted(venv.rglob("*"), reverse=True):
                path.unlink() if not path.is_dir() or path.is_symlink() else path.rmdir()
            venv.rmdir()
        elif fault == "dangling":
            (venv / "bin" / "python").unlink()
            (venv / "bin" / "python").symlink_to(tmp_path / "no-such-python")
        elif fault == "not_executable":
            (venv / "bin" / "python").unlink()
            (venv / "bin" / "python").write_text("#!/bin/sh\n")
            (venv / "bin" / "python").chmod(0o644)
        elif fault == "no_pyvenv_cfg":
            (venv / "pyvenv.cfg").unlink()
        else:
            outside = tmp_path / "outside"
            venv.rename(outside)
            venv.symlink_to(outside)
        with pytest.raises(RefusalError) as refused:
            execute.spawn("verdict", ["doctor"], root=root, timeout=5)
        assert getattr(refused.value, "reason", None) == "venv_unusable"
        with pytest.raises(RefusalError):
            execute.spawn("check_dod", ["--draft"], root=root, timeout=5)

    @pytest.mark.parametrize("fault", ["missing", "symlinked_out"])
    def test_package_outside_installed_main_is_refused(self, tmp_path: Path, fault: str) -> None:
        root = make_root(tmp_path)
        if fault == "missing":
            (root / "verdict" / "__main__.py").unlink()
        else:
            outside = tmp_path / "elsewhere"
            (root / "verdict").rename(outside)
            (root / "verdict").symlink_to(outside)
        with pytest.raises(RefusalError) as refused:
            execute.spawn("verdict", ["doctor"], root=root, timeout=5)
        assert getattr(refused.value, "reason", None) == "package_not_in_installed_main"

    def test_child_environment_carries_no_consent_switch_or_python_path_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in (
            "VERDICT_LIVE_SMOKE",
            "VERDICT_PREPUSH_SKIP",
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONSAFEPATH",
        ):
            monkeypatch.setenv(name, "1" if name != "PYTHONHOME" else str(tmp_path))
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "0")
        monkeypatch.setenv("CLOSEOUT_KEEPS_THIS", "yes")
        root = make_root(tmp_path)
        # The decoy PYTHONHOME would break the interpreter if it reached the child.
        result = run_script(root, "import json, os\nprint(json.dumps(dict(os.environ)))\n")
        assert result.failure is None, result.stderr
        seen = json.loads(result.stdout)
        for name in (
            "VERDICT_LIVE_SMOKE",
            "VERDICT_PREPUSH_SKIP",
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONSAFEPATH",
        ):
            assert name not in seen
        assert seen["PYTHONDONTWRITEBYTECODE"] == "1"
        assert seen["CLOSEOUT_KEEPS_THIS"] == "yes"
        assert execute.child_environment({"A": "1", "PYTHONPATH": "x"}) == {
            "A": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def test_timeout_kills_the_process_group(
        self, tmp_path: Path, reap: Callable[[int], None]
    ) -> None:
        root = make_root(tmp_path)
        started = time.monotonic()
        result = run_script(
            root,
            """\
            import subprocess, time
            sleeper = subprocess.Popen(["sleep", "60"])
            open("pid", "w").write(str(sleeper.pid))
            time.sleep(60)
            """,
            timeout=1.0,
        )
        pid = int((root / "pid").read_text())
        reap(pid)
        assert result.failure == "timeout"
        assert result.exit_code is None
        assert time.monotonic() - started < 1.0 + GRACE + MARGIN
        assert _gone(pid)

    @pytest.mark.parametrize("holds", ["both", "stderr_only", "neither"])
    def test_normal_exit_leaves_no_descendant_and_ends_capture_within_the_bound(
        self, tmp_path: Path, reap: Callable[[int], None], holds: str
    ) -> None:
        root = make_root(tmp_path)
        redirect = {
            "both": "",
            "stderr_only": ", stdout=subprocess.DEVNULL",
            "neither": ", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL",
        }[holds]
        started = time.monotonic()
        result = run_script(
            root,
            f"""\
            import subprocess
            sleeper = subprocess.Popen(["sleep", "60"]{redirect})
            open("pid", "w").write(str(sleeper.pid))
            print("expected text", flush=True)
            """,
            timeout=10.0,
            grace=GRACE,
        )
        pid = int((root / "pid").read_text())
        reap(pid)
        elapsed = time.monotonic() - started
        assert result.failure is None
        assert result.exit_code == 0
        assert elapsed < GRACE + MARGIN
        assert "expected text" in text_of(result)
        assert _gone(pid)

    def test_descendant_outside_the_group_cannot_hold_capture_open(
        self, tmp_path: Path, reap: Callable[[int], None]
    ) -> None:
        root = make_root(tmp_path)
        started = time.monotonic()
        result = run_script(
            root,
            """\
            import subprocess
            sleeper = subprocess.Popen(
                ["sleep", "60"], start_new_session=True, stderr=subprocess.DEVNULL
            )
            open("pid", "w").write(str(sleeper.pid))
            print("a complete line", flush=True)
            """,
            timeout=10.0,
            grace=GRACE,
        )
        pid = int((root / "pid").read_text())
        reap(pid)
        try:
            assert result.failure == "pipe_held_open"
            assert result.exit_code == 0
            assert time.monotonic() - started < GRACE + MARGIN
            assert text_of(result) == "a complete line\n"
        finally:
            os.kill(pid, signal.SIGKILL)

    def test_large_output_on_both_streams_does_not_block_the_child(self, tmp_path: Path) -> None:
        root = make_root(tmp_path)
        started = time.monotonic()
        result = run_script(
            root,
            """\
            import sys
            sys.stderr.write("e" * 300_000)
            sys.stderr.flush()
            sys.stdout.write("o" * 300_000)
            sys.stdout.flush()
            """,
            timeout=10.0,
        )
        assert result.failure is None
        assert result.exit_code == 0
        assert len(result.stderr) == 300_000
        assert len(result.stdout) == 300_000
        assert time.monotonic() - started < 10.0

    @pytest.mark.parametrize("order", ["stdout", "stderr", "stderr_then_stdout"])
    def test_oversized_output_fails_the_step(
        self, tmp_path: Path, reap: Callable[[int], None], order: str
    ) -> None:
        root = make_root(tmp_path)
        head = ""
        if order == "stderr_then_stdout":
            head = 'import sys\nsys.stderr.write("early\\n")\nsys.stderr.flush()\n'
        stream = "stderr" if order == "stderr" else "stdout"
        body = (
            "import os\nopen('pid', 'w').write(str(os.getpid()))\n"
            + head
            + ENDLESS.format(stream=stream)
        )
        started = time.monotonic()
        result = run_script(root, body, timeout=10.0)
        pid = int((root / "pid").read_text())
        reap(pid)
        assert result.failure == "output_too_large"
        assert time.monotonic() - started < 5.0
        assert len(result.stdout) + len(result.stderr) == MIB
        assert _gone(pid)
        stored = execute.scrub_output(
            result.stdout, result.stderr, cut=result.cut, home="/nonexistent", limit=MIB
        )
        assert len(stored.encode()) <= MIB
        assert stored == redact_text(stored)


class TestScrub:
    def test_echoed_secret_is_not_stored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
    ) -> None:
        caplog.set_level(logging.DEBUG)
        root = make_root(tmp_path)
        result = run_script(
            root,
            f"""\
            import sys
            print("Authorization: Bearer {BEARER}")
            print("key {SK}", file=sys.stderr)
            print("aws {AKIA}")
            """,
        )
        assert result.failure is None
        stored = text_of(result)
        for secret in (BEARER, SK, AKIA):
            assert secret not in stored
        assert "[redacted]" in stored
        out, err = capsys.readouterr()
        for secret in (BEARER, SK, AKIA):
            assert secret not in caplog.text + out + err

    def test_home_path_is_rewritten(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        home = str(tmp_path / "h")
        text = execute.scrub_output(
            f"cfg {home}/.config/x and /home/alice/.cache and {home}other".encode(),
            b"",
            cut=False,
            home=home,
        )
        assert text == "cfg ~/.config/x and /operator/.cache and ~other"
        # The default home is the process's own.
        monkeypatch.setenv("HOME", home)
        root = make_root(tmp_path)
        result = run_script(root, 'import os\nprint(os.path.expanduser("~") + "/x")\n')
        assert execute.scrub_output(result.stdout, result.stderr, cut=False) == "~/x\n"
        # A home of "/" or empty rewrites nothing.
        for odd in ("", "/"):
            assert execute.scrub_output(b"a /b c", b"", cut=False, home=odd) == "a /b c"

    def test_stored_output_is_stable_under_redaction(self) -> None:
        raw = (
            f"Bearer {BEARER}\nkey {SK}\ntoken=hunter2hunter2\n{AKIA}\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj\n-----END RSA PRIVATE KEY-----\n"
            "/home/bob/x ~/y https://u:p@example.com/z\n"
        )
        stored = execute.scrub_output(raw.encode(), raw.encode(), cut=False, home="/home/bob")
        assert stored == redact_text(stored)
        assert execute.scrub_output(stored.encode(), b"", cut=False, home="/home/bob") == stored
        assert "/home/" not in stored
        assert "hunter2" not in stored

    def test_expected_text_is_judged_after_scrubbing(self) -> None:
        raw = f"all good\nAuthorization: Bearer {BEARER}\nin /home/alice/repo\n"
        stored = execute.scrub_output(raw.encode(), b"", cut=False, home="/home/alice")

        def judge(expect: str, marker: str = "all good", code: int = 0) -> str | None:
            return execute.judge(
                exit_code=0, failure=None, text=stored, expect=expect,
                expect_exit_code=code, real_state_marker=marker,
            )  # fmt: skip

        assert judge("in ~/repo") is None
        assert judge("Bearer [redacted]") is None
        # What only the unscrubbed text holds is not there to be found.
        assert judge(BEARER) == "expect_missing"
        assert judge("in /home/alice/repo") == "expect_missing"
        assert judge("all good", marker=BEARER) == "marker_missing"

    def test_judge_names_the_check_that_rejected_the_run(self) -> None:
        def judge(**kwargs: object) -> str | None:
            base: dict[str, object] = {
                "exit_code": 0, "failure": None, "text": "ok marker", "expect": "ok",
                "expect_exit_code": 0, "real_state_marker": "marker",
            }  # fmt: skip
            base.update(kwargs)
            return execute.judge(**base)  # type: ignore[arg-type]

        assert judge() is None
        assert judge(exit_code=1) == "exit_code_mismatch"
        assert judge(exit_code=1, expect_exit_code=1) is None
        assert judge(text="marker only") == "expect_missing"
        assert judge(text="ok only") == "marker_missing"
        for failure in ("timeout", "output_too_large", "pipe_held_open", "spawn_error"):
            assert judge(failure=failure, exit_code=None) == failure
        # A step that died of the cap or its timeout has no exit code to compare.
        assert judge(exit_code=None) == "exit_code_mismatch"

    def test_stderr_follows_a_separator_line(self) -> None:
        both = execute.scrub_output(b"out\n", b"err\n", cut=False, home="/h")
        assert both == "out\n--- stderr ---\nerr\n"
        assert execute.scrub_output(b"out", b"err", cut=False, home="/h").startswith("out\n---")
        assert execute.scrub_output(b"out\n", b"", cut=False, home="/h") == "out\n"
        assert execute.scrub_output(b"", b"err\n", cut=False, home="/h") == "--- stderr ---\nerr\n"


CREDENTIALS = {
    "akia": ("", AKIA),
    "oma_live": ("", OMA),
    "sk": ("", SK),
    "bearer": ("Bearer ", BEARER),
}


def _fragments(secret: str, text: str) -> list[str]:
    return [secret[i : i + 6] for i in range(len(secret) - 5) if secret[i : i + 6] in text]


class TestCutOutput:
    @pytest.mark.parametrize("label", sorted(CREDENTIALS))
    def test_credential_cut_at_every_offset_leaves_no_fragment(self, label: str) -> None:
        prefix, secret = CREDENTIALS[label]
        line = prefix + secret
        control_left_a_fragment = False
        for end in range(1, len(line) + 1):
            raw = b"first line\n" + line[:end].encode()
            stored = execute.scrub_output(raw, b"", cut=True, home="/nonexistent")
            assert not _fragments(secret, stored), (label, end, stored)
            assert stored == "first line\n"
            if _fragments(secret, redact_text(raw.decode())):
                control_left_a_fragment = True
        # redact_text alone leaves a fragment at some of the same cuts.
        assert control_left_a_fragment

    @pytest.mark.parametrize("label", ["akia", "oma_live"])
    def test_credential_cut_by_the_cap_leaves_no_fragment(
        self, tmp_path: Path, reap: Callable[[int], None], label: str
    ) -> None:
        _, secret = CREDENTIALS[label]
        root = make_root(tmp_path)
        first = "line one\n"
        result = run_script(
            root,
            f"""\
            import os, sys, time
            open("pid", "w").write(str(os.getpid()))
            sys.stdout.write({first!r} + {secret!r} + "\\n")
            sys.stdout.flush()
            time.sleep(30)
            """,
            timeout=10.0,
            cap=len(first) + 10,
        )
        reap(int((root / "pid").read_text()))
        assert result.failure == "output_too_large"
        # The cap really did fall inside the key: the raw bytes hold a fragment of it.
        assert _fragments(secret, result.stdout.decode())
        stored = text_of(result)
        assert not _fragments(secret, stored)
        assert stored == first

    @pytest.mark.parametrize("label", ["akia", "oma_live"])
    def test_credential_cut_by_the_timeout_leaves_no_fragment(
        self, tmp_path: Path, reap: Callable[[int], None], label: str
    ) -> None:
        _, secret = CREDENTIALS[label]
        root = make_root(tmp_path)
        result = run_script(
            root,
            f"""\
            import os, sys, time
            open("pid", "w").write(str(os.getpid()))
            sys.stdout.write("line one\\n" + {secret[:12]!r})
            sys.stdout.flush()
            time.sleep(30)
            """,
            timeout=1.0,
        )
        reap(int((root / "pid").read_text()))
        assert result.failure == "timeout"
        assert _fragments(secret, result.stdout.decode())
        stored = text_of(result)
        assert not _fragments(secret, stored)
        assert stored == "line one\n"

    def test_cut_stream_without_a_newline_stores_only_the_marker(self) -> None:
        assert redact_text(execute.CUT_MARKER) == execute.CUT_MARKER
        stored = execute.scrub_output(b"AKIAQWERTYUI", b"", cut=True, home="/h")
        assert stored == execute.CUT_MARKER
        # Per stream: stdout keeps its complete lines, stderr (no newline) becomes the marker.
        both = execute.scrub_output(b"fine\ntail", b"AKIAQWERTYUI", cut=True, home="/h")
        assert both == f"fine\n--- stderr ---\n{execute.CUT_MARKER}"
        # An empty stream stays empty.
        assert execute.scrub_output(b"", b"", cut=True, home="/h") == ""

    def test_complete_lines_of_a_cut_stream_are_scrubbed_like_any_output(self) -> None:
        raw = (
            f"Authorization: Bearer {BEARER}\nkey {SK}\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKjWxyz\n"
        )
        stored = execute.scrub_output(raw.encode() + b"partial", b"", cut=True, home="/h")
        assert stored == execute.scrub_output(raw.encode(), b"", cut=False, home="/h")
        assert BEARER not in stored
        assert SK not in stored
        assert "MIIBOg" not in stored
        assert "-----BEGIN RSA PRIVATE KEY-----" in stored
        assert "partial" not in stored

    def test_output_that_ended_with_the_child_keeps_its_last_line(self, tmp_path: Path) -> None:
        stored = execute.scrub_output(b"first\nlast without newline", b"", cut=False, home="/h")
        assert stored == "first\nlast without newline"
        root = make_root(tmp_path)
        result = run_script(root, 'import sys\nsys.stdout.write("a\\nb")\n')
        assert result.failure is None
        assert text_of(result) == "a\nb"
        assert not result.cut

    def test_stored_text_is_trimmed_to_the_limit_at_a_line_boundary(self) -> None:
        raw = (b"x" * 99 + b"\n") * 10
        stored = execute.scrub_output(raw, b"y\n", cut=True, home="/h", limit=500)
        assert len(stored.encode()) <= 500
        assert stored.endswith("\n")
        assert stored == (("x" * 99 + "\n") * 5)
        unlimited = execute.scrub_output(raw, b"y\n", cut=True, home="/h")
        assert len(unlimited.encode()) > 500
        # A limit inside the first line leaves nothing to keep.
        assert execute.scrub_output(b"x" * 50 + b"\n", b"", cut=True, home="/h", limit=10) == ""


class TestOneScrubFunction:
    @pytest.mark.parametrize(
        "text",
        ["ready in /home/alice/x", "at /srv/h/state", "x/home/y", "key AKIAABCDEFGHIJKLMNOP"],
    )
    def test_stored_output_is_made_with_scrub_text(self, text: str) -> None:
        stored = execute.scrub_output(text.encode(), b"", cut=False, home="/srv/h")
        assert stored == execute.scrub_text(text, "/srv/h")

    def test_scrub_text_defaults_to_the_current_home(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", "/srv/operator-home")
        assert execute.scrub_text("in /srv/operator-home/x") == "in ~/x"


class TestRunAdapter:
    """One adapter joins identity's injected ``run`` and ``execute.spawn`` (task 6.1 / 5.x seam)."""

    @staticmethod
    def _fake_spawn(
        calls: list[tuple[str, list[str], Path, float]], result: execute.SpawnResult
    ) -> Callable[..., execute.SpawnResult]:
        def fake(
            kind: str, argv: list[str], *, root: Path, timeout: float, **_: object
        ) -> execute.SpawnResult:
            calls.append((kind, list(argv), Path(root), timeout))
            return result

        return fake

    @pytest.mark.parametrize(
        ("kind", "argv", "passed"),
        [
            ("git", ("git", "--no-optional-locks", "status"), ["--no-optional-locks", "status"]),
            ("gh_pr_view", ("gh", "pr", "view", "7", "--json", "state"), ["7", "--json", "state"]),
            ("gh_api", ("gh", "api", "--paginate", "x"), ["--paginate", "x"]),
            ("verdict", ("doctor", "--json"), ["doctor", "--json"]),
        ],
    )
    def test_program_words_are_left_to_spawn(
        self, tmp_path: Path, kind: str, argv: tuple[str, ...], passed: list[str]
    ) -> None:
        calls: list[tuple[str, list[str], Path, float]] = []
        result = execute.SpawnResult(("x",), 0, None, b"out\n", b"", False)
        run = execute.make_run(tmp_path, spawn=self._fake_spawn(calls, result))
        done = run(kind, argv, cwd=tmp_path, timeout=30)
        assert calls == [(kind, passed, tmp_path, 30)]
        assert (done.exit_code, done.stdout, done.timed_out) == (0, "out\n", False)

    def test_wrong_program_words_are_refused_before_a_spawn(self, tmp_path: Path) -> None:
        calls: list[tuple[str, list[str], Path, float]] = []
        result = execute.SpawnResult(("x",), 0, None, b"", b"", False)
        run = execute.make_run(tmp_path, spawn=self._fake_spawn(calls, result))
        with pytest.raises(ValueError, match="gh_api"):
            run("gh_api", ("gh", "pr", "checks", "1"), cwd=tmp_path, timeout=5)
        with pytest.raises(ValueError, match="kind"):
            run("curl", ("curl", "x"), cwd=tmp_path, timeout=5)
        assert calls == []

    def test_timeout_and_spawn_failure_are_reported_not_raised(self, tmp_path: Path) -> None:
        calls: list[tuple[str, list[str], Path, float]] = []
        timed = execute.SpawnResult(("x",), None, execute.TIMEOUT, b"", b"", True)
        run = execute.make_run(tmp_path, spawn=self._fake_spawn(calls, timed))
        done = run("gh_api", ("gh", "api", "x"), cwd=tmp_path, timeout=5)
        assert done.timed_out is True
        broken = execute.SpawnResult(("x",), None, execute.SPAWN_ERROR, b"", b"", False, "OSError")
        run = execute.make_run(tmp_path, spawn=self._fake_spawn(calls, broken))
        with pytest.raises(OSError, match="OSError"):
            run("gh_api", ("gh", "api", "x"), cwd=tmp_path, timeout=5)

    def test_production_adapter_runs_the_real_spawn(self, tmp_path: Path) -> None:
        run = execute.make_run(tmp_path)
        done = run("git", ("git", "--version"), cwd=tmp_path, timeout=20)
        assert done.exit_code == 0 and done.stdout.startswith("git version")


class TestCaptureFailuresAreFailures:
    """A cut or unfinished capture is a failed step whatever the direct child's exit code."""

    PARTIAL = "token=" + SK[:-6]  # a credential cut mid-key: redaction by shape would miss it

    @pytest.mark.parametrize("failure", ["timeout", "output_too_large", "pipe_held_open"])
    def test_make_run_cuts_the_stream_and_reports_failure(
        self, tmp_path: Path, failure: str
    ) -> None:
        raw = f"first\nsecond\n{self.PARTIAL}".encode()
        result = execute.SpawnResult(("x",), 0, failure, raw, b"", True)
        run = execute.make_run(tmp_path, spawn=lambda *a, **k: result)
        done = run("gh_api", ("gh", "api", "x"), cwd=tmp_path, timeout=5)
        assert done.exit_code != 0
        assert done.stdout == "first\nsecond\n"
        assert done.timed_out is (failure == "timeout")

    def test_a_pipe_held_open_with_exit_zero_is_not_a_pass(self, tmp_path: Path) -> None:
        from verdict.closeout import onmain

        protection = json.dumps({"checks": [{"context": "ci-ok", "app_id": None}]}) + "\n"
        result = execute.SpawnResult(("x",), 0, "pipe_held_open", protection.encode(), b"", True)
        run = execute.make_run(tmp_path, spawn=lambda *a, **k: result)
        done = onmain.run_on_main(run, root=tmp_path, merge_sha="a" * 40)
        assert done.outcome == onmain.UNKNOWN

    def test_a_merge_lookup_that_held_its_pipe_open_is_not_a_merge(self, tmp_path: Path) -> None:
        from verdict.closeout import identity

        body = json.dumps({"state": "MERGED", "mergeCommit": {"oid": "b" * 40}}) + "\n"
        result = execute.SpawnResult(("x",), 0, "pipe_held_open", body.encode(), b"", True)
        run = execute.make_run(tmp_path, spawn=lambda *a, **k: result)
        found = identity.lookup_merge(7, run, cwd=tmp_path)
        assert isinstance(found, identity.Skip)

    def test_the_draft_check_adapter_rejects_a_held_pipe_with_exit_zero(
        self, tmp_path: Path
    ) -> None:
        from verdict.closeout import draft

        result = execute.SpawnResult(("x",), 0, "pipe_held_open", b"ok\n", b"", True, "held")
        check = draft.spawn_checker(lambda *a, **k: result, tmp_path, 5)
        done = check(["--draft", "x"])
        assert done.exit_code is None
        assert "pipe_held_open" in done.text

    @pytest.mark.parametrize("failure", ["timeout", "output_too_large"])
    def test_the_draft_check_text_is_cut_and_scrubbed(self, tmp_path: Path, failure: str) -> None:
        from verdict.closeout import draft

        raw = f"fine\n{self.PARTIAL}".encode()
        result = execute.SpawnResult(("x",), None, failure, raw, raw, True)
        check = draft.spawn_checker(lambda *a, **k: result, tmp_path, 5)
        assert self.PARTIAL not in check(["--draft", "x"]).text


class TestRepositoryRedirection:
    """Variables that move git or gh to another repository never reach a child."""

    GIT_REDIRECTS = (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GH_REPO",
        "GH_HOST",
    )

    def test_child_environment_drops_every_redirection(self) -> None:
        base = {name: "x" for name in self.GIT_REDIRECTS} | {"KEEP": "1"}
        assert execute.child_environment(base) == {"KEEP": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    @staticmethod
    def _repo(path: Path) -> str:
        path.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        for args in (
            ["init", "-q"],
            [
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@e.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                path.name,
            ],
        ):
            subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()

    def test_a_decoy_repository_cannot_answer_for_the_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = self._repo(tmp_path / "real")
        decoy = self._repo(tmp_path / "decoy")
        assert real != decoy
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy" / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "decoy"))
        monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "decoy" / ".git" / "index"))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        result = execute.spawn("git", ["rev-parse", "HEAD"], root=tmp_path / "real", timeout=20)
        assert result.failure is None, result.stderr
        assert result.stdout.decode().strip() == real

    def test_gh_runs_without_repository_or_host_overrides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(
            f"#!{sys.executable}\nimport json, os\n"
            "print(json.dumps({k: os.environ.get(k) for k in ('GH_REPO', 'GH_HOST')}))\n"
        )
        gh.chmod(0o755)
        root = tmp_path / "root"
        root.mkdir()
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        monkeypatch.setenv("GH_REPO", "decoy/decoy")
        monkeypatch.setenv("GH_HOST", "decoy.example.invalid")
        result = execute.spawn("gh_pr_view", ["7"], root=root, timeout=20)
        assert json.loads(result.stdout) == {"GH_REPO": None, "GH_HOST": None}


class TestEveryPathOccurrenceIsRewritten:
    """D6: every occurrence of ``$HOME`` and of ``/home/<name>``, however it is embedded."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("foo/home/alice/x", "foo/operator/x"),
            ("a:/home/alice/x:/home/bob/y", "a:/operator/x:/operator/y"),
            ("xx/srv/h/y and /srv/h", "xx~/y and ~"),
            ("file=/home/alice.b/c", "file=/operator/c"),
        ],
    )
    def test_embedded_paths_are_rewritten(self, raw: str, expected: str) -> None:
        assert execute.scrub_text(raw, "/srv/h") == expected

    def test_rewritten_text_is_stable(self) -> None:
        once = execute.scrub_text("foo/home/alice/x /srv/h/y", "/srv/h")
        assert execute.scrub_text(once, "/srv/h") == once
        assert "/home/" not in once
