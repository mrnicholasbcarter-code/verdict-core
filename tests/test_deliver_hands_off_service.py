from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_deliver_service import _make_run

from verdict.orchestration.deliver_publish import CommandResult
from verdict.orchestration.deliver_service import DeliverRunRequest, DeliverStatus, deliver_run
from verdict.orchestration.receipt import write_run_receipt


class Runner:
    holds_push_lock = True

    def __init__(self, head: str = "") -> None:
        self.head = head
        self.calls: list[list[str]] = []
        self.cwd_by_call: list[Path | None] = []
        self.refs: dict[str, str] = {}

    def __call__(
        self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
    ) -> CommandResult:
        self.calls.append(list(argv))
        self.cwd_by_call.append(cwd)
        if list(argv[:3]) == ["git", "rev-parse", "HEAD"]:
            return CommandResult(0, self.head)
        if list(argv[:3]) == ["git", "remote", "get-url"] or "get-url" in list(argv[:5]):
            return CommandResult(0, "https://github.com/OWNER/REPO.git\n")
        if list(argv[:3]) == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        if list(argv[:3]) == ["gh", "pr", "create"]:
            return CommandResult(0, "https://github.com/OWNER/REPO/pull/1\n")
        if argv[:2] == ["git", "push"] and ":" in argv[-1]:
            local_sha, remote_ref = argv[-1].split(":", 1)
            self.refs[remote_ref] = local_sha.lstrip("+")
            return CommandResult(0, "")
        if "ls-remote" in argv[:5]:
            ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
            sha = self.refs.get(ref_arg, "")
            return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
        return CommandResult(0, "")


@pytest.fixture(autouse=True)
def _clean_holder_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration.deliver_worktree import DeliveryWorktree

    monkeypatch.setattr(DeliveryWorktree, "_has_holder", lambda self: False)


def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "file").write_text("hello\n")
    subprocess.run(["git", "-C", str(root), "add", "file"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "initial"], check=True, capture_output=True
    )
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "set-url",
            "origin",
            "https://github.com/OWNER/REPO.git",
        ],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return root, sha


def setup_run(tmp_path: Path, sha: str) -> Path:
    run_dir = _make_run(tmp_path)
    events = run_dir / "events.jsonl"
    events.write_text(events.read_text().replace("a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0", sha))
    write_run_receipt(run_dir)
    return run_dir


def request(run_dir: Path, root: Path, **kwargs: Any) -> DeliverRunRequest:
    repo_root = kwargs.pop("repo_root", root)
    return DeliverRunRequest(
        run_dir=run_dir, issue_number=1269, issue_title="test", repo_root=repo_root, **kwargs
    )


def test_unbound_is_refused_without_mutation(tmp_path: Path) -> None:
    root, sha = repo(tmp_path)
    runner = Runner(sha)
    result = deliver_run(request(setup_run(tmp_path, sha), root), runner=runner)
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "run_binding_missing"
    assert runner.calls == []


def test_manual_unbound_records_binding_and_repository(tmp_path: Path) -> None:
    import json

    root, sha = repo(tmp_path)
    run_dir = setup_run(tmp_path, sha)
    result = deliver_run(
        request(run_dir, root, manual_unbound=True, run_ready_gate=False),
        runner=Runner(sha),
        read_run_binding=lambda _r: None,
        holder_scan=lambda _p: False,
    )
    assert result.status is DeliverStatus.DELIVERED
    data = json.loads((run_dir / "delivery.json").read_text())
    assert data["binding"] == "manual_unbound"
    assert data["repository"] == "OWNER/REPO"


def test_unreadable_binding_refuses_even_manual(tmp_path: Path) -> None:
    root, sha = repo(tmp_path)
    result = deliver_run(
        request(setup_run(tmp_path, sha), root, manual_unbound=True),
        runner=Runner(sha),
        read_run_binding=lambda _run: (_ for _ in ()).throw(OSError("unavailable")),
    )
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "run_binding_missing"


def test_malformed_binding_refuses_even_manual(tmp_path: Path) -> None:
    root, sha = repo(tmp_path)
    result = deliver_run(
        request(setup_run(tmp_path, sha), root, manual_unbound=True),
        runner=Runner(sha),
        read_run_binding=lambda _run: {"run_id": "run-1"},
    )
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "run_binding_missing"


def test_binding_for_other_repository_refuses(tmp_path: Path) -> None:
    root, sha = repo(tmp_path)
    binding = {
        "run_id": "run-1",
        "repository": "OTHER/REPO",
        "issue_number": 1269,
        "content_digest": "ignored",
        "integration_receipt_digest": "sha256:placeholder",
    }
    result = deliver_run(
        request(setup_run(tmp_path, sha), root, manual_unbound=True),
        runner=Runner(sha),
        read_run_binding=lambda _run: binding,
    )
    assert result.reason == "run_repository_mismatch"


def test_bound_delivery_records_bound_status(tmp_path: Path) -> None:
    import json

    from verdict.orchestration.deliver import plan_delivery

    root, sha = repo(tmp_path)
    run_dir = setup_run(tmp_path, sha)
    plan = plan_delivery(request(run_dir, root, run_ready_gate=False))
    assert not hasattr(plan, "code")
    binding: Mapping[str, Any] = {
        "run_id": "run-1",
        "repository": "owner/repo",
        "issue_number": 1269,
        "content_digest": "expected-digest",
        "integration_receipt_digest": plan.receipt_digest,
    }
    result = deliver_run(
        request(run_dir, root, run_ready_gate=False, content_digest="expected-digest"),
        runner=Runner(sha),
        read_run_binding=lambda _run: binding,
    )
    assert result.status is DeliverStatus.DELIVERED
    assert json.loads((run_dir / "delivery.json").read_text())["binding"] == "bound"


def test_push_uses_detached_worktree_and_leaves_caller_unchanged(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from verdict.orchestration import deliver_service
    from verdict.repository_identity import resolve_repository

    root, sha = repo(tmp_path)
    run_dir = setup_run(tmp_path, sha)
    home = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    head_before = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    status_before = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    lock_paths: list[Path] = []
    original = deliver_service.DeliveryWorktree

    class CaptureWorktree(original):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            lock_paths.append(self.lock_path)

    monkeypatch.setattr(deliver_service, "DeliveryWorktree", CaptureWorktree)
    runner = Runner(sha)
    result = deliver_run(
        request(run_dir, root, manual_unbound=True, run_ready_gate=False),
        runner=runner,
        read_run_binding=lambda _r: None,
    )
    assert result.status is DeliverStatus.DELIVERED
    push_index = next(i for i, call in enumerate(runner.calls) if call[:2] == ["git", "push"])
    push_cwd = runner.cwd_by_call[push_index]
    assert push_cwd is not None and push_cwd != root and push_cwd.is_relative_to(home)
    assert lock_paths == [home / "repos" / resolve_repository(root).key / "deliver" / "run-1.lock"]
    assert (
        subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == head_before
    )
    assert (
        subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        == status_before
    )


def test_binding_content_digest_mismatch_refused(tmp_path: Path) -> None:
    root, sha = repo(tmp_path)
    run_dir = setup_run(tmp_path, sha)
    binding = {
        "run_id": "run-1",
        "repository": "OWNER/REPO",
        "issue_number": 1269,
        "content_digest": "WRONG-DIGEST",
        "integration_receipt_digest": "",
    }
    result = deliver_run(
        request(
            run_dir,
            root,
            manual_unbound=False,
            run_ready_gate=False,
            content_digest="expected-digest",
        ),
        runner=Runner(sha),
        read_run_binding=lambda _run: binding,
    )
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "run_repository_mismatch"
