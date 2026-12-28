"""Global pack hydration must fall back when the worktree is dirty."""

from __future__ import annotations

import subprocess
from pathlib import Path

from verdict.orchestration.run import _clean_repo_revision


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "add", "module.py"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return repo


def test_untracked_run_artifacts_do_not_disable_global_pack_revision(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    run_artifacts = repo / ".verdict" / "runs" / "run-1"
    run_artifacts.mkdir(parents=True)
    (run_artifacts / "graph.json").write_text("{}\n", encoding="utf-8")

    assert _clean_repo_revision(repo)


def test_untracked_source_still_disables_global_pack_revision(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)
    (repo / "new_module.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _clean_repo_revision(repo) is None


def test_global_pack_revision_requires_a_clean_worktree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)

    assert _clean_repo_revision(repo)

    (repo / "module.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _clean_repo_revision(repo) is None
