"""Regression tests for deliver section-2 review findings."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_deliver_service import (
    BRANCH,
    INTEGRATION,
    PR_URL,
    ReadyGhRunner,
    _clock,
    _make_run,
    _request,
)
from verdict.orchestration import deliver_service as _ds
from verdict.orchestration.deliver_publish import CommandResult, find_intent_marker_pr
from verdict.orchestration.deliver_worktree import _has_process_holder


class _FilteringMarkerGhRunner(ReadyGhRunner):
    """Simulates ``gh pr list`` applying --base/--head filters server-side."""

    def __init__(
        self, *, token: str, row: dict[str, Any], snapshot_overrides: dict[str, Any] | None = None
    ) -> None:
        super().__init__(
            body=f"intro\n<!-- verdict-create:{token} -->\n", snapshot_overrides=snapshot_overrides
        )
        self._row = dict(row, body=f"intro\n<!-- verdict-create:{token} -->\n")

    def __call__(
        self, argv: Any, cwd: Path | None, *, timeout: float | None = None
    ) -> CommandResult:
        call = list(argv)
        if call[:3] == ["gh", "pr", "list"]:
            self.calls.append(call)
            self.timeouts.append(timeout)
            base = call[call.index("--base") + 1] if "--base" in call else None
            head = call[call.index("--head") + 1] if "--head" in call else None
            if (base is not None and base != self._row.get("baseRefName")) or (
                head is not None and head != self._row.get("headRefName")
            ):
                return CommandResult(0, "[]")
            return CommandResult(0, json.dumps([self._row]))
        return super().__call__(call, cwd, timeout=timeout)


@pytest.mark.parametrize(
    ("row_overrides", "snapshot_overrides", "expected_reason"),
    [
        ({"baseRefName": "release-2"}, {"baseRefName": "release-2"}, "pr_not_draft"),
        (
            {"state": "CLOSED", "headRefName": "other-head"},
            {"state": "CLOSED", "headRefName": "other-head"},
            "pr_not_open",
        ),
    ],
)
def test_marker_resume_unhides_retargeted_and_closed_prs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row_overrides: dict[str, Any],
    snapshot_overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setattr(_ds, "DEFAULT_READ_RUN_BINDING", lambda _run: None)
    monkeypatch.setattr(_ds.DeliveryWorktree, "_has_holder", lambda self: False)
    monkeypatch.setattr(_ds.ReviewWorktree, "_has_holder", lambda self: False)

    run_dir = _make_run(tmp_path)
    token = "0123456789abcdef0123456789abcdef"
    (run_dir / "pr-create.intent").write_text(token, encoding="ascii")
    row = {
        "number": 77,
        "url": PR_URL,
        "state": "OPEN",
        "isDraft": True,
        "headRefOid": INTEGRATION,
        "baseRefName": "main",
        "headRefName": BRANCH,
    }
    row.update(row_overrides)
    runner = _FilteringMarkerGhRunner(token=token, row=row, snapshot_overrides=snapshot_overrides)
    outcome = _ds.deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.reason == expected_reason
    assert runner.mutating == []
    assert not (run_dir / _ds.DELIVERY_FILE).exists()


def test_find_intent_marker_pr_omits_base_and_head_filters(tmp_path: Path) -> None:
    intent = tmp_path / "pr-create.intent"
    token = "0123456789abcdef0123456789abcdef"
    intent.write_text(token, encoding="ascii")
    calls: list[list[str]] = []

    def runner(argv: list[str], cwd: Path | None) -> CommandResult:
        calls.append(list(argv))
        row = {
            "number": 77,
            "url": PR_URL,
            "state": "OPEN",
            "isDraft": True,
            "body": f"<!-- verdict-create:{token} -->",
        }
        return CommandResult(0, json.dumps([row]))

    plan = SimpleNamespace(base_branch="main", head_branch="expected-head")
    url = find_intent_marker_pr(
        plan,  # type: ignore[arg-type]
        intent,
        runner=runner,
        repository="mrnicholasbcarter-code/verdict-core",
    )
    assert url == PR_URL
    assert len(calls) == 1
    argv = calls[0]
    assert "--base" not in argv
    assert "--head" not in argv
    assert argv[:4] == ["gh", "pr", "list", "--repo"]
    assert "--state" in argv and argv[argv.index("--state") + 1] == "all"
    assert "--limit" in argv and argv[argv.index("--limit") + 1] == "100"


def _neutralize_host_acl_noise(monkeypatch: pytest.MonkeyPatch, protected_pid: int) -> None:
    """Skip unrelated non-dumpable session processes; PermissionError logic has own tests."""
    real_readlink = os.readlink
    real_iterdir = Path.iterdir

    def wrapped_readlink(path: Any) -> str:
        try:
            return real_readlink(path)
        except PermissionError as exc:
            parts = str(path).split("/")
            if len(parts) > 2 and parts[2] == str(protected_pid):
                raise
            raise FileNotFoundError(str(path)) from exc

    def wrapped_iterdir(self: Path) -> Any:
        try:
            yield from real_iterdir(self)
        except PermissionError:
            parts = str(self).split("/")
            if self.name != "fd" or (len(parts) > 2 and parts[2] == str(protected_pid)):
                raise

    monkeypatch.setattr(os, "readlink", wrapped_readlink)
    monkeypatch.setattr(Path, "iterdir", wrapped_iterdir)


def test_has_process_holder_detects_open_fd_from_external_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    external = tmp_path / "external"
    target.mkdir()
    external.mkdir()
    held = target / "held.txt"
    held.write_text("held", encoding="utf-8")
    script = (
        "import sys, time\n"
        "f = open(sys.argv[1], 'r')\n"
        "sys.stdout.write('ready\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(held)],
        cwd=str(external),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        _neutralize_host_acl_noise(monkeypatch, proc.pid)
        assert _has_process_holder(target, None) is True
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert _has_process_holder(target, None) is False


def test_has_process_holder_detects_deleted_open_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    external = tmp_path / "external"
    target.mkdir()
    external.mkdir()
    held = target / "gone.txt"
    held.write_text("gone", encoding="utf-8")
    script = (
        "import os, sys, time\n"
        "f = open(sys.argv[1], 'r')\n"
        "os.unlink(sys.argv[1])\n"
        "sys.stdout.write('ready\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(held)],
        cwd=str(external),
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        _neutralize_host_acl_noise(monkeypatch, proc.pid)
        assert _has_process_holder(target, None) is True
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert _has_process_holder(target, None) is False


@pytest.mark.parametrize("own_euid", [True, False])
def test_has_process_holder_permission_error_fail_closed_only_own_euid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_euid: bool
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    euid = os.geteuid()
    fake_uid = euid if own_euid else euid + 1
    real_stat = os.stat

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_stat(path, *args, **kwargs)
        if str(path).startswith("/proc/") and Path(path).parent == Path("/proc"):
            return SimpleNamespace(st_uid=fake_uid)
        return st

    def deny_readlink(path: Any) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "readlink", deny_readlink)
    assert _has_process_holder(target, None) is own_euid


@pytest.mark.parametrize("own_euid", [True, False])
def test_has_process_holder_fd_dir_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_euid: bool
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    euid = os.geteuid()
    fake_uid = euid if own_euid else euid + 1
    real_stat = os.stat
    real_iterdir = Path.iterdir

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        st = real_stat(path, *args, **kwargs)
        if str(path).startswith("/proc/") and Path(path).parent == Path("/proc"):
            return SimpleNamespace(st_uid=fake_uid)
        return st

    def fake_iterdir(self: Path) -> Any:
        if self.name == "fd" and self.parent.parent == Path("/proc"):
            raise PermissionError("fd denied")
        return real_iterdir(self)

    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    assert _has_process_holder(target, None) is own_euid


def test_reconcile_committed_pair_wrong_issue_keeps_journal(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-1"
    run_dir.mkdir()
    payload = {
        "schema": _ds.DELIVERY_SCHEMA,
        "run_id": "run-1",
        "issue_number": 5555,
        "pr_url": PR_URL,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": INTEGRATION,
        "receipt_digest": "sha256:" + "1" * 64,
        "events_digest": "sha256:" + "2" * 64,
        "ready": False,
        "ready_reason": "",
        "delivered_at": "2026-11-27T00:00:00Z",
    }
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = _ds._digest(data)
    (run_dir / _ds.DELIVERY_FILE).write_bytes(data)
    (run_dir / _ds.DELIVERY_DIGEST_FILE).write_text(digest + "\n", encoding="utf-8")
    journal = {
        "schema": _ds.JOURNAL_SCHEMA,
        "run_id": "run-1",
        "issue_number": 1269,
        "prior_digest": None,
        "next_digest": digest,
    }
    journal_path = run_dir / _ds.JOURNAL_FILE
    journal_path.write_text(json.dumps(journal), encoding="utf-8")

    with pytest.raises(ValueError):
        _ds._reconcile_delivery_journal(run_dir, "run-1", 1269)
    assert journal_path.exists()


def test_deliver_run_sanitizes_unexpected_internal_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.deliver_service import DeliverStatus

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setattr(_ds, "DEFAULT_READ_RUN_BINDING", lambda _run: None)
    run_dir = _make_run(tmp_path)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("sekret-token-xyz-123")

    monkeypatch.setattr(_ds, "_run_fresh_delivery", boom)
    outcome = _ds.deliver_run(_request(run_dir), runner=ReadyGhRunner(), clock=_clock)
    assert outcome.status is DeliverStatus.FAILED and outcome.reason == "delivery_internal_error"
    rendered = json.dumps(outcome.to_dict())
    assert "sekret-token-xyz-123" not in rendered and "sekret-token-xyz-123" not in outcome.message


def test_revalidate_head_rejects_non_hex_head_without_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from verdict.orchestration.ready_gate import PrReadyReason

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ReviewWorktree must not be constructed for malformed sha")

    monkeypatch.setattr(_ds, "ReviewWorktree", forbidden)
    plan = SimpleNamespace(review=SimpleNamespace(level="family"), run_id="run-1")
    ev, retained = _ds.revalidate_head(
        plan,
        pr_url=PR_URL,
        head_sha="not-a-sha",
        origin_root=Path("/tmp"),
        home=Path("/tmp/h"),
        repository="acme/repo",
        repository_key="acme__repo",
        reviewer=None,
    )
    assert not ev.passed and ev.reason is PrReadyReason.HEAD_MOVED and retained == ()


@pytest.mark.parametrize(
    "run_id,repo_key",
    [
        ("../../escape", "goodkey"),
        ("/tmp/abs", "goodkey"),
        ("normal", "../badkey"),
        ("a/b", "goodkey"),
    ],
)
def test_review_worktree_rejects_path_traversal_components(
    tmp_path: Path, run_id: str, repo_key: str
) -> None:
    from verdict.orchestration.deliver_worktree import ReviewWorktree

    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(ValueError):
        ReviewWorktree(tmp_path, home, run_id, "a" * 40, repository_key=repo_key)
    assert not (tmp_path / "escape").exists()
