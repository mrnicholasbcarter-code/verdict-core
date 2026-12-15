from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verdict.orchestration.worker_sandbox import SandboxUnavailableError, wrap_argv


def test_wrap_argv_binds_only_worktree_and_attempt_dirs():
    """wrap_argv must bind the worktree and env XDG dirs, never the operator checkout."""
    worktree = Path("/tmp/sbx-worktree")
    writable = [Path("/tmp/sbx-config"), Path("/tmp/sbx-data"), Path("/tmp/sbx-state")]
    env = {
        "OPENCODE_CONFIG_DIR": str(Path("/tmp/sbx-config")),
        "XDG_DATA_HOME": str(Path("/tmp/sbx-data")),
        "XDG_STATE_HOME": str(Path("/tmp/sbx-state")),
    }

    # Make the directories exist so --bind is emitted
    for p in [worktree, *writable]:
        p.mkdir(parents=True, exist_ok=True)

    try:
        result = wrap_argv(
            ["opencode", "run", "--standalone"], worktree=worktree, writable=writable, env=env
        )

        # Read-only root mount always present
        assert "--ro-bind" in result
        assert result[result.index("--ro-bind") + 1] == "/"
        assert result[result.index("--ro-bind") + 2] == "/"

        # Worktree is bind-mounted read-write
        assert str(worktree) in result
        worktree_idx = result.index(str(worktree))
        assert result[worktree_idx - 1] == "--bind"

        # The operator checkout path must NOT be bound
        assert "/home/nick/dev/verdict-core" not in result
    finally:
        import shutil

        shutil.rmtree(str(worktree), ignore_errors=True)
        for p in writable:
            shutil.rmtree(str(p), ignore_errors=True)


def test_required_without_bwrap_fails_closed(monkeypatch):
    """VERDICT_WORKER_SANDBOX=required with bwrap missing must raise SandboxUnavailableError."""
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    os.environ["VERDICT_WORKER_SANDBOX"] = "required"

    try:
        with pytest.raises(SandboxUnavailableError):
            wrap_argv(["opencode", "run"], worktree=Path("/tmp/sbx-worktree"), writable=[], env={})
    finally:
        os.environ.pop("VERDICT_WORKER_SANDBOX", None)


def test_off_leaves_argv_unchanged():
    """VERDICT_WORKER_SANDBOX=off returns argv unchanged."""
    os.environ["VERDICT_WORKER_SANDBOX"] = "off"
    try:
        original = ["opencode", "run", "--standalone", "--auto"]
        result = wrap_argv(
            original,
            worktree=Path("/tmp/sbx-worktree"),
            writable=[Path("/tmp/sbx-config")],
            env={"OPENCODE_CONFIG_DIR": str(Path("/tmp/sbx-config"))},
        )
        # The bwrap spec plus original argv appended after "--"
        assert "--" in result
        dash_dash_idx = result.index("--")
        assert result[dash_dash_idx + 1 :] == original
    finally:
        os.environ.pop("VERDICT_WORKER_SANDBOX", None)


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")
def test_real_bwrap_denies_write_outside_worktree(tmp_path: Path):
    """With real bwrap, writes outside the worktree fail; writes inside succeed."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    # Try to write outside the worktree → must fail
    outside = "/home/nick/dev/verdict-core/PWNED_TEST"
    result = subprocess.run(
        wrap_argv(
            ["sh", "-c", f"touch {outside} 2>&1; echo $?"],
            worktree=worktree,
            writable=[worktree],
            env={},
        ),
        capture_output=True,
        text=True,
    )
    # Touch outside the worktree failed: exit code captured by echo $?
    exit_code_line = result.stdout.strip().splitlines()[-1]
    assert exit_code_line != "0", (
        f"expected touch outside worktree to fail, got exit code {exit_code_line}: "
        f"{result.stdout!r} {result.stderr!r}"
    )
    assert not Path(outside).exists(), f"{outside} should not exist after sandboxed touch"

    # Try to write inside the worktree → must succeed
    inside = worktree / "ALLOWED_TEST"
    result2 = subprocess.run(
        wrap_argv(
            ["sh", "-c", f"touch {inside} 2>&1; echo $?"],
            worktree=worktree,
            writable=[worktree],
            env={},
        ),
        capture_output=True,
        text=True,
    )
    assert result2.returncode == 0, (
        f"expected success, got {result2.returncode}: {result2.stdout!r} {result2.stderr!r}"
    )
    assert inside.exists(), f"{inside} should exist after sandboxed touch"
