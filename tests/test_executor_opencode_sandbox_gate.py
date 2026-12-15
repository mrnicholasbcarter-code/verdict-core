"""Executor gate for VERDICT_WORKER_SANDBOX: unknown modes and a missing bwrap fail the spawn closed,
and the default (off) still runs the worker unwrapped."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_default_off_runs_the_worker_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VERDICT_WORKER_SANDBOX", raising=False)
    terminal = run_executor(OpenCodeExecutor(opencode_bin=_fake(tmp_path)), "task", _cwd(tmp_path))
    assert terminal.ok is True, terminal  # type: ignore[attr-defined]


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
