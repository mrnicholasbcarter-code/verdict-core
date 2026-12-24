"""Tests for verdict.orchestration.deliver_service, with a fake recording runner."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_publish import DEFAULT_PUSH_TIMEOUT_S, CommandResult
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    DeliverOutcome,
    DeliverRunRequest,
    DeliverStatus,
    deliver_run,
    read_delivery_record,
    write_delivery_record,
)
from verdict.orchestration.receipt import EventLog, write_run_receipt
from verdict.repository_identity import resolve_origin

VERIFY = ("pytest", "-q", "tests/test_a.py")
INTEGRATION = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"
PASS = {"status": "PASS", "reviewer": "ocr v1", "route_id": "gm/gemini-3", "findings": []}
PR_URL = "https://github.com/acme/repo/pull/77"
FIXED = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
BRANCH = "verdict/issue-1269-deliver-it"


def _make_run(
    tmp_path: Path, *, outcome: str = "COMPLETE", review: dict[str, Any] | None = PASS
) -> Path:
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    graph = WorkGraph(
        goal="add feature x",
        nodes=(WorkNode("a", "build a", owned_files=("pkg/a.py",), verification_command=VERIFY),),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    log.emit("run_started", run_id="run-1", goal="add feature x")
    log.emit("dispatch", node_id="a", attempt=1, route_id="cc/claude-sonnet-5", capacity_class="x")
    log.emit("terminal", node_id="a", attempt=1, ok=True, duration_seconds=2.0)
    log.emit("verify", node_id="a", ok=True, command=list(VERIFY), exit_code=0)
    log.emit("integrate", ok=True, commits=[INTEGRATION], ref=INTEGRATION, commit=INTEGRATION)
    log.emit("barrier", name="integration", ok=True)
    log.emit("controller", state="REVIEW_INDEPENDENCE", level="family", reviewer_route="x")
    if review is not None:
        (run_dir / "review.json").write_text(json.dumps(review))
    log.emit("run_finished", outcome=outcome, reason="done", integration_ref=INTEGRATION)
    write_run_receipt(run_dir)
    return run_dir


class FakeRunner:
    def __init__(self, handlers: dict[tuple[str, ...], CommandResult] | None = None) -> None:
        self.calls: list[list[str]] = []
        #: the ``timeout`` each call was made with (``None``: the runner's own default),
        #: aligned with ``calls``; the real ``run_command`` takes the same keyword
        self.timeouts: list[float | None] = []
        self.handlers = handlers or {}

        self._remote_refs: dict[str, str] = {}

    def __call__(
        self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
    ) -> CommandResult:
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        for prefix, result in self.handlers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return result
        if list(argv) == ["git", "rev-parse", "HEAD"]:
            return CommandResult(0, INTEGRATION + "\n")
        if argv[:3] == ["git", "remote", "get-url"]:
            return CommandResult(0, "https://github.com/mrnicholasbcarter-code/verdict-core.git\n")
        if argv[:3] == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        if argv[:3] == ["gh", "pr", "create"]:
            return CommandResult(0, PR_URL + "\n")
        if argv[:2] == ["git", "push"]:
            spec = argv[-1]
            if ":" in spec:
                local, remote_ref = spec.split(":", 1)
                self._remote_refs[remote_ref] = local.lstrip("+")
            return CommandResult(0, "")
        if argv and argv[0] == "git" and "ls-remote" in argv[:5]:
            ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
            sha = self._remote_refs.get(ref_arg, "")
            return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
        return CommandResult(0, "")

    @property
    def mutating(self) -> list[list[str]]:
        return [
            c for c in self.calls if c[:2] == ["git", "push"] or c[:3] == ["gh", "pr", "create"]
        ]


def _request(run_dir: Path, **kw: Any) -> DeliverRunRequest:
    # These historical publisher fixtures intentionally exercise manual-unbound delivery.
    kw.setdefault("manual_unbound", True)
    return DeliverRunRequest(run_dir=run_dir, issue_number=1269, issue_title="Deliver it!", **kw)


@pytest.fixture(autouse=True)
def _fake_binding_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy unit fixtures read an empty, readable binding store (confirmed absent)."""
    from verdict.orchestration import deliver_service as _ds

    monkeypatch.setattr(_ds, "DEFAULT_READ_RUN_BINDING", lambda _run: None)
    monkeypatch.setattr(_ds.DeliveryWorktree, "_has_holder", lambda self: False)


def _clock() -> datetime:
    return FIXED


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_ineligible_run_is_refused_without_commands(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, outcome="BLOCKED")
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "run_not_complete"
    assert not outcome.ok
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


def test_failed_review_is_refused_with_gate_reason(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path, review=None)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "review_failed"
    assert runner.calls == []


def test_dry_run_returns_rendered_plan_and_runs_nothing(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir, dry_run=True), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DRY_RUN
    assert outcome.ok
    assert outcome.branch == BRANCH
    assert outcome.base_branch == "main"
    assert outcome.title.startswith("verdict: ")
    assert "Refs #1269" in outcome.body
    assert outcome.pr_url == ""
    assert runner.mutating == []
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


def test_dry_run_runs_no_command_and_never_reaches_the_worktree_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service

    def unreachable(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the worktree check must not run on a dry run")

    monkeypatch.setattr(deliver_service, "_check_worktree", unreachable)
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir, dry_run=True), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DRY_RUN
    assert runner.calls == []


def test_successful_deliver_returns_url_and_writes_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED
    assert outcome.pr_url == PR_URL
    assert outcome.branch == BRANCH
    assert outcome.created
    assert outcome.delivered_at == "2026-11-26T12:00:00Z"
    assert len(runner.mutating) == 2
    lease = f"--force-with-lease=refs/heads/{BRANCH}:"  # create-only: the branch must not exist
    assert ["git", "push", lease, "origin", f"{INTEGRATION}:refs/heads/{BRANCH}"] in runner.calls

    record = read_delivery_record(run_dir)
    assert record is not None
    assert record.pr_url == PR_URL
    assert record.branch == BRANCH
    assert record.delivered_at == "2026-11-26T12:00:00Z"
    assert record.run_id == "run-1"
    assert record.issue_number == 1269
    assert outcome.record_path == run_dir / DELIVERY_FILE
    digest = (run_dir / DELIVERY_DIGEST_FILE).read_text().strip()
    assert digest == "sha256:" + _sha(run_dir / DELIVERY_FILE)


def test_lost_create_response_does_not_create_again(tmp_path: Path) -> None:
    request = _request(_make_run(tmp_path))
    remote_prs: list[str] = []

    class LostResponse(FakeRunner):
        def __call__(
            self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if list(argv[:3]) == ["gh", "pr", "create"]:
                remote_prs.append(PR_URL)  # GitHub applied the effect before the response was lost.
                return CommandResult(124, "", "response timed out")
            return super().__call__(argv, cwd)

    first = deliver_run(request, runner=LostResponse(), clock=_clock)
    second = deliver_run(request, runner=LostResponse(), clock=_clock)
    assert remote_prs == [PR_URL]
    assert first.reason == second.reason == "creation_unconfirmed"
    assert not second.ok and not (request.run_dir / DELIVERY_FILE).exists()


def test_crash_after_reservation_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_publish

    request = _request(_make_run(tmp_path))

    def crash(*args: Any, **kwargs: Any) -> None:
        raise SystemExit("stopped before send")

    with monkeypatch.context() as patch:
        patch.setattr(deliver_publish, "create_draft_pr", crash)
        with pytest.raises(SystemExit, match="before send"):
            deliver_run(request, runner=FakeRunner())
    retry = FakeRunner()
    assert deliver_run(request, runner=retry).reason == "creation_unconfirmed"
    assert not retry.mutating


def test_resume_recovers_only_linked_draft(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    request = _request(run_dir)
    captured: list[str] = []

    class LostResponse(FakeRunner):
        def __call__(
            self, argv: Sequence[str], cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if list(argv[:3]) == ["gh", "pr", "create"]:
                captured.append(Path(argv[argv.index("--body-file") + 1]).read_text())
                return CommandResult(1, "", "lost response")
            return super().__call__(argv, cwd, timeout=timeout)

    assert deliver_run(request, runner=LostResponse()).reason == "creation_unconfirmed"
    row = dict(url=PR_URL, state="OPEN", isDraft=True, headRefOid=INTEGRATION, body="unrelated")
    linked = dict(row, body=captured[0])
    for rows, expected in [
        ([row], False),
        ([linked, dict(linked, state="CLOSED")], False),
        ([row] * 99 + [linked], False),  # lookup cap reached: uniqueness is unknown
        ([row, linked], True),
    ]:
        runner = FakeRunner({("gh", "pr", "list"): CommandResult(0, json.dumps(rows))})
        outcome = deliver_run(request, runner=runner)
        assert outcome.ok is expected
        assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
        if expected:
            assert outcome.pr_url == PR_URL and not outcome.created
        else:
            assert outcome.reason == "creation_unconfirmed"


def test_second_deliver_is_idempotent(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    first = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    second_runner = FakeRunner()
    second = deliver_run(
        _request(run_dir),
        runner=second_runner,
        clock=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert second.status is DeliverStatus.ALREADY_DELIVERED
    assert second.ok
    assert second.pr_url == first.pr_url == PR_URL
    assert second.delivered_at == first.delivered_at
    assert second_runner.calls == []


def test_publisher_error_fails_without_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(
        handlers={("git", "push"): CommandResult(1, "", "remote: rejected by vgate")}
    )
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "push_failed"
    assert not outcome.ok
    assert "vgate" in outcome.message
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()


def _assert_worktree_refused(run_dir: Path, outcome: DeliverOutcome, runner: FakeRunner) -> None:
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "worktree_not_at_integration_commit"
    assert not outcome.ok
    assert outcome.title
    assert outcome.body
    assert not any(c[:2] == ["git", "push"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)
    assert runner.mutating == []
    assert not (run_dir / DELIVERY_FILE).exists()
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()


def test_worktree_at_another_commit_fails_without_push_pr_or_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(handlers={("git", "rev-parse", "HEAD"): CommandResult(0, "f" * 40 + "\n")})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    _assert_worktree_refused(run_dir, outcome, runner)


def test_dirty_worktree_fails_without_push_pr_or_record(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(
        handlers={("git", "status", "--porcelain"): CommandResult(0, " M verdict/a.py\n")}
    )
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    _assert_worktree_refused(run_dir, outcome, runner)


def test_worktree_check_commands_come_before_the_push(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED
    head = runner.calls.index(["git", "rev-parse", "HEAD"])
    status = next(
        i for i, c in enumerate(runner.calls) if c[:3] == ["git", "status", "--porcelain"]
    )
    push = next(i for i, c in enumerate(runner.calls) if c[:2] == ["git", "push"])
    assert head < status < push


def test_unauthenticated_gh_fails_with_publisher_reason(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner(handlers={("gh", "auth", "status"): CommandResult(1, "", "not logged in")})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "gh_unauthenticated"
    assert runner.mutating == []
    assert not (run_dir / DELIVERY_FILE).exists()


def test_failure_before_create_can_be_retried(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    bad = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(1, "", "boom")})
    assert deliver_run(_request(run_dir), runner=bad, clock=_clock).status is DeliverStatus.FAILED
    good = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert good.status is DeliverStatus.DELIVERED


def test_receipt_and_events_are_byte_identical(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    before = {n: (run_dir / n).read_bytes() for n in ("events.jsonl", "receipt.json")}
    deliver_run(_request(run_dir, dry_run=True), runner=FakeRunner(), clock=_clock)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    after = {n: (run_dir / n).read_bytes() for n in before}
    assert before == after


def test_delivered_run_still_verifies_receipt(tmp_path: Path) -> None:
    from verdict.orchestration.receipt import verify_run_receipt

    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert verify_run_receipt(run_dir, repair=False) == []


def test_tampered_delivery_record_fails_closed(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    path = run_dir / DELIVERY_FILE
    path.write_text(path.read_text().replace(PR_URL, "https://example.com/pull/1"))
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "delivery_record_invalid"
    assert runner.calls == []


def test_record_for_another_issue_is_a_mismatch(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    runner = FakeRunner()
    other = DeliverRunRequest(run_dir=run_dir, issue_number=5, issue_title="x")
    outcome = deliver_run(other, runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "delivery_record_mismatch"
    assert outcome.pr_url == PR_URL
    assert runner.calls == []


def test_record_write_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration import deliver_service

    def boom(run_dir: Path, record: object) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr(deliver_service, "write_delivery_record", boom)
    run_dir = _make_run(tmp_path)
    outcome = deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "record_write_failed"
    assert outcome.pr_url == PR_URL


def test_to_dict_is_json_serializable_for_every_status(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    outcomes: list[DeliverOutcome] = [
        deliver_run(_request(run_dir, dry_run=True), runner=FakeRunner(), clock=_clock),
        deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock),
        deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock),
        deliver_run(_request(tmp_path / "missing"), runner=FakeRunner(), clock=_clock),
    ]
    statuses = [json.loads(json.dumps(o.to_dict()))["status"] for o in outcomes]
    assert statuses == ["dry_run", "delivered", "already_delivered", "refused"]
    delivered = outcomes[1].to_dict()
    assert delivered["pr_url"] == PR_URL
    assert delivered["record_path"] == str(run_dir / DELIVERY_FILE)
    assert delivered["ok"] is True


def test_default_runner_is_used_when_none_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import deliver_service

    seen = FakeRunner()
    monkeypatch.setattr(deliver_service, "run_command", seen)
    run_dir = _make_run(tmp_path)
    push_dir = tmp_path / "pushdir"
    push_dir.mkdir()
    outcome = deliver_run(
        _request(run_dir, repo_dir=push_dir), clock=_clock, holder_scan=lambda _p: False
    )
    assert outcome.status is DeliverStatus.DELIVERED
    assert seen.calls
    # only the push carries the push timeout; every other command keeps the runner's default
    pushes = [t for c, t in zip(seen.calls, seen.timeouts, strict=True) if c[:2] == ["git", "push"]]
    assert pushes == [DEFAULT_PUSH_TIMEOUT_S]
    assert all(
        t is None
        for c, t in zip(seen.calls, seen.timeouts, strict=True)
        if c[:2] != ["git", "push"]
    )


# --- F10: a stored record is bound to this run, not only to the issue number --------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "run-from-somewhere-else"),
        ("integration_commit", "f" * 40),
        ("receipt_digest", "sha256:" + "0" * 64),
        ("events_digest", "sha256:" + "1" * 64),
        ("receipt_digest", ""),  # an old or hand-made record that carries no digest
    ],
)
def test_record_copied_from_another_run_of_the_same_issue_is_a_mismatch(
    tmp_path: Path, field: str, value: str
) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    record = read_delivery_record(run_dir)
    assert record is not None
    # a perfectly valid json + digest pair, for the right issue, but not for this run
    write_delivery_record(run_dir, replace(record, **{field: value}))
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert not outcome.ok
    assert outcome.reason == "delivery_record_mismatch"
    assert field in outcome.message
    assert outcome.pr_url == PR_URL
    assert runner.calls == []


def test_record_that_matches_this_run_is_still_already_delivered(tmp_path: Path) -> None:
    run_dir = _make_run(tmp_path)
    deliver_run(_request(run_dir), runner=FakeRunner(), clock=_clock)
    runner = FakeRunner()
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.ALREADY_DELIVERED
    assert runner.calls == []


# --- F1: the library entry refuses a deadline that is not a finite positive number ---------


@pytest.mark.parametrize("deadline", [math.nan, math.inf, -math.inf, 0.0, -5.0])
@pytest.mark.parametrize("dry_run", [False, True])
def test_unbounded_or_zero_ci_deadline_is_refused_before_any_command(
    tmp_path: Path, deadline: float, dry_run: bool
) -> None:
    run_dir = _make_run(tmp_path)
    runner = FakeRunner()
    outcome = deliver_run(
        _request(run_dir, ci_deadline_s=deadline, dry_run=dry_run), runner=runner, clock=_clock
    )
    assert outcome.status is DeliverStatus.REFUSED
    assert outcome.reason == "invalid_request"
    assert "deadline" in outcome.message
    assert runner.calls == []
    assert not (run_dir / DELIVERY_FILE).exists()


# --- F4: an open pull request that is already ready is never reused as a draft -------------


def test_open_pr_that_is_already_ready_fails_with_pr_not_draft_and_is_not_recorded(
    tmp_path: Path,
) -> None:
    run_dir = _make_run(tmp_path)
    ready_pr = json.dumps([{"number": 3, "url": PR_URL, "isDraft": False}])
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(0, ready_pr)})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.FAILED
    assert outcome.reason == "pr_not_draft"
    assert outcome.ready is False
    assert not (run_dir / DELIVERY_FILE).exists()  # nothing claims ready=False for a ready PR
    assert not (run_dir / DELIVERY_DIGEST_FILE).exists()
    assert not any(c[:3] == ["gh", "pr", "ready"] or c[:2] == ["gh", "api"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_ready_pr_without_record_is_adopted(tmp_path: Path) -> None:
    """An interrupted delivery whose PR was already ready is adopted, not refused."""
    run_dir = _make_run(tmp_path)
    row = json.dumps([{"number": 77, "url": PR_URL, "isDraft": False, "headRefOid": INTEGRATION}])
    runner = FakeRunner(handlers={("gh", "pr", "list"): CommandResult(0, row)})
    outcome = deliver_run(_request(run_dir), runner=runner, clock=_clock)
    assert outcome.status is DeliverStatus.DELIVERED
    assert outcome.ready is True
    assert outcome.ready_reason == "adopted_ready_pr"
    record = read_delivery_record(run_dir)
    assert record.ready is True
    assert record.ready_reason == "adopted_ready_pr"
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in runner.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c in runner.calls)


def test_push_from_keeps_the_checkout_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    root = tmp_path / "explicit"
    root.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "t@example.org"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(root), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "one"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/acme/repo.git"],
        check=True,
    )
    # Separate linked worktree (isolated from origin_root and cwd) dirtied with untracked file.
    wt_sep = tmp_path / "separate-wt"
    subprocess.run(
        ["git", "-C", str(root), "worktree", "add", "--detach", str(wt_sep), "HEAD"],
        check=True,
        capture_output=True,
    )
    (wt_sep / "dirty.txt").write_text("dirty\n")
    run_dir = _make_run(tmp_path)
    home = tmp_path / "vh"
    monkeypatch.setenv("VERDICT_HOME", str(home))

    # Separate clean worktree at wrong commit / dirty -> worktree_not_at_integration_commit
    outcome = deliver_run(
        _request(
            run_dir, repo_dir=wt_sep, repo_root=root, manual_unbound=True, run_ready_gate=False
        ),
        runner=None,
        clock=_clock,
    )
    assert outcome.status is DeliverStatus.FAILED, outcome
    assert outcome.reason == "worktree_not_at_integration_commit", outcome
    assert not (run_dir / DELIVERY_FILE).exists()
    assert (wt_sep / "dirty.txt").is_file()

    # Protected main checkout itself and symlink alias -> push_worktree_not_isolated before gate/push
    monkeypatch.chdir(tmp_path)  # cwd outside protected root
    for target in (root,):
        out2 = deliver_run(
            _request(
                run_dir, repo_dir=target, repo_root=root, manual_unbound=True, run_ready_gate=False
            ),
            runner=FakeRunner(),
            clock=_clock,
        )
        assert out2.reason == "push_worktree_not_isolated", out2
    link = tmp_path / "alias-link"
    link.symlink_to(wt_sep, target_is_directory=True)
    out3 = deliver_run(
        _request(run_dir, repo_dir=link, repo_root=root, manual_unbound=True, run_ready_gate=False),
        runner=FakeRunner(),
        clock=_clock,
    )
    assert out3.reason == "push_worktree_not_isolated", out3


def test_run_directory_outside_a_checkout_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    root = tmp_path / "src-checkout"
    root.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "t@example.org"],
        ["config", "user.name", "t"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run(["git", "-C", str(root), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "one"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://github.com/acme/repo.git"],
        check=True,
    )
    outside = tmp_path / "outside-runs"
    outside.mkdir()
    monkeypatch.chdir(tmp_path)
    run_dir = _make_run(outside)
    events = run_dir / "events.jsonl"
    events.write_text(events.read_text().replace(INTEGRATION, sha))
    from verdict.orchestration.receipt import write_run_receipt as _wr

    _wr(run_dir)
    home = tmp_path / "vh2"
    monkeypatch.setenv("VERDICT_HOME", str(home))

    refs: dict[str, str] = {}

    class LocalGitRunner:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def __call__(self, argv, cwd, *, timeout=None):
            self.calls.append(list(argv))
            if "push" in argv[:5] and argv[0] == "git":
                spec = argv[-1]
                if ":" in spec:
                    local, rr = spec.split(":", 1)
                    refs[rr] = local.lstrip("+")
                return CommandResult(0, "")
            if "ls-remote" in argv[:5] and argv[0] == "git":
                ref_arg = next((a for a in reversed(argv) if a.startswith("refs/heads/")), "")
                sha = refs.get(ref_arg, "")
                return CommandResult(0, f"{sha}\t{ref_arg}\n" if sha else "")
            if argv and argv[0] == "gh":
                if argv[:3] == ["gh", "pr", "list"]:
                    return CommandResult(0, "[]")
                if argv[:3] == ["gh", "pr", "create"]:
                    return CommandResult(0, "https://github.com/acme/repo/pull/9\n")
                return CommandResult(0, "{}")
            proc = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
            return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    runner = LocalGitRunner()
    outcome = deliver_run(
        DeliverRunRequest(
            run_dir=run_dir,
            issue_number=1269,
            issue_title="outside",
            manual_unbound=True,
            repo_root=root,
            run_ready_gate=False,
        ),
        runner=runner,
        clock=_clock,
        holder_scan=lambda _p: False,
    )
    assert outcome.status is DeliverStatus.DELIVERED, outcome
    record = read_delivery_record(run_dir)
    assert record is not None and record.repository == "acme/repo"
    assert record.binding == "manual_unbound"
    status_out = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status_out == ""
    assert not (root / ".verdict").exists()


def _origin_repo(tmp_path: Path, name: str, url: str) -> Path:
    import subprocess

    r = tmp_path / name
    r.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.email", "t@e.org"], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.name", "t"], check=True)
    (r / "f").write_text("x")
    subprocess.run(["git", "-C", str(r), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-qm", "i"], check=True)
    subprocess.run(["git", "-C", str(r), "remote", "add", "origin", url], check=True)
    return r


def test_repository_changed_between_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "repo-a", "https://github.com/acme/repo.git")
    repo_b = _origin_repo(tmp_path, "repo-b", "https://github.com/other/repo.git")
    # Align run integration commit to repo_a HEAD sha
    import subprocess as _sp

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)
    # Fake runner returns repo_a sha for HEAD checks and origin for get-url
    runner = FakeRunner()

    def make_run(sha_val: str, origin_url: str) -> Any:
        class _R(FakeRunner):
            def __call__(
                self, argv: Any, cwd: Path | None, *, timeout: float | None = None
            ) -> CommandResult:
                if list(argv[:3]) == ["git", "remote", "get-url"] or "get-url" in list(argv)[:6]:
                    return CommandResult(0, origin_url + "\n")
                if list(argv) == ["git", "rev-parse", "HEAD"]:
                    return CommandResult(0, sha_val + "\n")
                return super().__call__(argv, cwd, timeout=timeout)

        return _R()

    home = tmp_path / "vh"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=make_run(sha_a, "https://github.com/acme/repo.git"),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    # Second attempt: origin changed to another repository (request repository omitted)
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=make_run(sha_a, "https://github.com/other/repo.git"),
        clock=_clock,
    )
    assert second.reason == "delivery_record_mismatch", second
    assert second.status is not DeliverStatus.DELIVERED


def test_initial_validation_mismatch_is_run_repository_mismatch_never_origin_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    repo = tmp_path / "realrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "https://github.com/OriginOwner/OriginRepo.git",
        ],
        check=True,
    )
    run_dir = _make_run(tmp_path)
    outcome = deliver_run(
        _request(run_dir, repo_root=repo, repository="OtherOwner/OtherRepo", manual_unbound=True),
        runner=FakeRunner(),
        clock=_clock,
    )
    assert outcome.reason == "run_repository_mismatch", outcome
    assert outcome.reason != "origin_changed"


def test_stored_record_mismatch_is_delivery_record_mismatch_never_origin_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "st-a", "https://github.com/acme/repo.git")
    repo_b = _origin_repo(tmp_path, "st-b", "https://github.com/changed-origin/repo.git")
    import subprocess as _sp

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)

    class _R(FakeRunner):
        sha = sha_a
        origin = "https://github.com/acme/repo.git"

        def __call__(
            self, argv: Any, cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if "get-url" in list(argv)[:6]:
                return CommandResult(0, self.origin + "\n")
            if list(argv) == ["git", "rev-parse", "HEAD"]:
                return CommandResult(0, self.sha + "\n")
            return super().__call__(argv, cwd, timeout=timeout)

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh2"))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    r2 = _R()
    r2.origin = "https://github.com/changed-origin/repo.git"
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=r2,
        clock=_clock,
    )
    assert second.reason == "delivery_record_mismatch", second
    assert second.reason != "origin_changed"


def test_ssh_userinfo_rules(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError

    for url, bad in (
        ("ssh://git@github.com/a/b", False),
        ("ssh://git:FAKE@github.com/a/b", True),
        ("ssh://other@github.com/a/b", True),
        ("git@github.com:a/b", False),
    ):
        r = tmp_path / ("u" + str(abs(hash(url))))
        subprocess.run(["git", "init", "-q", str(r)], check=True)
        subprocess.run(["git", "-C", str(r), "remote", "add", "origin", url], check=True)
        if bad:
            with pytest.raises(OriginResolutionError) as exc:
                resolve_origin(r)
            assert exc.value.code == "origin_credentials_in_url"
        else:
            assert resolve_origin(r).repository == "a/b"


def test_credential_on_another_host_is_refused(tmp_path: Path) -> None:
    import subprocess

    from verdict.repository_identity import OriginResolutionError

    r = tmp_path / "otherhost"
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    subprocess.run(
        ["git", "-C", str(r), "remote", "add", "origin", "https://u:fakepass@gitlab.example/a/b"],
        check=True,
    )
    with pytest.raises(OriginResolutionError) as exc:
        resolve_origin(r)
    assert exc.value.code == "origin_credentials_in_url"


def test_record_repository_compared_without_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_a = _origin_repo(tmp_path, "case-a", "https://github.com/Acme/Repo.git")
    repo_b = _origin_repo(tmp_path, "case-b", "https://github.com/acme/repo.git")
    import subprocess as _sp

    from verdict.orchestration.receipt import write_run_receipt as _wr

    sha_a = _sp.run(
        ["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    run_dir = _make_run(tmp_path)
    (run_dir / "events.jsonl").write_text(
        (run_dir / "events.jsonl").read_text().replace(INTEGRATION, sha_a)
    )
    _wr(run_dir)

    class _R(FakeRunner):
        def __call__(
            self, argv: Any, cwd: Path | None, *, timeout: float | None = None
        ) -> CommandResult:
            if "get-url" in list(argv)[:6]:
                return CommandResult(0, "https://github.com/Acme/Repo.git\n")
            if list(argv) == ["git", "rev-parse", "HEAD"]:
                return CommandResult(0, sha_a + "\n")
            return super().__call__(argv, cwd, timeout=timeout)

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh3"))
    first = deliver_run(
        _request(run_dir, repo_root=repo_a, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    assert first.status is DeliverStatus.DELIVERED, first
    second = deliver_run(
        _request(run_dir, repo_root=repo_b, manual_unbound=True, run_ready_gate=False),
        runner=_R(),
        clock=_clock,
    )
    assert second.status is DeliverStatus.ALREADY_DELIVERED, second
    assert second.reason != "delivery_record_mismatch"


def test_home_key_is_case_insensitive() -> None:
    from verdict.repository_identity import resolve_origin

    def runner(argv, cwd):
        if "--push" in argv:
            return type("R", (), {"returncode": 0, "stdout": b"git@github.com:Acme/Proj.git\n"})()
        return type("R", (), {"returncode": 0, "stdout": b"https://github.com/acme/proj.git\n"})()

    import tempfile

    with tempfile.TemporaryDirectory() as d:
        a = resolve_origin(Path(d), runner=runner)
        b = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/proj.git\n"}
            )(),
        )
        assert a.key == b.key


def test_different_names_are_different_repositories() -> None:
    import tempfile

    from verdict.repository_identity import resolve_origin

    with tempfile.TemporaryDirectory() as d:
        one = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/repo-one.git\n"}
            )(),
        )
        two = resolve_origin(
            Path(d),
            runner=lambda argv, cwd, **k: type(
                "R", (), {"returncode": 0, "stdout": b"https://github.com/acme/repo-two.git\n"}
            )(),
        )
        assert one.repository != two.repository
        assert one.key != two.key
