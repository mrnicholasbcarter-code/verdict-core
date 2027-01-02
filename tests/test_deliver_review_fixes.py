"""Regression tests for cross-family review findings on deliver-hands-off slice."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.test_deliver_service import INTEGRATION, _clock, _make_run
from verdict.orchestration import deliver_publish, deliver_service
from verdict.orchestration.deliver_publish import CommandResult, push_branch
from verdict.orchestration.deliver_service import DeliverRunRequest, DeliverStatus, deliver_run
from verdict.orchestration.deliver_worktree import DeliveryWorktree
from verdict.repository_identity import DiagnosticClassification, classify_diagnostic


def _git_repo_at_integration(
    tmp_path: Path, name: str = "repo", url: str = "https://github.com/acme/repo.git"
) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@e.org"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "t"], check=True)
    (root / "f.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(root), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", url], check=True)
    return root


class LocalGitFakeRemote:
    """Runs local git reads on cwd, fakes push and gh without network, tracks remote branch."""

    holds_push_lock = True

    def __init__(self, head: str) -> None:
        self.head = head
        self.refs: dict[str, str] = {}
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(
        self, argv: Sequence[str], cwd: Path | None = None, *, timeout: float | None = None
    ) -> CommandResult:
        args = list(argv)
        self.calls.append((args, cwd))
        if args[:3] == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        if args and args[0] == "gh":
            if args[:3] == ["gh", "pr", "list"]:
                return CommandResult(0, "[]")
            if args[:3] == ["gh", "pr", "create"]:
                return CommandResult(0, "https://github.com/acme/repo/pull/5\n")
            if args[:3] == ["gh", "pr", "view"]:
                return CommandResult(
                    0,
                    json.dumps(
                        {
                            "headRefOid": self.head,
                            "isDraft": True,
                            "state": "OPEN",
                            "url": "https://github.com/acme/repo/pull/5",
                            "baseRefName": "main",
                            "headRefName": "verdict/issue-1269-x",
                        }
                    ),
                )
            if args[:2] == ["gh", "api"]:
                return CommandResult(0, json.dumps({"total_count": 0, "check_runs": []}))
            return CommandResult(0, "")
        if args and args[0] == "git" and "push" in args[:4]:
            if ":" in args[-1]:
                loc, rem = args[-1].split(":", 1)
                self.refs[rem] = loc
            return CommandResult(0, "")
        if args and args[0] == "git" and "ls-remote" in args[:5]:
            ref_arg = next((a for a in reversed(args) if a.startswith("refs/heads/")), "")
            sha = self.refs.get(ref_arg, "")
            return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)


@pytest.fixture(autouse=True)
def _fake_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deliver_service, "DEFAULT_READ_RUN_BINDING", lambda _r: None)


def test_critical_origin_credentials_not_swallowed_before_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pw = "SUPERSECRETfakepass123"
    root = _git_repo_at_integration(tmp_path, url=f"https://u:{fake_pw}@github.com/acme/repo")
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    runner = LocalGitFakeRemote(sha)
    result = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=False,
        ),
        runner=runner,
        clock=_clock,
    )
    assert result.status is DeliverStatus.REFUSED, result
    assert result.reason == "origin_credentials_in_url", result
    assert fake_pw not in f"{result.message} {result!r}"
    assert not any("push" in c[0][:4] for c in runner.calls)


def test_critical_divergent_fetch_push_origin_refuses_ambiguous_not_split_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo_at_integration(tmp_path, url="https://github.com/acme/repo")
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "set-url",
            "--push",
            "origin",
            "https://github.com/other/repo",
        ],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    runner = LocalGitFakeRemote(sha)
    result = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=False,
        ),
        runner=runner,
        clock=_clock,
    )
    assert result.status is DeliverStatus.REFUSED, result
    assert result.reason == "origin_ambiguous", result
    assert not any("push" in c[0][:4] for c in runner.calls)


def test_important_lock_path_identical_between_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo_at_integration(tmp_path)
    home = tmp_path / "home-lock"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    # Acquire flock externally on the canonical lock path and verify BOTH modes refuse with delivery_in_progress.
    import fcntl

    from verdict.repository_identity import resolve_repository

    key = resolve_repository(root).key
    lock_path = home / "repos" / key / "deliver" / "run-1.lock"
    lock_path.parent.mkdir(parents=True, mode=0o700)
    with lock_path.open("a+b") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sha = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        # Repo root checkout itself IS at sha and clean; mode 1 default (worktree), mode 2 push-from separate dir
        for label, extra in (("default", {}), ("push_from", {"repo_dir": root})):
            extra_kw: dict[str, Any] = dict(extra)
            run_dir = _make_run(tmp_path / label)
            res = deliver_run(
                DeliverRunRequest(
                    run_dir=run_dir,
                    issue_number=1269,
                    manual_unbound=True,
                    repo_root=root,
                    run_ready_gate=False,
                    **extra_kw,
                ),
                runner=LocalGitFakeRemote(sha),
                clock=_clock,
            )
            assert res.reason == "delivery_in_progress", f"{label} got {res.reason}: {res}"


def test_important_header_after_whitespace_matches_and_is_withheld() -> None:
    for text, expected in (
        ("  Set-Cookie: session123", {"set-cookie"}),
        ("\tCookie: abc", {"cookie"}),
        ("remote: X-Api-Key: abc", {"x-api-key"}),
    ):
        r = classify_diagnostic(text, command="git push", exit_code=1)
        assert r.checked is True
        assert r.withheld is True, f"header after whitespace not withheld: {text!r}"
        assert set(r.matched) == expected, (text, r.matched)


def test_important_detail_never_passes_unproven_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = DiagnosticClassification("build finished", False, frozenset(), False)
    monkeypatch.setattr(deliver_publish, "classify_diagnostic", lambda *a, **k: fake)
    detail = deliver_publish._detail(CommandResult(1, "build finished", ""))
    assert detail != "build finished", "unproven verdict passed through _detail"
    assert "withheld" in detail


def test_important_detail_judges_each_stream_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = deliver_publish.classify_diagnostic

    def spy(text: str, **kw: Any) -> Any:
        calls.append(text)
        return real(text, **kw)

    monkeypatch.setattr(deliver_publish, "classify_diagnostic", spy)
    detail = deliver_publish._detail(
        CommandResult(1, "https://a/b", "clean stderr detail"), command="git push"
    )
    assert set(calls) == {"https://a/b", "clean stderr detail"}, calls
    # Suspect stream withheld whole; clean stream judged and present on its own
    assert "diagnostic withheld" in detail
    assert "clean stderr detail" in detail


def test_important_check_worktree_uncommitted_trigger_withheld() -> None:
    def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        if argv[:2] == ["git", "rev-parse"]:
            return CommandResult(0, "a" * 40 + "\n")
        if argv[:2] == ["git", "status"]:
            return CommandResult(0, "?? ghp_FAKELEAKTOKEN123\n")
        return CommandResult(0, "")

    err = deliver_publish.check_worktree_at_commit(_plan_min(), runner)
    assert err is not None
    assert "ghp_FAKELEAKTOKEN123" not in err.message


def _plan_min() -> Any:
    from tests.test_deliver_publish import _plan

    return _plan()


def test_important_find_open_pr_json_url_reclassified() -> None:
    bad_url = "https://github.com/a/b/pull/1 Authorization: Basic TopSecretBasic123"

    def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        return CommandResult(0, json.dumps([{"url": bad_url, "isDraft": False}]))

    _, err = deliver_publish.find_open_pr(_plan_min(), runner)
    assert err is not None
    assert "TopSecretBasic123" not in err.message, err.message
    assert "Basic" not in err.message or "withheld" in err.message


def test_important_push_timeout_stderr_token_never_interpolated() -> None:
    fake_token = "Authorization: Basic fakepass123456"

    def runner(argv: Sequence[str], cwd: Path | None) -> CommandResult:
        if "ls-remote" in argv:
            return CommandResult(0, "")
        return CommandResult(124, "", f"command timed out after {fake_token}s")

    res = push_branch(_plan_min(), runner)
    assert res is not None
    assert fake_token not in res.message
    assert res.reason is deliver_publish.PublishReason.PUSH_FAILED


def test_important_holder_scan_permission_error_retains_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _git_repo_at_integration(tmp_path)
    home = tmp_path / "home"
    w = DeliveryWorktree(repo, home, "run-keep")
    with w:
        pass
    # Re-run with PermissionError on readlink for cwd entries -> must NOT remove/close
    w2 = DeliveryWorktree(repo, home, "run-keep2")
    real_readlink = __import__("os").readlink

    def deny_cwd(p: Any) -> str:
        if str(p).endswith("/cwd"):
            raise PermissionError("EACCES simulated")
        return real_readlink(p)

    monkeypatch.setattr("os.readlink", deny_cwd)
    with w2:
        pass
    monkeypatch.undo()
    owner = json.loads(w2.owner_path.read_text())
    assert owner["state"] == "retained", owner
    assert w2.path.is_dir()


def test_important_manual_mode_missing_store_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo_at_integration(tmp_path)
    run_dir = _make_run(tmp_path)
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setattr(deliver_service, "DEFAULT_READ_RUN_BINDING", None)
    result = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=False,
        ),
        runner=None,
        clock=_clock,
        read_run_binding=None,
    )
    assert result.status is DeliverStatus.REFUSED
    assert result.reason == "run_binding_missing", result


def test_important_ready_gate_receives_resolved_origin_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _git_repo_at_integration(tmp_path, url="https://github.com/fork-owner/widgets.git")
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "upstream",
            "https://github.com/upstream-owner/widgets.git",
        ],
        check=True,
    )
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    # Align run integration sha to repo sha
    events = run_dir / "events.jsonl"
    events.write_text(events.read_text().replace(INTEGRATION, sha))
    from verdict.orchestration.receipt import write_run_receipt

    write_run_receipt(run_dir)
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    seen_repo: list[str | None] = []

    from verdict.orchestration.ready_gate import PrReadyOutcome

    def fake_gate(plan: Any, **kwargs: Any) -> Any:
        seen_repo.append(kwargs.get("repository"))
        return PrReadyOutcome(
            ready=False, reason=None, review_ran=False, polls=0, extra_review=None
        )

    monkeypatch.setattr(deliver_service, "run_pr_ready_gate", fake_gate)
    # Supply confirmed-absent store callback (returns None = confirmed absent after successful read)
    result = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=True,
        ),
        runner=LocalGitFakeRemote(sha),
        clock=_clock,
        read_run_binding=lambda _run: None,
        holder_scan=lambda _p: False,
    )
    assert result.status is DeliverStatus.DELIVERED, result
    assert seen_repo == ["fork-owner/widgets"], seen_repo
