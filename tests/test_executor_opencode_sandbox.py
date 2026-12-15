"""Worker sandbox: bwrap argv, fail-closed gating and real write/credential denial."""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from verdict.orchestration import worker_sandbox
from verdict.orchestration.worker_sandbox import SandboxUnavailableError, sandbox_mode, wrap_argv

needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")


@pytest.fixture
def base() -> Iterator[Path]:
    """A scratch dir outside /tmp: the sandbox masks /tmp, which would make denial vacuous."""
    root = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "verdict-sandbox-tests"
    root.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=root))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _linked_worktree(root: Path, name: str = "wt") -> Path:
    """A real linked git worktree of a throwaway repo, so wrap_argv's guards see a true layout."""
    repo = root / "repo"
    repo.mkdir(exist_ok=True)
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
        "PATH": os.environ["PATH"],
        "HOME": str(root),
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "i"], check=True, env=env
    )
    wt = root / name
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True, env=env)
    return wt


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)


@pytest.mark.parametrize("raw", ["require", "Required", "required ", "on", "1", ""])
def test_unknown_mode_raises_instead_of_failing_open(raw: str) -> None:
    with pytest.raises(SandboxUnavailableError):
        sandbox_mode({"VERDICT_WORKER_SANDBOX": raw})


def test_mode_defaults_to_off_and_accepts_required() -> None:
    assert sandbox_mode({}) == "off"
    assert sandbox_mode({"VERDICT_WORKER_SANDBOX": "required"}) == "required"


def test_missing_bwrap_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker_sandbox.shutil, "which", lambda _n: None)
    with pytest.raises(SandboxUnavailableError, match="bwrap"):
        wrap_argv(["true"], worktree=tmp_path, home=tmp_path)


@needs_bwrap
@pytest.mark.parametrize("bad", [Path("."), Path("relative/dir"), Path("/")])
def test_rejects_relative_and_root_paths(tmp_path: Path, bad: Path) -> None:
    with pytest.raises(SandboxUnavailableError):
        wrap_argv(["true"], worktree=tmp_path, writable=[bad], home=tmp_path)


@needs_bwrap
def test_refuses_a_full_checkout_as_the_writable_worktree(base: Path) -> None:
    (base / "full" / ".git").mkdir(parents=True)
    with pytest.raises(SandboxUnavailableError, match="linked git worktree"):
        wrap_argv(["true"], worktree=base / "full", home=base / "home")


@needs_bwrap
def test_refuses_a_writable_path_that_is_home_or_its_ancestor(base: Path) -> None:
    wt = _linked_worktree(base)
    home = base / "home"
    home.mkdir()
    for bad in (home, base, Path("/")):
        with pytest.raises(SandboxUnavailableError):
            wrap_argv(["true"], worktree=wt, writable=[bad], home=home)


@needs_bwrap
def test_refuses_a_path_that_overlaps_the_operator_checkout(base: Path) -> None:
    wt = _linked_worktree(base)
    home = base / "home"
    home.mkdir()
    with pytest.raises(SandboxUnavailableError, match="operator checkout"):
        wrap_argv(["true"], worktree=wt, writable=[base / "repo"], home=home)


@needs_bwrap
def test_git_metadata_is_read_only_inside(base: Path) -> None:
    wt = _linked_worktree(base)
    home = base / "home"
    home.mkdir()
    argv = wrap_argv(
        ["sh", "-c", f"cd {wt} && ! git commit -q --allow-empty -m x"], worktree=wt, home=home
    )
    assert _run(argv).returncode == 0


@needs_bwrap
def test_write_outside_worktree_is_denied_and_inside_is_allowed(base: Path) -> None:
    worktree = _linked_worktree(base)
    outside = base / "outside"
    outside.mkdir()
    control = _run(["sh", "-c", f"touch {outside}/control"])
    assert control.returncode == 0, "unsandboxed control must be able to write"
    (base / "home").mkdir()
    argv = wrap_argv(
        ["sh", "-c", f"touch {worktree}/ok; touch {outside}/denied"],
        worktree=worktree,
        home=base / "home",
    )
    result = _run(argv)
    assert result.returncode != 0
    assert "Read-only file system" in result.stderr
    assert (worktree / "ok").exists()
    assert not (outside / "denied").exists()


@needs_bwrap
def test_home_credentials_are_not_visible_inside(base: Path) -> None:
    home = base / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text("token", encoding="utf-8")
    worktree = _linked_worktree(base)
    argv = wrap_argv(
        ["sh", "-c", f"test ! -e {home}/.config/gh/hosts.yml"], worktree=worktree, home=home
    )
    assert _run(argv).returncode == 0


@needs_bwrap
def test_readonly_binary_dir_is_visible_but_not_writable(base: Path) -> None:
    home = base / "home"
    bindir = home / ".opencode"
    bindir.mkdir(parents=True)
    (bindir / "tool").write_text("x", encoding="utf-8")
    worktree = _linked_worktree(base)
    argv = wrap_argv(
        ["sh", "-c", f"test -e {bindir}/tool; ! touch {bindir}/new"],
        worktree=worktree,
        home=home,
        readonly=[bindir],
    )
    assert _run(argv).returncode == 0
