"""Closeout's one spawn function, its scrub and its judge (D4, D6).

Every process closeout starts goes through :func:`spawn`: a kind plus an argument
list (never a string), ``shell=False``, a new session, stdin from ``/dev/null``,
a timeout, and a SIGKILL of the whole process group on every exit, a normal one
included. Both pipes are drained concurrently into buffers capped at ``cap`` bytes
in total; passing the cap kills the group (``output_too_large``). Once the child
has exited the pipes are read for at most ``grace`` seconds more; a pipe still open
after that (a descendant outside the group holds it) fails the step with
``pipe_held_open``.

What the step recorded is then made storable by :func:`scrub_output`: when the cap,
the timeout or ``pipe_held_open`` ended the step, each stream is cut back to its
last newline *before* decoding (``redact_text`` matches by shape and length, so a
credential cut mid-key would survive it), then ``redact_text``, ``$HOME`` to ``~``
and ``/home/<name>`` to ``/operator``. :func:`judge` decides pass or fail on that
scrubbed text. Linux process semantics (``waitid`` with ``WNOWAIT``) are assumed.
"""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from verdict.closeout.allowlist import RefusalError
from verdict.closeout.identity import Completed, Run
from verdict.security import redact_text

#: Production values (D4, D6); both are parameters of :func:`spawn`.
OUTPUT_CAP_BYTES = 1024 * 1024
GRACE_SECONDS = 2.0

#: What a stream with output but no complete line is stored as. It must equal its own
#: redaction (a test pins that) and is added after scrubbing, never scrubbed itself.
CUT_MARKER = "[output cut: no complete line kept]"
STDERR_SEPARATOR = "--- stderr ---"

#: Failure names a spawn can end with; the judge passes them through as the reason.
TIMEOUT = "timeout"
OUTPUT_TOO_LARGE = "output_too_large"
PIPE_HELD_OPEN = "pipe_held_open"
SPAWN_ERROR = "spawn_error"
_CUT_FAILURES = frozenset({TIMEOUT, OUTPUT_TOO_LARGE, PIPE_HELD_OPEN})

#: The five process kinds (D4) and the fixed words each puts in front of its arguments.
KINDS: tuple[str, ...] = ("git", "gh_pr_view", "gh_api", "verdict", "check_dod")
_PROGRAM_PREFIX: dict[str, tuple[str, ...]] = {
    "git": ("git",),
    "gh_pr_view": ("gh", "pr", "view"),
    "gh_api": ("gh", "api"),
}

_STRIPPED_ENVIRONMENT = (
    "VERDICT_LIVE_SMOKE",
    "VERDICT_PREPUSH_SKIP",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSAFEPATH",
    # Repository redirection: these would move git or gh from installed main to another repository.
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_GRAFT_FILE",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GH_REPO",
    "GH_HOST",
)
#: Numbered ``GIT_CONFIG_KEY_<n>`` / ``GIT_CONFIG_VALUE_<n>`` pairs inject config the same way.
_STRIPPED_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
_POLL_SECONDS = 0.02
_READ_CHUNK = 64 * 1024


@dataclass(frozen=True)
class SpawnResult:
    """What one spawn left behind.

    ``exit_code`` is the child's own, ``None`` when the step ended before it exited
    (timeout, cap, a program that did not start). ``failure`` names the first cause
    that ended the step, or is ``None`` for a child that exited with its pipes closed.
    ``cut`` says the streams end where the step was cut, not where the child ended.
    """

    command: tuple[str, ...]
    exit_code: int | None
    failure: str | None
    stdout: bytes
    stderr: bytes
    cut: bool
    detail: str = ""


def child_environment(base: Mapping[str, str]) -> dict[str, str]:
    """Closeout's environment minus the consent, import-path and repository-redirection variables (D4)."""
    env = {
        k: v
        for k, v in base.items()
        if k not in _STRIPPED_ENVIRONMENT and not k.startswith(_STRIPPED_PREFIXES)
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


VENV_UNUSABLE = "venv_unusable"
PACKAGE_NOT_IN_INSTALLED_MAIN = "package_not_in_installed_main"


class InstalledRootRefusalError(RefusalError):
    """A refusal of the installed root that names its machine-readable skip ``reason``."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def check_installed_main(root: Path) -> str:
    """Check the virtualenv and package of ``root``; return the interpreter as written.

    ``.venv`` must resolve inside the root and hold a regular ``pyvenv.cfg``;
    ``bin/python`` must exist and be executable (its target may lie anywhere, and the
    path is returned unresolved so Python finds ``pyvenv.cfg`` beside it);
    ``verdict/__main__.py`` must be a regular file inside the root.
    """
    venv = root / ".venv"
    python = venv / "bin" / "python"
    config = venv / "pyvenv.cfg"
    main = root / "verdict" / "__main__.py"
    if not venv.is_dir() or not _inside(venv, root):
        raise InstalledRootRefusalError(
            VENV_UNUSABLE, "refused: .venv is missing or resolves outside the installed root"
        )
    if not config.is_file() or config.is_symlink():
        raise InstalledRootRefusalError(
            VENV_UNUSABLE, "refused: .venv/pyvenv.cfg is not a regular file"
        )
    if not python.is_file() or not os.access(python, os.X_OK):
        raise InstalledRootRefusalError(
            VENV_UNUSABLE, "refused: .venv/bin/python is missing or not executable"
        )
    if not main.is_file() or not _inside(main, root):
        raise InstalledRootRefusalError(
            PACKAGE_NOT_IN_INSTALLED_MAIN,
            "refused: verdict/__main__.py is not a regular file inside the root",
        )
    return str(python)


def _build_command(kind: str, argv: Sequence[str], root: Path) -> tuple[str, ...]:
    if kind == "verdict":
        return (check_installed_main(root), "-m", "verdict", *argv)
    if kind == "check_dod":
        return (check_installed_main(root), str(root / "scripts" / "check_dod.py"), *argv)
    return (*_PROGRAM_PREFIX[kind], *argv)


def _kill_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _has_exited(pid: int) -> bool:
    """True once the child has exited; it stays a zombie, so its pid (the group id) is held."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _capture(
    proc: subprocess.Popen[bytes], *, timeout: float, grace: float, cap: int
) -> tuple[bytes, bytes, str | None, bool]:
    """Drain both pipes until the step ends; return stdout, stderr, failure, exit seen."""
    assert proc.stdout is not None
    assert proc.stderr is not None
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    buffers = {out_fd: bytearray(), err_fd: bytearray()}
    selector = selectors.DefaultSelector()
    for fd in buffers:
        os.set_blocking(fd, False)
        selector.register(fd, selectors.EVENT_READ)
    pgid = proc.pid
    deadline = time.monotonic() + timeout
    drain_deadline: float | None = None
    failure: str | None = None
    exit_seen = False
    total = 0
    try:
        while True:
            now = time.monotonic()
            if drain_deadline is None:
                if _has_exited(pgid):
                    exit_seen = True
                    _kill_group(pgid)
                    drain_deadline = now + grace
                elif now >= deadline:
                    failure = TIMEOUT
                    _kill_group(pgid)
                    drain_deadline = now + grace
            if drain_deadline is not None:
                if not selector.get_map():
                    break
                if now >= drain_deadline:
                    failure = failure or PIPE_HELD_OPEN
                    break
            limit = deadline if drain_deadline is None else drain_deadline
            wait = max(0.0, min(limit - now, _POLL_SECONDS))
            if not selector.get_map():
                time.sleep(wait)
                continue
            over = False
            for key, _ in selector.select(wait):
                fd = key.fd
                try:
                    chunk = os.read(fd, min(_READ_CHUNK, cap - total + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(fd)
                    continue
                buffers[fd] += chunk
                total += len(chunk)
                if total > cap:
                    del buffers[fd][cap - total :]
                    total = cap
                    failure = failure or OUTPUT_TOO_LARGE
                    over = True
                    break
            if over:
                break
    finally:
        _kill_group(pgid)
        selector.close()
    return bytes(buffers[out_fd]), bytes(buffers[err_fd]), failure, exit_seen


def spawn(
    kind: str,
    argv: Sequence[str],
    *,
    root: Path | str,
    timeout: float,
    grace: float = GRACE_SECONDS,
    cap: int = OUTPUT_CAP_BYTES,
    environ: Mapping[str, str] | None = None,
) -> SpawnResult:
    """Run one child of ``kind`` with ``argv`` in ``root`` and return what it left.

    ``verdict`` and ``check_dod`` run under ``<root>/.venv/bin/python`` once the
    virtualenv and package checks pass (:class:`RefusalError` otherwise, nothing
    spawned). A program that cannot start is a ``spawn_error`` result.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown process kind: {kind!r}")
    if isinstance(argv, (str, bytes)) or not all(isinstance(a, str) for a in argv):
        raise TypeError("argv must be a list of strings")
    root = Path(root)
    command = _build_command(kind, list(argv), root)
    env = child_environment(os.environ if environ is None else environ)
    try:
        proc = subprocess.Popen(
            command,
            shell=False,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as error:
        return SpawnResult(command, None, SPAWN_ERROR, b"", b"", False, type(error).__name__)
    try:
        stdout, stderr, failure, exit_seen = _capture(proc, timeout=timeout, grace=grace, cap=cap)
    finally:
        _kill_group(proc.pid)
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    return SpawnResult(
        command=command,
        exit_code=proc.returncode if exit_seen else None,
        failure=failure,
        stdout=stdout,
        stderr=stderr,
        cut=failure in _CUT_FAILURES,
    )


def _rewrite_paths(text: str, home: str) -> str:
    """Every occurrence of ``home`` becomes ``~``, then every ``/home/<name>`` becomes ``/operator``.

    No word boundary is honoured: a path glued to other text is still a path. The wheel test
    rejects any literal home path in shipped files, so this docstring gives no example name.
    """
    home = home.rstrip("/")
    if home:
        text = text.replace(home, "~")
    return re.sub(r"/home/[\w.-]+", "/operator", text)


def scrub_text(text: str, home: str | None = None) -> str:
    """The D6 scrub, the only one: ``redact_text``, ``$HOME`` to ``~``, ``/home/<name>`` to ``/operator``.

    The run-time judge and the declaration loader's refusal both call this function, so
    what a declaration may expect is exactly what a stored output can still contain.
    """
    if home is None:
        home = os.environ.get("HOME") or str(Path.home())
    return _rewrite_paths(redact_text(text), home)


def _stream_text(data: bytes, *, cut: bool, home: str) -> str:
    if cut:
        end = data.rfind(b"\n")
        if end < 0:
            return CUT_MARKER if data else ""
        data = data[: end + 1]
    return scrub_text(data.decode("utf-8", errors="replace"), home)


def scrub_output(
    stdout: bytes,
    stderr: bytes,
    *,
    cut: bool,
    home: str | None = None,
    limit: int = OUTPUT_CAP_BYTES,
) -> str:
    """The text closeout stores and hashes for one step (D6).

    ``cut`` is :attr:`SpawnResult.cut`: each stream is cut back to its last newline in
    bytes, a non-empty stream without one becomes :data:`CUT_MARKER`, and a stream that
    ended with the child is kept whole. Stderr follows a ``--- stderr ---`` line when
    non-empty. The result is at most ``limit`` bytes (the separator and path rewrites can
    add some), trimmed back to a line boundary. Only this text is stored; the raw bytes are
    never logged.
    """
    if home is None:
        home = os.environ.get("HOME") or str(Path.home())
    out = _stream_text(stdout, cut=cut, home=home)
    err = _stream_text(stderr, cut=cut, home=home)
    if err:
        if out and not out.endswith("\n"):
            out += "\n"
        out = f"{out}{STDERR_SEPARATOR}\n{err}"
    encoded = out.encode("utf-8")
    if len(encoded) <= limit:
        return out
    end = encoded[:limit].rfind(b"\n")
    return encoded[: end + 1].decode("utf-8", errors="ignore")


def judge(
    *,
    exit_code: int | None,
    failure: str | None,
    text: str,
    expect: str,
    expect_exit_code: int,
    real_state_marker: str,
) -> str | None:
    """Return the reason the run failed (naming the check that rejected it), or ``None``.

    ``text`` is the scrubbed output, so ``expect`` and the marker are found only if the
    scrub left them.
    """
    if failure is not None:
        return failure
    if exit_code != expect_exit_code:
        return "exit_code_mismatch"
    if expect not in text:
        return "expect_missing"
    if real_state_marker not in text:
        return "marker_missing"
    return None


def make_run(
    root: Path | str,
    *,
    spawn: Callable[..., SpawnResult] | None = None,
    cap: int = OUTPUT_CAP_BYTES,
) -> Run:
    """The one adapter between identity's injected ``run`` and :func:`spawn`.

    Production passes nothing and gets the real :func:`spawn`; a test passes a fake spawn
    (or uses the ``FakeRun`` fixture in place of the adapter's result). Callers of ``run``
    give the full program words (``("gh", "pr", "view", "7", ...)``); the adapter checks
    they are the ones ``kind`` allows and hands :func:`spawn` the rest, so what runs is
    exactly the allowlisted prefix plus the caller's arguments and nothing else.
    A step that did not exit or whose capture failed (timeout, cap, pipe held open) comes back as
    a failure (exit code -1 unless the child exited non-zero) with its stream cut at a line;
    a program that did not start raises ``OSError`` for the caller's own handling.
    """
    do_spawn = spawn if spawn is not None else globals()["spawn"]

    def run(kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        rest = list(argv)
        prefix = _PROGRAM_PREFIX.get(kind)
        if prefix is not None:
            if tuple(rest[: len(prefix)]) != prefix:
                raise ValueError(f"{kind} argv must start with {' '.join(prefix)}: {rest[:3]!r}")
            rest = rest[len(prefix) :]
        result = do_spawn(kind, rest, root=cwd, timeout=timeout, cap=cap)
        if result.failure == SPAWN_ERROR:
            raise OSError(result.detail or "spawn_error")
        # Any capture failure is a failure, whatever the direct child's own exit code: a
        # partial answer must not read as a complete one. A cut stream keeps whole lines only.
        exit_code = result.exit_code
        if exit_code is None or (result.failure is not None and exit_code == 0):
            exit_code = -1
        stdout = result.stdout
        if result.cut:
            stdout = stdout[: stdout.rfind(b"\n") + 1]
        return Completed(
            exit_code=exit_code,
            stdout=stdout.decode("utf-8", errors="replace"),
            timed_out=result.failure == TIMEOUT,
        )

    return run
