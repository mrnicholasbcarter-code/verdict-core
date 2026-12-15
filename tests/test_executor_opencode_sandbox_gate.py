"""Executor gate for VERDICT_WORKER_SANDBOX: unknown modes and a missing bwrap fail the spawn closed,
and the default (off) still runs the worker unwrapped."""

from __future__ import annotations

import asyncio
import os
import pwd
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.test_executor_opencode_sandbox import _linked_worktree
from tests.test_opencode_executor import (  # noqa: F401  (autouse pre-dispatch stubs)
    _serve_ready,
    captured,
    make_fake_opencode,
    run_executor,
)
from verdict.orchestration import worker_sandbox
from verdict.orchestration.executor_opencode import OpenCodeExecutor


def _fake(tmp_path: Path) -> str:
    payload = captured("v2_3_2_success.jsonl")
    return make_fake_opencode(tmp_path, f"sys.stdout.write({payload!r})\nsys.exit(0)\n")


def _cwd(tmp_path: Path) -> Path:
    cwd = tmp_path / "work"
    cwd.mkdir()
    return cwd


def _capture_spawn(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the argv the executor spawns, then fail the spawn so nothing real runs."""
    seen: list[list[str]] = []

    async def fake_exec(*argv: str, **_kw: object) -> object:
        seen.append(list(argv))
        raise OSError("spawn blocked by test")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return seen


def test_default_off_spawns_the_worker_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VERDICT_WORKER_SANDBOX", raising=False)
    seen = _capture_spawn(monkeypatch)
    run_executor(OpenCodeExecutor(opencode_bin=_fake(tmp_path)), "task", _cwd(tmp_path))
    assert seen, "executor never reached the spawn"
    assert Path(seen[0][0]).name != "bwrap"


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")
def test_required_with_bwrap_spawns_inside_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_WORKER_SANDBOX", "required")
    seen = _capture_spawn(monkeypatch)
    base = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "verdict-sandbox-tests"
    base.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(dir=base))
    try:
        wt = _linked_worktree(root)
        run_executor(OpenCodeExecutor(opencode_bin=_fake(tmp_path)), "task", wt)
        assert seen, "executor never reached the spawn"
        argv = seen[0]
        assert argv[0] == "bwrap"
        assert "--ro-bind" in argv and "--unshare-pid" in argv and "--die-with-parent" in argv
        assert argv[argv.index("--chdir") + 1] == str(wt)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize("raw", ["require", "Required", "on", "1"])
def test_an_unknown_mode_fails_the_spawn_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("VERDICT_WORKER_SANDBOX", raw)
    terminal = run_executor(OpenCodeExecutor(opencode_bin=_fake(tmp_path)), "task", _cwd(tmp_path))
    assert terminal.ok is False  # type: ignore[attr-defined]
    assert "spawn_failed" in str(terminal.error), terminal  # type: ignore[attr-defined]
    assert "VERDICT_WORKER_SANDBOX" in str(terminal.error)  # type: ignore[attr-defined]


def test_required_without_bwrap_fails_the_spawn_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_WORKER_SANDBOX", "required")
    monkeypatch.setattr(worker_sandbox.shutil, "which", lambda _n: None)
    terminal = run_executor(OpenCodeExecutor(opencode_bin=_fake(tmp_path)), "task", _cwd(tmp_path))
    assert terminal.ok is False  # type: ignore[attr-defined]
    assert "bwrap" in str(terminal.error), terminal  # type: ignore[attr-defined]
