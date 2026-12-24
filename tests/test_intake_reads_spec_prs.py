"""Tests for the read-only spec-PR and merge-commit adapters in intake_reads."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from verdict import intake_reads
from verdict.orchestration.deliver_publish import CommandResult

SHA = "a" * 40


class FakeRunner:
    def __init__(self, results: list[CommandResult | Exception]) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []

    def __call__(self, argv: object, cwd: Path | None = None) -> CommandResult:
        args = [str(part) for part in argv]  # type: ignore[union-attr]
        self.calls.append(args)
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _res(payload: object, rc: int = 0) -> CommandResult:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return CommandResult(returncode=rc, stdout=text, stderr="")


def _listing(*numbers: int) -> list[dict[str, object]]:
    return [{"number": n, "head": {"ref": f"verdict/spec-issue-42-slug-{n}"}} for n in numbers]


def _detail(
    number: int,
    *,
    state: str = "closed",
    merged: bool = True,
    merged_at: str | None = "2026-12-01T00:00:00Z",
    merged_by: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "merged_at": merged_at,
        "merged_by": merged_by if merged_by is not None else {"login": "octocat"},
        "merge_commit_sha": SHA,
        "body": "change-id <!-- verdict-create:tok -->",
        "title": "Spec PR",
        "html_url": f"https://github.com/o/r/pull/{number}",
        "user": {"login": "author-login"},
        "head": {"ref": f"verdict/spec-issue-42-slug-{number}"},
        "base": {"ref": "main"},
    }


def _assert_read_only_gets(runner: FakeRunner) -> None:
    assert runner.calls, "expected at least one gh api call"
    for argv in runner.calls:
        assert argv[:2] == ["gh", "api"]
        assert len(argv) == 3
        assert not ({"-X", "--method", "-f", "-F", "--field", "--raw-field"} & set(argv))
        assert all(
            word not in {"merge", "labels", "label", "reviews", "comments", "ready", "close"}
            for word in argv[2].split("/")
        )


@pytest.mark.parametrize("repo", ["bad", "a/b/c", "owner name/repo", "", "o/r\n", "o/r;x"])
@pytest.mark.parametrize("issue", [42])
def test_invalid_repository_returns_none_without_calling_runner(repo: str, issue: int) -> None:
    runner = FakeRunner([_res([])])
    assert intake_reads._read_spec_pr_rows(runner, None, repo, issue) is None
    assert runner.calls == []


@pytest.mark.parametrize("issue", [True, False, 0, -3, "42", None])
def test_invalid_issue_returns_none_without_calling_runner(issue: object) -> None:
    runner = FakeRunner([_res([])])
    assert intake_reads._read_spec_pr_rows(runner, None, "o/r", issue) is None  # type: ignore[arg-type]
    assert runner.calls == []


def test_list_get_failure_or_bad_json_returns_none() -> None:
    for result in [_res("[]", rc=1), _res("not json"), _res({"not": "list"}), OSError("boom")]:
        runner = FakeRunner([result])
        assert intake_reads._read_spec_pr_rows(runner, None, "o/r", 42) is None


def test_detail_get_failure_returns_none_fail_closed() -> None:
    runner = FakeRunner([_res(_listing(11, 12)), _res(_detail(11)), _res("bad json")])
    assert intake_reads._read_spec_pr_rows(runner, None, "o/r", 42) is None
    _assert_read_only_gets(runner)


def test_filters_prefix_and_caps_at_15_most_recent_candidates() -> None:
    listing: list[dict[str, object]] = [
        {"number": 1, "head": {"ref": "other-branch"}},
        {"number": 2, "head": {"ref": "verdict/spec-issue-420-wrong"}},
        {"number": "x", "head": {"ref": "verdict/spec-issue-42-x"}},
        {"number": 3},  # missing head
        *_listing(*range(100, 120)),
    ]
    results = [_res(listing)] + [_res(_detail(n)) for n in range(100, 115)]
    runner = FakeRunner(results)
    rows = intake_reads._read_spec_pr_rows(runner, Path("/tmp"), "o/r", 42)
    assert rows is not None and len(rows) == 15
    assert [row["number"] for row in rows] == list(range(100, 115))
    assert runner.calls[0] == [
        "gh",
        "api",
        "repos/o/r/pulls?state=all&per_page=100&sort=created&direction=desc",
    ]
    assert runner.calls[1] == ["gh", "api", "repos/o/r/pulls/100"]
    _assert_read_only_gets(runner)


def test_state_mapping_and_exact_row_contract() -> None:
    open_detail = _detail(7, state="open", merged=False, merged_at=None, merged_by={})
    closed_detail = _detail(8, state="closed", merged=False, merged_at=None)
    merged_detail = _detail(9)
    listing = [
        {"number": 7, "head": {"ref": "verdict/spec-issue-42-slug-7"}},
        {"number": 8, "head": {"ref": "verdict/spec-issue-42-slug-8"}},
        {"number": 9, "head": {"ref": "verdict/spec-issue-42-slug-9"}},
    ]
    runner = FakeRunner(
        [_res(listing), _res(open_detail), _res(closed_detail), _res(merged_detail)]
    )
    rows = intake_reads._read_spec_pr_rows(runner, None, "o/r", 42)
    assert rows is not None
    expected_keys = {
        "number",
        "headRefName",
        "baseRefName",
        "state",
        "mergedAt",
        "mergedBy",
        "mergeCommit",
        "body",
        "url",
        "title",
        "author",
    }
    for row in rows:
        assert set(row) == expected_keys
        assert isinstance(row["headRefName"], str)
        assert row["baseRefName"] == "main"
        assert isinstance(row["body"], str) and isinstance(row["url"], str)
    open_row, closed_row, merged_row = rows
    assert open_row["state"] == "OPEN" and open_row["mergedAt"] is None
    assert closed_row["state"] == "CLOSED"
    assert merged_row["state"] == "MERGED"
    assert merged_row["mergedBy"] == {"login": "octocat"}
    assert merged_row["mergeCommit"] == {"oid": SHA}
    assert merged_row["mergedAt"] == "2026-12-01T00:00:00Z"
    _assert_read_only_gets(runner)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, check=True
    )
    return proc.stdout.strip()


def _seed_git_change(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    change = repo / "openspec" / "changes" / "my-change"
    (change / "specs" / "cap").mkdir(parents=True)
    (change / "proposal.md").write_text("proposal text", encoding="utf-8")
    (change / "specs" / "cap" / "spec.md").write_text("spec text", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "seed")
    return _git(repo, "rev-parse", "HEAD")


def test_read_spec_files_at_commit_reads_blobs_without_touching_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _seed_git_change(repo)
    # Remove working-tree copy so reading proves it comes from the commit.
    for path in (repo / "openspec").rglob("*"):
        if path.is_file():
            path.unlink()
    files = intake_reads._read_spec_files_at_commit(repo, "my-change", sha)
    assert files == {"proposal.md": "proposal text", "specs/cap/spec.md": "spec text"}
    assert intake_reads._read_spec_files_at_commit(repo, "missing", sha) is None
    assert intake_reads._read_spec_files_at_commit(repo, "my-change", "bad-sha") is None


def test_validate_spec_at_commit_validates_materialized_tree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _seed_git_change(repo)

    def fake_validate(change_dir: Path) -> list[object]:
        # Prove the validator sees the preserved openspec/changes/<id> layout on disk.
        assert change_dir.name == "my-change"
        assert (change_dir / "proposal.md").read_text(encoding="utf-8") == "proposal text"
        assert (change_dir / "specs" / "cap" / "spec.md").is_file()
        return []

    with patch("verdict.intake_reads._validate_change", side_effect=fake_validate):
        ok, reason = intake_reads._validate_spec_at_commit(repo, "my-change", sha)
    assert ok is True and reason == ""

    with patch("verdict.intake_reads._validate_change", return_value=[("proposal.md", "bad")]):
        ok, reason = intake_reads._validate_spec_at_commit(repo, "my-change", sha)
    assert ok is False and reason


def test_validate_spec_at_commit_rejects_bad_inputs_and_missing_change(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sha = _seed_git_change(repo)
    for bad_sha in ["abc", "A" * 40, sha + ";touch /tmp/pwn"]:
        ok, reason = intake_reads._validate_spec_at_commit(repo, "my-change", bad_sha)
        assert ok is False and reason
    for bad_id in ["../escape", "a/b", ""]:
        ok, reason = intake_reads._validate_spec_at_commit(repo, bad_id, sha)
        assert ok is False and reason
    ok, reason = intake_reads._validate_spec_at_commit(repo, "absent", sha)
    assert ok is False and reason
