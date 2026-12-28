"""Worker isolation: output-dir containment and GitHub mutation blocking."""

from __future__ import annotations

from pathlib import Path

import pytest

from verdict.orchestration.worker_isolation import (
    IsolationError,
    authorize_command,
    authorize_write,
    command_mutates_github,
    contained_path,
    isolate_worker_env,
    write_isolated,
)


def test_contained_path_allows_dot_segment_inside_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    target = contained_path(out, out / "nested" / "." / "report.md")
    assert target == (out / "nested" / "report.md").resolve()


def test_dotdot_escape_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(IsolationError, match="escapes"):
        contained_path(out, out / ".." / "outside.txt")


def test_symlink_escape_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    outside = tmp_path / "outside"
    out.mkdir()
    outside.mkdir()
    (out / "link").symlink_to(outside)
    with pytest.raises(IsolationError, match="escapes"):
        contained_path(out, out / "link" / "secret.txt")


def test_missing_output_dir_or_path_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="missing"):
        contained_path("", tmp_path / "x")
    with pytest.raises(IsolationError, match="missing"):
        contained_path(tmp_path, "")
    with pytest.raises(IsolationError, match="absolute"):
        contained_path("relative-out", "file.txt")


def test_scout_and_reviewer_cannot_write_outside_output_dir(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    allowed = authorize_write("scout", "notes.md", output_dir=out)
    assert allowed == (out / "notes.md").resolve()
    with pytest.raises(IsolationError, match="escapes"):
        authorize_write("reviewer", tmp_path / "checkout" / "pwned", output_dir=out)
    with pytest.raises(IsolationError, match="missing"):
        authorize_write("researcher", "notes.md")


def test_builder_is_limited_to_its_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    assert authorize_write("worker", worktree / "a.py", worktree=worktree)
    with pytest.raises(IsolationError, match="escapes"):
        authorize_write("builder", tmp_path / "other.py", worktree=worktree)
    with pytest.raises(IsolationError, match="worktree missing"):
        authorize_write("implement", worktree / "a.py")


def test_unknown_or_empty_role_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="role missing"):
        authorize_write("", tmp_path / "x", output_dir=tmp_path)
    with pytest.raises(IsolationError, match="unknown"):
        authorize_write("oracle", tmp_path / "x", output_dir=tmp_path)


def test_write_isolated_writes_only_inside_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    path = write_isolated("scout", out, "ok.txt", "hello")
    assert path.read_text(encoding="utf-8") == "hello"
    with pytest.raises(IsolationError):
        write_isolated("scout", out, tmp_path / "leak.txt", "no")
    assert not (tmp_path / "leak.txt").exists()


@pytest.mark.parametrize(
    "command",
    [
        ["gh", "pr", "merge", "1"],
        ["gh", "pr", "ready", "1"],
        ["gh", "issue", "close", "2"],
        ["gh", "api", "-X", "POST", "repos/o/r/issues/1/labels"],
        ["gh", "api", "--method", "PUT", "repos/o/r/pulls/1/merge"],
        "gh pr comment 1 --body hi",
        ["git", "push", "origin", "HEAD"],
        ["curl", "-X", "PUT", "https://api.github.com/repos/o/r/pulls/1/merge"],
    ],
)
def test_github_mutation_surface_is_detected(command: list[str] | str) -> None:
    assert command_mutates_github(command) is True
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("scout", command)
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        ["gh", "pr", "view", "1"],
        ["gh", "pr", "checks", "1"],
        ["gh", "api", "repos/o/r/pulls/1"],
        ["gh", "-R", "o/r", "api", "-X", "GET", "repos/o/r/issues/1"],
        ["ocr", "review", "--repo", "."],
    ],
)
def test_read_only_github_surface_is_allowed_for_reviewers(command: list[str]) -> None:
    assert command_mutates_github(command) is False
    authorize_command("reviewer", command)


def test_empty_command_and_unknown_gh_verb_fail_closed() -> None:
    assert command_mutates_github([]) is True
    assert command_mutates_github("") is True
    with pytest.raises(IsolationError, match="missing"):
        authorize_command("scout", [])
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("scout", ["gh", "alias", "set", "x", "y"])


def test_delivery_role_may_hold_mutation_surface() -> None:
    authorize_command("delivery", ["gh", "pr", "ready", "1"])
    env = isolate_worker_env("delivery", {"GH_TOKEN": "secret", "PATH": "/bin"})
    assert env["GH_TOKEN"] == "secret"


def test_worker_env_strips_github_tokens_and_refuses_missing_env() -> None:
    cleaned = isolate_worker_env(
        "reviewer", {"PATH": "/bin", "GH_TOKEN": "tok", "GITHUB_TOKEN": "tok2", "HOME": "/tmp"}
    )
    assert "GH_TOKEN" not in cleaned
    assert "GITHUB_TOKEN" not in cleaned
    assert cleaned["PATH"] == "/bin"
    with pytest.raises(IsolationError, match="environment missing"):
        isolate_worker_env("scout", None)
