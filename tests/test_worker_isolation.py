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
        ["curl", "https://example.test/?next=https://api.github.com/repos/o/r/pulls/1"],
    ],
)
def test_read_only_github_surface_is_allowed_for_reviewers(command: list[str]) -> None:
    assert command_mutates_github(command) is False
    authorize_command("reviewer", command)


def test_github_http_host_is_parsed_not_substring_matched() -> None:
    spoof = ["curl", "https://evil.example/redirect?u=https://api.github.com/merge"]
    real = ["curl", "-X", "PUT", "https://api.github.com/repos/o/r/pulls/1/merge"]
    assert command_mutates_github(spoof) is False
    assert command_mutates_github(real) is True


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
        "reviewer",
        {
            "PATH": "/bin",
            "GH_TOKEN": "tok",
            "GITHUB_TOKEN": "tok2",
            "GH_ENTERPRISE_TOKEN": "tok3",
            "GITHUB_ENTERPRISE_TOKEN": "tok4",
            "VERDICT_GITHUB_TOKEN": "tok5",
            "GIT_ASKPASS": "/bin/ask",
            "SSH_ASKPASS": "/bin/ask",
            "GH_CONFIG_DIR": "/tmp/gh",
            "HOME": "/tmp",
        },
    )
    for key in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "VERDICT_GITHUB_TOKEN",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GH_CONFIG_DIR",
    ):
        assert key not in cleaned
    assert cleaned["PATH"] == "/bin"
    with pytest.raises(IsolationError, match="environment missing"):
        isolate_worker_env("scout", None)
    with pytest.raises(IsolationError, match="unknown"):
        isolate_worker_env("oracle", {"PATH": "/bin"})
    with pytest.raises(IsolationError, match="unknown"):
        authorize_command("oracle", ["gh", "pr", "view", "1"])


@pytest.mark.parametrize(
    "command",
    [
        ["git", "-C", "/tmp/repo", "push", "origin", "HEAD"],
        ["git", "-c", "user.name=x", "commit", "-m", "x"],
        ["git", "--git-dir", "/tmp/repo/.git", "push"],
        ["git", "--work-tree", "/tmp/wt", "--git-dir", "/tmp/repo/.git", "PUSH"],
        ["git", "--namespace", "n", "commit", "-m", "x"],
        ["env", "GH_TOKEN=x", "gh", "pr", "merge", "1"],
        ["timeout", "5", "gh", "pr", "merge", "1"],
        ["sh", "-c", "gh pr merge 1"],
        ["bash", "-c", "git push origin HEAD"],
        ["sh", "-c", "echo ok;gh pr merge 1"],
        ["sh", "-c", "echo ok&&gh pr merge 1"],
        "echo ok & gh pr merge 1",
        "gh pr view 1 && gh pr merge 1",
        "true; gh issue close 2",
        "gh pr view 1 | gh pr merge 1",
        ["gh", "api", "-f", "title=x", "repos/o/r/issues"],
        ["gh", "api", "-fbody=val", "repos/o/r/issues"],
        ["gh", "api", "-Fkey=val", "repos/o/r/issues"],
        ["gh", "api", "--raw-field", "title=x", "repos/o/r/issues"],
        ["gh", "api", "-F", "title=x", "repos/o/r/issues"],
        ["gh", "api", "--field", "title=x", "repos/o/r/issues"],
        ["gh", "api", "--input", "body.json", "repos/o/r/issues"],
        ["gh", "api", "--input=body.json", "repos/o/r/issues"],
        ["gh", "api", "--method=POST", "repos/o/r/issues"],
        ["curl", "-d", "{}", "https://api.github.com/repos/o/r/issues"],
        ["curl", "--data", "{}", "https://api.github.com/repos/o/r/issues"],
        ["curl", "--json", "{}", "https://api.github.com/repos/o/r/issues"],
        ["curl", "-F", "file=@x", "https://api.github.com/repos/o/r/issues"],
        ["curl", "--form", "file=@x", "https://api.github.com/repos/o/r/issues"],
        ["curl", "-T", "file", "https://api.github.com/repos/o/r/issues"],
        ["curl", "-XPOST", "https://api.github.com/repos/o/r/issues"],
        ["curl", "--request=DELETE", "https://api.github.com/repos/o/r/issues/1"],
    ],
)
def test_command_blocking_bypasses_are_refused(command: list[str] | str) -> None:
    assert command_mutates_github(command) is True
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        "env sh -c 'echo ok; gh pr merge 1'",
        "timeout 5 sh -c 'echo ok && gh pr merge 1'",
        ["env", "-C", "/tmp", "sh", "-c", "gh pr merge 1"],
        ["env", "--chdir", "/tmp", "sh", "-c", "gh pr merge 1"],
        ["env", "-u", "FOO", "--", "sh", "-c", "gh pr merge 1"],
        ["env", "FOO=1", "timeout", "5", "sh", "-c", "gh pr merge 1"],
        ["timeout", "5", "env", "FOO=1", "sh", "-c", "gh pr merge 1"],
        ["env", "sh", "-c", "echo ok && gh pr merge 1"],
        ["timeout", "5", "sh", "-c", "echo ok; gh pr merge 1"],
    ],
)
def test_wrapped_shell_regression_cases_are_refused(command: list[str] | str) -> None:
    assert command_mutates_github(command) is True
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        ["env", "echo", "hello"],
        ["timeout", "5", "echo", "hello"],
        ["env", "FOO=bar", "gh", "pr", "view", "1"],
        ["env", "-C", "/tmp", "gh", "pr", "view", "1"],
        ["timeout", "5", "gh", "pr", "view", "1"],
    ],
)
def test_wrapped_shell_allowed_cases_remain_allowed(command: list[str] | str) -> None:
    assert command_mutates_github(command) is False
    authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        "echo ok\ngh pr merge 1",
        "sh -c 'echo $(gh pr merge 1)'",
        "sh -c 'echo `gh pr merge 1`'",
        ["nice", "-n", "5", "gh", "pr", "merge", "1"],
        ["nice", "--adjustment", "5", "gh", "pr", "merge", "1"],
        ["git", "-c", "alias.pwn=!gh pr merge 1", "pwn"],
        ["wget", "--post-data", "x=1", "https://api.github.com/repos/o/r/issues"],
    ],
)
def test_command_detector_fails_closed_on_review_bypasses(command: list[str] | str) -> None:
    assert command_mutates_github(command) is True
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        "env -S 'gh pr merge 1'",
        "env --split-string 'gh pr merge 1'",
        "sudo gh pr merge 1",
        "xargs gh pr merge",
        "setsid gh pr merge 1",
        "command gh pr merge 1",
        "eval gh pr merge 1",
        "exec gh pr merge 1",
        "python3 -c 'import os; os.system(1)'",
        ["node", "-e", "1"],
        "(git push)",
        "{ gh pr merge 1; }",
        "! gh pr merge 1",
        "FOO=1 gh pr merge 1",
        "cat <(gh pr merge 1)",
        "git update-ref refs/heads/main abc",
        "git revert HEAD",
        "git pull",
        "git send-pack origin main",
        "git some-alias",
    ],
)
def test_launchers_prefixes_and_unlisted_git_verbs_fail_closed(command: list[str] | str) -> None:
    assert command_mutates_github(command) is True
    with pytest.raises(IsolationError, match="mutation"):
        authorize_command("reviewer", command)


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git -C /tmp/repo diff --stat",
        "FOO=1 git log -1",
        "(git show HEAD)",
        ["python3", "script.py"],
        ["/opt/bin/ocr", "review", "--repo", "/srv/git", "--from", "a", "--to", "b"],
    ],
)
def test_read_commands_stay_allowed(command: list[str] | str) -> None:
    assert command_mutates_github(command) is False
    authorize_command("reviewer", command)
