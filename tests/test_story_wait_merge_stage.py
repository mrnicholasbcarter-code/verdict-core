"""WAIT_MERGE stage: observe an external merge of the exact recorded head."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from story_run_helpers import completed_events

from verdict.orchestration import merge_origin
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_publish import CommandResult
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    DELIVERY_SCHEMA,
    DeliverOutcome,
    DeliverStatus,
)
from verdict.orchestration.run import GoldenRunResult
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageResult, advance, clear_block
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState, transition
from verdict.story_run import (
    build_ports,
    make_closeout_port,
    make_deliver_port,
    make_execute_port,
    make_plan_port,
    make_verify_port,
    make_wait_checks_port,
    make_wait_merge_port,
)

DIGEST = "b" * 64
HEAD = "f" * 40
MERGE = "c" * 40
OTHER = "a" * 40
APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "observe merge"),),
)
PR_URL = "https://github.com/acme/widgets/pull/99"
BRANCH = "verdict/issue-42"


def _graph() -> WorkGraph:
    return WorkGraph(
        goal="implement the approved widget story",
        nodes=(
            WorkNode(
                "widget",
                "Implement the approved widget change",
                owned_files=("pkg/widget.py",),
                verification_command=("python", "-m", "pytest", "tests/test_widget.py"),
            ),
        ),
    )


def _init_repo(path: Path) -> None:
    path.mkdir()
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/acme/widgets.git"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)


class FakeIntake:
    def __init__(self, repository: str) -> None:
        self.repository = repository

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
            "labels": [],
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        authorize()
        return {"status": "accepted"}


def _plan_deps() -> dict[str, Any]:
    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "planner": lambda _ctx: _graph(),
    }


def _execute_deps() -> dict[str, Any]:
    def _runner(**kwargs: Any) -> GoldenRunResult:
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = run_dir / "receipt.json"
        (run_dir / "events.jsonl").write_text(completed_events(HEAD))
        receipt_path.write_text(
            json.dumps(
                {
                    "schema": "verdict.receipt.v1",
                    "run_id": kwargs["run_id"],
                    "claimed_outcome": "COMPLETE",
                    "events_digest": "sha256:" + ("c" * 64),
                    "integration": {"ok": True},
                    "review": {"status": "PASS"},
                }
            )
        )
        return GoldenRunResult(run_dir, "COMPLETE", "ok", receipt_path)

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "runner": _runner,
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }


def _verify_deps() -> dict[str, Any]:
    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "receipt_verifier": lambda *_args: [],
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
    }


def _write_delivery(run_dir: Path, *, story_id: str, pr_url: str = PR_URL) -> None:
    payload = {
        "schema": DELIVERY_SCHEMA,
        "run_id": story_id,
        "issue_number": 42,
        "pr_url": pr_url,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": HEAD,
        "receipt_digest": "sha256:"
        + hashlib.sha256((run_dir / "receipt.json").read_bytes()).hexdigest(),
        "events_digest": "sha256:"
        + hashlib.sha256((run_dir / "events.jsonl").read_bytes()).hexdigest(),
        "delivered_at": "2026-12-25T00:00:00Z",
        "created": True,
        "ready": True,
        "binding": "bound",
        "repository": "acme/widgets",
    }
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    (run_dir / DELIVERY_FILE).write_bytes(raw)
    (run_dir / DELIVERY_DIGEST_FILE).write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )


def _deliver_deps() -> dict[str, Any]:
    def _deliverer(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        binding = read_run_binding(Path(request.run_dir).name)
        if binding is None:
            return DeliverOutcome(
                DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
            )
        _write_delivery(Path(request.run_dir), story_id=Path(request.run_dir).name)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            pr_url=PR_URL,
            branch=BRANCH,
            integration_commit=HEAD,
            run_id=Path(request.run_dir).name,
            created=True,
            ready=True,
        )

    return {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "deliverer": _deliverer,
    }


def _observe_deps(**overrides: Any) -> dict[str, Any]:
    deps: dict[str, Any] = {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "pr_reader": lambda _pr_url: {
            "state": "OPEN",
            "head_sha": HEAD,
            "url": PR_URL,
            "is_draft": True,
            "base_branch": "main",
            "repository": "acme/widgets",
        },
        "check_reader": lambda _head: {
            "state": "green",
            "head_sha": HEAD,
            "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
        },
        "base_checker": lambda _commit, _base: True,
    }
    deps.update(overrides)
    return deps


def _start_merge_wait(ctx: Any) -> StageResult:
    return StageResult(
        StoryEvent.MERGE_WAIT_STARTED,
        {
            "repository": ctx.identity.repository,
            "base_branch": "main",
            "head": HEAD,
            "consumed_head": HEAD,
            "pr_url": PR_URL,
        },
    )


_start_merge_wait_now = _start_merge_wait


def _drive(
    repo: Path,
    home: Path,
    *,
    merge_port: Any | None = None,
    merge_overrides: dict[str, Any] | None = None,
    stop_at: StoryState = StoryState.WAIT_MERGE,
) -> tuple[Any, StageLedger]:
    identity = resolve_repository(repo)
    plan_port = make_plan_port(root=repo, home=home, issue=42, deps=_plan_deps())
    execute_port = make_execute_port(root=repo, home=home, issue=42, deps=_execute_deps())
    verify_port = make_verify_port(root=repo, home=home, issue=42, deps=_verify_deps())
    deliver_port = make_deliver_port(root=repo, home=home, issue=42, deps=_deliver_deps())
    wait_port = make_wait_checks_port(root=repo, home=home, issue=42, deps=_observe_deps())
    if merge_port is None:
        merge_port = make_wait_merge_port(
            root=repo, home=home, issue=42, deps=_observe_deps(**(merge_overrides or {}))
        )

    closeout_port = make_closeout_port(root=repo, home=home, issue=42, deps=_observe_deps())

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

    def dispatch(ctx: Any) -> StageResult | None:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {})
        if ctx.state is StoryState.WAIT_APPROVAL:
            return StageResult(
                StoryEvent.DESIGN_APPROVED,
                {"merge_sha": APPROVAL.merge_sha, "design_digest": APPROVAL.design_digest},
            )
        if ctx.state is StoryState.PLAN:
            return plan_port(ctx)
        if ctx.state is StoryState.EXECUTE:
            return execute_port(ctx)
        if ctx.state is StoryState.VERIFY:
            return verify_port(ctx)
        if ctx.state is StoryState.DELIVER:
            return deliver_port(ctx)
        if ctx.state is StoryState.WAIT_CHECKS:
            return wait_port(ctx)
        if ctx.state is StoryState.READY:
            return _start_merge_wait_now(ctx)
        if ctx.state is StoryState.WAIT_MERGE:
            return merge_port(ctx)
        if ctx.state is StoryState.CLOSEOUT:
            return closeout_port(ctx)
        return None

    stages: dict[StoryState, Any] = {
        StoryState.WAIT_APPROVAL: dispatch,
        StoryState.PLAN: dispatch,
        StoryState.EXECUTE: dispatch,
        StoryState.VERIFY: dispatch,
        StoryState.DELIVER: dispatch,
        StoryState.WAIT_CHECKS: dispatch,
        StoryState.READY: dispatch,
        StoryState.WAIT_MERGE: dispatch,
        StoryState.CLOSEOUT: dispatch,
    }
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=dispatch,
        stages=stages,
    )
    result = None
    for _ in range(18):
        result = advance(repo, 42, ports=ports)
        if result.state in {stop_at, StoryState.BLOCKED, StoryState.FAILED, StoryState.CLOSEOUT}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    return result, ledger


def test_live_specify_installs_wait_merge_instead_of_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    ports = build_ports(
        5, home=tmp_path / "verdict-home", root=repo, live_specify=True, live_deps_override={}
    )
    wait_merge = ports.stage(StoryState.WAIT_MERGE)
    assert not isinstance(wait_merge, NotInstalled)
    assert callable(wait_merge)
    assert ports.budget_ceilings["wait_merge"] >= 8


def test_wait_merge_holds_while_pull_request_is_open(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    result, ledger = _drive(repo, home, stop_at=StoryState.WAIT_MERGE)
    assert result.state is StoryState.WAIT_MERGE
    assert not any(
        entry.kind == "transition" and entry.fields.get("event") == "merge_observed"
        for entry in ledger.fold()
    )
    second, ledger = _drive(repo, home, stop_at=StoryState.WAIT_MERGE)
    assert second.state is StoryState.WAIT_MERGE
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


def test_wait_merge_records_external_merge_of_recorded_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    result, ledger = _drive(
        repo,
        home,
        merge_overrides={
            "merge_reader": lambda _pr_url: {
                "state": "MERGED",
                "head_sha": HEAD,
                "url": PR_URL,
                "base_branch": "main",
                "repository": "acme/widgets",
                "merge_commit": MERGE,
            }
        },
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is StoryState.CLOSEOUT
    observed = next(entry for entry in ledger.fold() if entry.kind == "merge_observed")
    assert observed.fields["head"] == HEAD
    assert observed.fields["consumed_head"] == HEAD
    assert observed.fields["merge_commit"] == MERGE
    assert observed.fields["merge_commit_on_base"] is True
    assert observed.fields["base_branch"] == "main"


def _repaired(ctx: Any) -> StageResult:
    """READY after a CI repair: the head is newer than the delivery record's commit."""
    started = _start_merge_wait(ctx)
    return replace(started, evidence={**started.evidence, "head": OTHER, "consumed_head": OTHER})


@pytest.mark.parametrize(
    ("live", "state"),
    [({}, StoryState.CLOSEOUT)]
    + [
        ({field: value}, StoryState.BLOCKED)
        for field, value in [
            ("baseRefName", None),
            ("baseRefName", ...),
            ("headRefOid", OTHER),
            ("headRefOid", ...),
            ("url", PR_URL + "0"),
            ("url", ...),
            ("mergeCommit", None),
            ("mergeCommit", ...),
        ]
    ],
)
def test_wait_merge_reads_the_merge_from_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: dict[str, Any], state: StoryState
) -> None:
    """Through the production reader: a field that is null or absent (``...``) is not filled in."""
    answer = {
        "number": 99,
        "url": PR_URL,
        "state": "MERGED",
        "isDraft": False,
        "headRefOid": HEAD,
        "baseRefName": "main",
        "headRefName": BRANCH,
        "headRepository": {"nameWithOwner": "acme/widgets"},
        "mergeCommit": {"oid": MERGE},
    } | live

    def gh(argv: Any, _cwd: Any = None, **_kwargs: Any) -> CommandResult:
        assert list(argv[:3]) == ["gh", "pr", "view"]
        assert argv[argv.index("--repo") + 1] == "acme/widgets" and PR_URL in argv
        asked = argv[argv.index("--json") + 1].split(",")
        return CommandResult(
            0, json.dumps({k: answer.get(k) for k in asked if answer.get(k) is not ...})
        )

    repo = tmp_path / "repo"
    _init_repo(repo)
    result, ledger = _drive(
        repo,
        tmp_path / "home",
        merge_overrides={"pr_reader": None, "runner": gh},
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is state
    observed = [entry for entry in ledger.fold() if entry.kind == "merge_observed"]
    assert len(observed) == (state is StoryState.CLOSEOUT)


def _crash_holding_the_lease(ledger: StageLedger, **observed: Any) -> None:
    """Leave the ledger as a killed owner does, so the next advance is a takeover."""
    fence = max(entry.fence for entry in ledger.fold()) + 1
    ledger.append("lease", {"action": "acquire"}, fence=fence)
    if observed:
        ledger.append("merge_observed", observed, fence=fence)


def test_wait_merge_keeps_the_ready_head_across_takeovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{__name__}._start_merge_wait_now", _repaired)
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    snapshot = {
        "state": "OPEN",
        "head_sha": OTHER,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    overrides = {"merge_reader": lambda _pr_url: dict(snapshot)}
    _result, ledger = _drive(repo, home, merge_overrides=overrides)
    for _ in range(2):
        _crash_holding_the_lease(ledger)
        result, ledger = _drive(repo, home, merge_overrides=overrides)
        assert result.state is StoryState.WAIT_MERGE
    snapshot["state"] = "MERGED"
    _crash_holding_the_lease(ledger)
    result, ledger = _drive(repo, home, merge_overrides=overrides, stop_at=StoryState.CLOSEOUT)
    assert result.state is StoryState.CLOSEOUT
    observed = next(entry for entry in ledger.fold() if entry.kind == "merge_observed")
    assert observed.fields["head"] == OTHER


def test_a_crash_between_the_live_observation_and_its_transition_is_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live port wrote the observation; the owner died on the very next append."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    merged = {"state": "MERGED", "head_sha": HEAD, "url": PR_URL, "base_branch": "main"}
    merged |= {"repository": "acme/widgets", "merge_commit": MERGE}
    live = {"merge_reader": lambda _url: merged}
    append = StageLedger.append

    def die(self: StageLedger, kind: str, fields: dict[str, Any], **kwargs: Any) -> Any:
        if kind == "transition" and fields.get("event") == "merge_observed":
            raise RuntimeError("died before the transition")
        return append(self, kind, fields, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(StageLedger, "append", die)
        with pytest.raises(RuntimeError, match="died before"):
            _drive(repo, home, merge_overrides=live, stop_at=StoryState.CLOSEOUT)
    identity = resolve_repository(repo)
    (path,) = (home / "repos" / identity.key / "lifecycle").rglob("*.jsonl")

    def rows() -> list[dict[str, Any]]:
        entries = [json.loads(line) for line in path.read_text().splitlines()]
        return [entry for entry in entries if entry["kind"] == "merge_observed"]

    recorded = rows()
    assert len(recorded) == 1

    def unread(_ctx: Any) -> StageResult:
        raise AssertionError("the merge was already observed")

    result, _ledger = _drive(repo, home, merge_port=unread, stop_at=StoryState.CLOSEOUT)
    assert result.state is StoryState.CLOSEOUT
    assert rows() == recorded


@pytest.mark.parametrize("deaths", [0, 2])
def test_takeover_replays_a_recorded_merge_without_reading_the_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deaths: int
) -> None:
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    _result, ledger = _drive(repo, home)
    _crash_holding_the_lease(
        ledger,
        state="MERGED",
        repository="acme/widgets",
        base_branch="main",
        pr_url=PR_URL,
        head=HEAD,
        consumed_head=HEAD,
        merge_commit=MERGE,
        merge_commit_on_base=True,
    )

    def unread(_ctx: Any) -> StageResult:
        raise AssertionError("the merge was already observed")

    def die(state: StoryState, event: StoryEvent, *args: Any, **kwargs: Any) -> StoryState:
        if event is StoryEvent.MERGE_OBSERVED:
            raise RuntimeError("died before the transition")
        return transition(state, event, *args, **kwargs)

    for _ in range(deaths):
        with monkeypatch.context() as patch:
            patch.setattr("verdict.story_lifecycle.controller.transition", die)
            with pytest.raises(RuntimeError, match="died before"):
                _drive(repo, home, merge_port=unread)
        _crash_holding_the_lease(ledger)
    result, ledger = _drive(repo, home, merge_port=unread, stop_at=StoryState.CLOSEOUT)
    assert result.state is StoryState.CLOSEOUT
    assert len([entry for entry in ledger.fold() if entry.kind == "merge_observed"]) == 1


@pytest.mark.parametrize(
    "identity",
    [
        pytest.param({"head": HEAD, "consumed_head": HEAD, "pr_url": PR_URL}, id="delivered-head"),
        pytest.param({"consumed_head": HEAD, "pr_url": PR_URL}, id="consumed-delivered-head"),
        pytest.param({"pr_url": PR_URL + "0"}, id="other-pull-request"),
    ],
)
def test_takeover_refuses_a_recorded_merge_that_ready_did_not_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity: dict[str, Any]
) -> None:
    """Replay skips the WAIT_MERGE stage, so the transition guard has to refuse it."""
    monkeypatch.setattr(f"{__name__}._start_merge_wait_now", _repaired)
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    _result, ledger = _drive(repo, home, merge_port=lambda _ctx: None)
    recorded = {
        "state": "MERGED",
        "repository": "acme/widgets",
        "base_branch": "main",
        "head": OTHER,
        "consumed_head": OTHER,
        "merge_commit": MERGE,
        "merge_commit_on_base": True,
    }
    _crash_holding_the_lease(ledger, **{**recorded, **identity})
    result, ledger = _drive(repo, home, stop_at=StoryState.CLOSEOUT)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merged_head_mismatch"
    assert not any(entry.fields.get("to") == "CLOSEOUT" for entry in ledger.fold())


@pytest.mark.parametrize("merged", [True, False])
def test_takeover_rereads_a_merge_recorded_without_its_pull_request(
    tmp_path: Path, merged: bool
) -> None:
    """An older release did not record the URL, so only a fresh read can settle that row."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    _result, ledger = _drive(repo, home)
    recorded = {
        "state": "MERGED",
        "repository": "acme/widgets",
        "base_branch": "main",
        "head": HEAD,
        "consumed_head": HEAD,
        "merge_commit": MERGE,
        "merge_commit_on_base": True,
    }
    _crash_holding_the_lease(ledger, **recorded)
    live = {
        "state": "MERGED",
        "head_sha": HEAD if merged else OTHER,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    overrides = {"merge_reader": lambda _pr_url: live}
    result, ledger = _drive(repo, home, merge_overrides=overrides, stop_at=StoryState.CLOSEOUT)
    assert result.state is (StoryState.CLOSEOUT if merged else StoryState.BLOCKED)
    urls = [e.fields.get("pr_url") for e in ledger.fold() if e.kind == "merge_observed"]
    assert urls == ([None, PR_URL] if merged else [None])


@pytest.mark.parametrize("state", ["MERGED", "OPEN", "CLOSED"])
@pytest.mark.parametrize("url", [PR_URL + "0", None])
def test_wait_merge_rejects_an_answer_about_another_pull_request(
    tmp_path: Path, state: str, url: str | None
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    answer = {
        "state": state,
        "head_sha": HEAD,
        "url": url,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    result, ledger = _drive(
        repo,
        tmp_path / "home",
        merge_overrides={"merge_reader": lambda _pr_url: answer},
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merge_unreadable"
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


def test_wait_merge_rejects_a_replaced_pull_request(tmp_path: Path) -> None:
    """The READY head merged through another pull request does not count."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    first, _ledger = _drive(repo, home)
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / first.story_id
    _write_delivery(run_dir, story_id=first.story_id, pr_url=PR_URL + "0")
    merged = {
        "state": "MERGED",
        "head_sha": HEAD,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    result, ledger = _drive(
        repo,
        home,
        merge_overrides={"merge_reader": lambda _pr_url: merged},
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"


def test_takeover_never_closes_out_a_replaced_pull_request(tmp_path: Path) -> None:
    """The delivery record changed after the merge was recorded but before the story moved."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    first, ledger = _drive(repo, home)
    recorded = {
        "state": "MERGED",
        "repository": "acme/widgets",
        "base_branch": "main",
        "pr_url": PR_URL,
        "head": HEAD,
        "consumed_head": HEAD,
        "merge_commit": MERGE,
        "merge_commit_on_base": True,
    }
    _crash_holding_the_lease(ledger, **recorded)
    run_dir = home / "repos" / resolve_repository(repo).key / "runs" / first.story_id
    _write_delivery(run_dir, story_id=first.story_id, pr_url=PR_URL + "0")
    reads: list[str] = []
    overrides = {"merge_reader": lambda url: reads.append(url)}
    result, _ledger = _drive(repo, home, merge_overrides=overrides, stop_at=StoryState.CLOSEOUT)
    # The merge itself was verified, so the story moves on; closeout refuses the new record.
    assert result.state is StoryState.CLOSEOUT
    result, ledger = _drive(repo, home, merge_overrides=overrides, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"
    assert reads == []


@pytest.mark.parametrize("state", ["OPEN", "CLOSED", "MERGED"])
def test_wait_merge_ignores_an_answer_github_does_not_identify(tmp_path: Path, state: str) -> None:
    """Everything matches except the number, which belongs to another pull request."""
    answer = {"number": 98, "url": PR_URL, "state": state, "headRefOid": HEAD}
    answer |= {"baseRefName": "main", "mergeCommit": {"oid": MERGE}}

    def gh(_argv: Any, _cwd: Any = None, **_kwargs: Any) -> CommandResult:
        return CommandResult(0, json.dumps(answer))

    repo = tmp_path / "repo"
    _init_repo(repo)
    overrides = {"pr_reader": None, "runner": gh}
    result, ledger = _drive(
        repo, tmp_path / "home", merge_overrides=overrides, stop_at=StoryState.BLOCKED
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merge_unreadable"
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


@pytest.mark.parametrize("merged_again", [False, True])
def test_takeover_does_not_replay_a_merge_from_an_ended_wait(
    tmp_path: Path, merged_again: bool
) -> None:
    """A newer wait for the same head reads the pull request again."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    _init_repo(repo)
    _result, ledger = _drive(repo, home)
    fence = ledger.fold()[-1].fence
    merged = {
        "state": "MERGED",
        "repository": "acme/widgets",
        "base_branch": "main",
        "pr_url": PR_URL,
        "head": HEAD,
        "consumed_head": HEAD,
        "merge_commit": MERGE,
        "merge_commit_on_base": True,
    }
    ledger.append("merge_observed", merged, fence=fence)
    ended = {"from": "WAIT_MERGE", "to": "BLOCKED", "event": "block", "reason": "operator_hold"}
    ledger.append("transition", ended, fence=fence)
    identity = resolve_repository(repo)
    ports = Ports(
        FakeIntake(identity.repository), home, lambda _id: None, resolver=resolve_repository
    )
    clear_block(repo, 42, reason="hold lifted", ports=ports)
    result, ledger = _drive(repo, home)
    assert result.state is StoryState.WAIT_MERGE
    waits = [e for e in ledger.fold() if e.fields.get("event") == "merge_wait_started"]
    assert len(waits) == 2
    _crash_holding_the_lease(ledger)
    reads: list[str] = []

    def read(pr_url: str) -> dict[str, Any]:
        reads.append(pr_url)
        return {
            "state": "MERGED" if merged_again else "OPEN",
            "merge_commit": "9" * 40,
            "head_sha": HEAD,
            "url": PR_URL,
            "base_branch": "main",
            "repository": "acme/widgets",
        }

    result, ledger = _drive(repo, home, merge_overrides={"merge_reader": read})
    assert result.state is (StoryState.CLOSEOUT if merged_again else StoryState.WAIT_MERGE)
    assert reads
    commits = [e.fields["merge_commit"] for e in ledger.fold() if e.kind == "merge_observed"]
    assert commits == [MERGE] + ["9" * 40] * merged_again


@pytest.mark.parametrize(
    ("state", "reason"), [("MERGED", "merged_head_mismatch"), ("OPEN", "head_moved")]
)
def test_wait_merge_rejects_the_delivered_head_after_a_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, reason: str
) -> None:
    """Only the READY head counts, never the older one in the delivery record."""
    monkeypatch.setattr(f"{__name__}._start_merge_wait_now", _repaired)
    repo = tmp_path / "repo"
    _init_repo(repo)
    snapshot = {
        "state": state,
        "head_sha": HEAD,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    result, ledger = _drive(
        repo,
        tmp_path / "home",
        merge_overrides={"merge_reader": lambda _pr_url: snapshot},
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == reason
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


def test_wait_merge_follows_the_head_that_ci_repair_made_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delivery record keeps the first commit; READY hands over the repaired head."""
    monkeypatch.setattr(f"{__name__}._start_merge_wait_now", _repaired)
    repo = tmp_path / "repo"
    _init_repo(repo)
    snapshot = {
        "head_sha": OTHER,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
    }
    states = iter(["OPEN", "MERGED"])
    result, _ledger = _drive(
        repo,
        tmp_path / "home",
        merge_overrides={"merge_reader": lambda _pr_url: {**snapshot, "state": next(states)}},
        stop_at=StoryState.CLOSEOUT,
    )
    assert result.state is StoryState.CLOSEOUT


def test_wait_merge_rejects_merge_of_another_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    result, ledger = _drive(
        repo,
        home,
        merge_overrides={
            "merge_reader": lambda _pr_url: {
                "state": "MERGED",
                "head_sha": OTHER,
                "url": PR_URL,
                "base_branch": "main",
                "repository": "acme/widgets",
                "merge_commit": MERGE,
            }
        },
        stop_at=StoryState.BLOCKED,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merged_head_mismatch"
    assert not any(entry.kind == "merge_observed" for entry in ledger.fold())


def test_wait_merge_closed_unmerged_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    result, ledger = _drive(
        repo,
        home,
        merge_overrides={
            "merge_reader": lambda _pr_url: {
                "state": "CLOSED",
                "head_sha": HEAD,
                "url": PR_URL,
                "base_branch": "main",
                "repository": "acme/widgets",
            }
        },
        stop_at=StoryState.BLOCKED,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "pr_closed_unmerged"


def test_wait_merge_missing_delivery_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.WAIT_MERGE)
    assert first.state is StoryState.WAIT_MERGE
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / first.story_id
    (run_dir / DELIVERY_FILE).unlink()
    (run_dir / DELIVERY_DIGEST_FILE).unlink()
    merge_port = make_wait_merge_port(root=repo, home=home, issue=42, deps=_observe_deps())
    result, ledger = _drive(repo, home, merge_port=merge_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "evidence_missing"


def test_wait_merge_stale_approval_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    first, _ledger = _drive(repo, home, stop_at=StoryState.WAIT_MERGE)
    assert first.state is StoryState.WAIT_MERGE
    merge_port = make_wait_merge_port(
        root=repo,
        home=home,
        issue=42,
        deps=_observe_deps(design_checker=lambda **_kwargs: (None, "design_not_approved")),
    )
    result, ledger = _drive(repo, home, merge_port=merge_port, stop_at=StoryState.BLOCKED)
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "design_not_approved"


def test_wait_merge_commit_not_on_base_blocks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    result, ledger = _drive(
        repo,
        home,
        merge_overrides={
            "merge_reader": lambda _pr_url: {
                "state": "MERGED",
                "head_sha": HEAD,
                "url": PR_URL,
                "base_branch": "main",
                "repository": "acme/widgets",
                "merge_commit": MERGE,
            },
            "base_checker": lambda _commit, _base: False,
        },
        stop_at=StoryState.BLOCKED,
    )
    assert result.state is StoryState.BLOCKED
    block = next(entry for entry in reversed(ledger.fold()) if entry.kind == "transition")
    assert block.fields["reason"] == "merged_head_mismatch"


@pytest.mark.parametrize("enabled", [False, True])
def test_an_open_pull_request_is_offered_for_merge_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    store = merge_origin.repository_home(resolve_repository(repo)) / "merge"
    store.mkdir(parents=True)
    (store / "policy.json").write_text(json.dumps({"merge_enable": enabled}), encoding="utf-8")
    open_pr = {
        "state": "OPEN",
        "head_sha": HEAD,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "pr_number": 99,
    }

    overrides = {"merge_reader": lambda _url: open_pr}
    _drive(repo, home, merge_overrides=overrides)  # reaches the wait
    result, _ledger = _drive(repo, home, merge_overrides=overrides)  # observes the open PR

    assert result.state is StoryState.WAIT_MERGE
    status = store / "status" / "pr-99.json"
    assert status.exists() is enabled
    if enabled:
        recorded = json.loads(status.read_text(encoding="utf-8"))
        assert recorded["refusals"] == ["merge_submit: merge identity unavailable"]


@pytest.mark.parametrize(
    ("claimed", "switched_off", "authorized"),
    [
        (False, None, False),
        (True, None, True),
        (True, "after_observation", True),  # ADR-052 A6.4: check the result, then switch off
        (True, "before_observation", False),
    ],
)
def test_the_merge_record_says_when_verdict_sent_the_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claimed: bool,
    switched_off: str | None,
    authorized: bool,
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    _init_repo(repo)
    home = tmp_path / "home"
    if claimed:
        claims = merge_origin.repository_home(resolve_repository(repo)) / "merge" / "claims"
        claims.mkdir(parents=True)
        (claims.parent / "policy.json").write_text('{"merge_enable": true}', encoding="utf-8")
        (claims / "pr-99.json").write_text(
            json.dumps(
                {
                    "repository": "acme/widgets",
                    "pr": 99,
                    "head_sha": HEAD,
                    "state": "submitted",
                    "returncode": 0,
                }
            ),
            encoding="utf-8",
        )
    merged = {
        "state": "MERGED",
        "head_sha": HEAD,
        "url": PR_URL,
        "base_branch": "main",
        "repository": "acme/widgets",
        "merge_commit": MERGE,
        "pr_number": 99,
    }

    def switch_off() -> None:
        policy = merge_origin.repository_home(resolve_repository(repo)) / "merge" / "policy.json"
        policy.write_text('{"merge_enable": false}', encoding="utf-8")

    if switched_off == "before_observation":
        switch_off()

    _result, ledger = _drive(
        repo,
        home,
        merge_overrides={"merge_reader": lambda _url: merged},
        stop_at=StoryState.CLOSEOUT,
    )

    if switched_off == "after_observation":
        switch_off()

    observed = next(entry for entry in ledger.fold() if entry.kind == "merge_observed")
    assert observed.fields["merge_commit"] == MERGE
    assert observed.fields["merge_authorized"] is authorized
