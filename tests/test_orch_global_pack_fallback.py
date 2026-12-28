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


def test_global_pack_revision_requires_a_clean_worktree(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path)

    assert _clean_repo_revision(repo)

    (repo / "module.py").write_text("VALUE = 2\n", encoding="utf-8")

    assert _clean_repo_revision(repo) is None
