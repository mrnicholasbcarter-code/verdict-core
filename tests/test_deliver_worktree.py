from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path

import pytest

from verdict.orchestration.deliver_worktree import DeliveryBusyError, DeliveryWorktree


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "checkout"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "file.txt").write_text("initial\n")
    git(repo, "add", "file.txt")
    git(repo, "commit", "-qm", "initial")
    git(repo, "remote", "add", "origin", "https://github.com/acme/checkout.git")
    return repo


def test_creates_detached_worktree_and_closes_ownership(repository: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    head = git(repository, "rev-parse", "HEAD")
    original_status = git(repository, "status", "--porcelain")
    delivery = DeliveryWorktree(repository, home, "run-1", holder_scan=lambda _p: False)
    with delivery as worktree:
        assert worktree == delivery.path
        assert worktree.is_dir()
        assert git(worktree, "rev-parse", "HEAD") == head
        assert git(worktree, "status", "--porcelain") == ""
        assert worktree == delivery.attempt_dir / "push" / "worktree"
        assert delivery.owner_path is not None
        record = json.loads(delivery.owner_path.read_text())
        assert record["run_id"] == "run-1"
        assert record["attempt_id"] == delivery.attempt_id
        assert record["repository_key"] == delivery.repository_key
        assert record["worktree_path"] == str(worktree)
        assert record["state"] == "push_running"
        assert os.stat(delivery.owner_path).st_mode & 0o777 == 0o600
        assert os.stat(delivery.attempt_dir).st_mode & 0o777 == 0o700
    record = json.loads(delivery.owner_path.read_text())
    assert record["state"] == "closed"
    assert git(repository, "status", "--porcelain") == original_status
    assert git(repository, "rev-parse", "HEAD") == head
    assert not worktree.exists()


def test_home_inside_checkout_is_refused(repository: Path) -> None:
    with pytest.raises(ValueError, match="home_inside_checkout"):
        DeliveryWorktree(repository, repository / ".verdict", "run-1").__enter__()
    assert git(repository, "status", "--porcelain") == ""


def test_repository_inside_home_is_refused(repository: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="home_inside_checkout"):
        DeliveryWorktree(repository, tmp_path, "run-1").__enter__()


def test_busy_lock_refuses_without_attempt_directory(repository: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    contender = DeliveryWorktree(repository, home, "run-1")
    lock_path = contender.lock_path
    lock_path.parent.mkdir(parents=True, mode=0o700)
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(DeliveryBusyError) as error:
            contender.__enter__()
        assert error.value.code == "delivery_in_progress"
    assert not contender.run_dir.exists()


def test_stale_push_running_record_is_reported_and_not_removed(
    repository: Path, tmp_path: Path
) -> None:
    first = DeliveryWorktree(repository, tmp_path / "home", "run-1")
    with first:
        stale_path = first.path
        stale_owner = first.owner_path
        assert stale_owner is not None
        # Simulate the durable state left by an uncatchable process death.
        first._preserve_on_exit = True
    second = DeliveryWorktree(repository, tmp_path / "home", "run-1")
    with second:
        assert any(report.worktree_path == stale_path for report in second.retained)
        assert any("git" in report.removal_command for report in second.retained)
        assert stale_path.is_dir()


def test_repository_checkout_remains_unchanged(repository: Path, tmp_path: Path) -> None:
    head = git(repository, "rev-parse", "HEAD")
    (repository / "caller-change.txt").write_text("keep me\n")
    status = git(repository, "status", "--porcelain")
    with DeliveryWorktree(repository, tmp_path / "home", "run-2") as worktree:
        (worktree / "isolated.txt").write_text("only in worktree")
        assert git(repository, "rev-parse", "HEAD") == head
        assert git(repository, "status", "--porcelain") == status
    assert git(repository, "status", "--porcelain") == status
