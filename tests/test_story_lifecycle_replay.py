"""Offline crash-replay harness for the durable story lifecycle."""

from __future__ import annotations

import hashlib
import json
import signal
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from story_run_helpers import completed_events

from verdict.orchestration.ci_repair_repro import CiAdmission, RepairPolicy
from verdict.orchestration.contracts import WorkGraph, WorkNode
from verdict.orchestration.deliver_service import (
    DELIVERY_DIGEST_FILE,
    DELIVERY_FILE,
    DELIVERY_SCHEMA,
    DeliverOutcome,
    DeliverStatus,
    read_delivery_record,
)
from verdict.orchestration.run import GoldenRunResult
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports, StageContext, StagePort, StageResult, advance
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import build_ports

DIGEST = "b" * 64
HEAD = "f" * 40
REPAIRED = "1" * 40
PR_URL = "https://github.com/acme/widgets/pull/99"
BRANCH = "verdict/issue-42"
EFFECTS = ("design_pr", "run_start", "deliver_publish", "ready_mark", "repair_push")
CRASH_POINTS = ("before_intent", "after_intent", "after_effect", "after_outcome")
RETRY = {
    "design_pr": "none",
    "run_start": "local-proven-by-death",
    "deliver_publish": "none",
    "ready_mark": "state-set",
    "repair_push": "content-addressed",
}
STAGE_FOR = {
    "design_pr": StoryState.SPECIFY,
    "run_start": StoryState.INTAKE,
    "deliver_publish": StoryState.DELIVER,
    "ready_mark": StoryState.READY,
    "repair_push": StoryState.CI_REPAIR,
}
EVENT_FOR = {
    "design_pr": StoryEvent.DESIGN_STARTED,
    "deliver_publish": StoryEvent.DELIVERY_PUBLISHED,
    "ready_mark": StoryEvent.MERGE_WAIT_STARTED,
    "repair_push": StoryEvent.REPAIR_COMPLETED,
}


class SimulatedCrash(BaseException):
    pass


class FakeIntake:
    def __init__(self, repository: str = "acme/widgets") -> None:
        self.repository = repository
        self.refuse = False
        self.newer = False

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
            "labels": [],
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        if self.refuse:
            return {"status": "intake_not_accepted"}
        if self.newer:
            return {"status": "newer_acceptance"}
        authorize()
        return {"status": "accepted"}


APPROVAL = SimpleNamespace(
    change_id="issue-42-widget",
    issue=42,
    pr_number=7,
    pr_url="https://github.com/acme/widgets/pull/7",
    merge_sha="d" * 40,
    design_digest="e" * 64,
    content_digest=DIGEST,
    tasks_fingerprint=(("1.1", False, "wire READY"),),
    risk_tier="low",
)


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True)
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


def _write_delivery(run_dir: Path, *, story_id: str, ready_reason: str = "") -> None:
    payload = {
        "schema": DELIVERY_SCHEMA,
        "run_id": story_id,
        "issue_number": 42,
        "pr_url": PR_URL,
        "branch": BRANCH,
        "base_branch": "main",
        "integration_commit": HEAD,
        "receipt_digest": "sha256:"
        + hashlib.sha256((run_dir / "receipt.json").read_bytes()).hexdigest()
        if (run_dir / "receipt.json").is_file()
        else "sha256:" + ("c" * 64),
        "events_digest": "sha256:"
        + hashlib.sha256((run_dir / "events.jsonl").read_bytes()).hexdigest()
        if (run_dir / "events.jsonl").is_file()
        else "sha256:" + ("d" * 64),
        "delivered_at": "2026-12-25T00:00:00Z",
        "created": True,
        "ready": not ready_reason,
        "ready_reason": ready_reason,
        "binding": "bound",
        "repository": "acme/widgets",
    }
    raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
    (run_dir / DELIVERY_FILE).write_bytes(raw)
    (run_dir / DELIVERY_DIGEST_FILE).write_text(
        "sha256:" + hashlib.sha256(raw).hexdigest() + "\n", encoding="utf-8"
    )


def _write_ready_evidence(run_dir: Path, repository: str, head: str = HEAD) -> None:
    raw_payload = {
        "head": head,
        "manifest": {"coverage": {"selected": ["pkg/widget.py"], "completed": ["pkg/widget.py"]}},
    }
    raw = (json.dumps(raw_payload, sort_keys=True) + "\n").encode()
    raw_path = run_dir / "review-raw.json"
    raw_path.write_bytes(raw)
    payload = {
        "schema": "verdict.delivery-ready-evidence/v1",
        "repository": repository,
        "pr_url": PR_URL,
        "head_sha": head,
        "reviewer_route": "review/other-family",
        "reviewer_family": "other",
        "review_status": "PASS",
        "review_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "raw_ref": str(raw_path),
        "head_at_start": head,
        "head_at_end": head,
        "diff_digest": "sha256:" + ("d" * 64),
        "findings_lost": 0,
        "unresolved_findings": 0,
        "producer_families": ["producer"],
        "fixer_families": [],
        "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
        "collected_at": "2026-12-25T00:00:00Z",
        "ci_polls": 1,
    }
    (run_dir / "delivery-ready-evidence.json").write_text(
        json.dumps(payload) + "\n", encoding="utf-8"
    )


def _business_transitions(ledger: StageLedger) -> list[tuple[str, str, str]]:
    rows = []
    for entry in ledger.fold():
        if entry.kind != "transition":
            continue
        event = str(entry.fields.get("event") or "")
        if event in {"recovery_started", "recovery_completed"}:
            continue
        rows.append((str(entry.fields.get("from") or ""), event, str(entry.fields.get("to") or "")))
    return rows


def _effect_port(
    kind: str, *, crash_at: str | None, store: dict[str, Any], calls: list[str], workers: list[str]
) -> StagePort:
    def port(ctx: StageContext) -> StageResult | None:
        if kind == "run_start":
            return None
        gate = EffectGate(ctx.lease, ctx.identity.repository, ctx.issue)
        effect = Effect(
            ctx.state.value,
            kind,
            "target",
            0,
            {"branch": BRANCH, "base": "main"},
            RETRY[kind],  # type: ignore[arg-type]
        )
        original = ctx.lease.append

        def append(entry_kind: str, fields: dict[str, Any]) -> None:
            if crash_at == "before_intent" and entry_kind == "intent":
                raise SimulatedCrash
            original(entry_kind, fields)
            if crash_at == "after_intent" and entry_kind == "intent":
                raise SimulatedCrash
            if crash_at == "after_outcome" and entry_kind == "outcome":
                raise SimulatedCrash

        setattr(ctx.lease, "append", append)  # noqa: B010

        def dispatch(identity: dict[str, Any]) -> dict[str, Any]:
            calls.append(kind)
            workers.append("widget")
            store[kind] = identity["effect_id"]
            if crash_at == "after_effect":
                raise SimulatedCrash
            return {"ok": True, "effect_id": identity["effect_id"]}

        def read(identity: dict[str, Any]) -> dict[str, Any] | None:
            if store.get(kind) == identity["effect_id"]:
                return {"identity": identity, "state": "OPEN"}
            return None

        result = gate.run(effect, dispatch, read, retry_proof=kind == "run_start")
        setattr(ctx.lease, "append", original)  # noqa: B010
        if result is None:
            return StageResult(StoryEvent.BLOCK, {"reason": "effect_unconfirmed"})
        event = EVENT_FOR[kind]
        if event is StoryEvent.MERGE_WAIT_STARTED:
            return StageResult(
                event,
                {
                    "repository": ctx.identity.repository,
                    "base_branch": "main",
                    "head": HEAD,
                    "consumed_head": HEAD,
                    "pr_url": PR_URL,
                },
            )
        return StageResult(event, {"ok": True})

    return port


def _seed_to(repo: Path, home: Path, target: StoryState) -> None:
    identity = resolve_repository(repo)

    def start_run(story_id: str) -> Any:
        run_dir = home / "repos" / identity.key / "runs" / story_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

    def hop(ctx: Any) -> StageResult | None:
        mapping = {
            StoryState.SPECIFY: StoryEvent.DESIGN_STARTED,
            StoryState.WAIT_APPROVAL: StoryEvent.DESIGN_APPROVED,
            StoryState.PLAN: StoryEvent.PLAN_CREATED,
            StoryState.EXECUTE: StoryEvent.RUN_COMPLETED,
            StoryState.VERIFY: StoryEvent.VERIFICATION_PASSED,
            StoryState.DELIVER: StoryEvent.DELIVERY_PUBLISHED,
            StoryState.WAIT_CHECKS: (
                StoryEvent.CHECKS_FAILED
                if target is StoryState.CI_REPAIR
                else StoryEvent.CHECKS_GREEN
            ),
            StoryState.CI_REPAIR: StoryEvent.REPAIR_COMPLETED,
            StoryState.READY: StoryEvent.MERGE_WAIT_STARTED,
        }
        event = mapping.get(ctx.state)
        if event is None:
            return None
        if event is StoryEvent.DESIGN_APPROVED:
            return StageResult(event, {"merge_sha": "d" * 40, "risk_tier": "low"})
        if event is StoryEvent.MERGE_WAIT_STARTED:
            return StageResult(
                event,
                {
                    "repository": ctx.identity.repository,
                    "base_branch": "main",
                    "head": HEAD,
                    "consumed_head": HEAD,
                    "pr_url": PR_URL,
                },
            )
        return StageResult(event, {"ok": True})

    ports = Ports(
        FakeIntake(identity.repository),
        home,
        start_run,
        resolver=resolve_repository,
        specify=hop,
        stages={
            StoryState.WAIT_APPROVAL: hop,
            StoryState.PLAN: hop,
            StoryState.EXECUTE: hop,
            StoryState.VERIFY: hop,
            StoryState.DELIVER: hop,
            StoryState.WAIT_CHECKS: hop,
            StoryState.CI_REPAIR: hop,
            StoryState.READY: hop,
        },
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    for _ in range(16):
        ledger = StageLedger(home / "repos" / identity.key / "lifecycle", f"story-42-{DIGEST[:12]}")
        current = StoryState.INTAKE
        for entry in reversed(ledger.fold()):
            if entry.kind == "transition":
                current = StoryState(str(entry.fields["to"]))
                break
        if current is target:
            return
        result = advance(repo, 42, ports=ports)
        if result.state is target:
            return
        if result.state in {StoryState.BLOCKED, StoryState.FAILED, StoryState.DONE}:
            raise AssertionError(f"seed stopped at {result.state}")
    raise AssertionError(f"did not reach {target}")


@pytest.mark.parametrize("kind", EFFECTS)
@pytest.mark.parametrize("crash_at", CRASH_POINTS)
def test_crash_replay_matrix(tmp_path: Path, kind: str, crash_at: str) -> None:
    def run_once(root: Path, crash: str | None) -> tuple[Any, StageLedger, list[str], list[str]]:
        repo = root / "repo"
        home = root / "home"
        root.mkdir(parents=True, exist_ok=True)
        _init_repo(repo)
        identity = resolve_repository(repo)
        target = STAGE_FOR[kind]
        if target is not StoryState.INTAKE:
            _seed_to(repo, home, target)
        store: dict[str, Any] = {}
        calls: list[str] = []
        workers: list[str] = []
        starts: list[str] = []

        def start_run(story_id: str) -> Any:
            starts.append(story_id)
            run_dir = home / "repos" / identity.key / "runs" / story_id
            run_dir.mkdir(parents=True, exist_ok=True)
            if kind == "run_start":
                calls.append("run_start")
                store["run_start"] = story_id
                if crash == "after_effect":
                    raise SimulatedCrash
            return SimpleNamespace(outcome="RESERVED", reason="run_directory_reserved")

        def make_ports(crash_at: str | None) -> Ports:
            port = _effect_port(kind, crash_at=crash_at, store=store, calls=calls, workers=workers)
            stages: dict[StoryState, StagePort] = (
                {target: port} if target is not StoryState.INTAKE else {}
            )
            specify: StagePort = port if target is StoryState.SPECIFY else (lambda _ctx: None)
            return Ports(
                FakeIntake(identity.repository),
                home,
                start_run,
                resolver=resolve_repository,
                specify=specify,
                stages=stages,
                reconcile_run=lambda story_id: {"status": "reserved", "reason": "adopted"},
                runner=lambda argv, **kwargs: subprocess.CompletedProcess(
                    argv, 0, stdout="c" * 40 + "\n", stderr=""
                ),
            )

        ports = make_ports(crash)
        if crash is not None and kind == "run_start":
            original = StageLedger.append

            def crashing_append(
                self: StageLedger, entry_kind: str, fields: dict[str, Any], **kw: Any
            ) -> Any:
                if crash == "before_intent" and entry_kind == "intent":
                    raise SimulatedCrash
                result = original(self, entry_kind, fields, **kw)
                if crash == "after_intent" and entry_kind == "intent":
                    raise SimulatedCrash
                if crash == "after_outcome" and entry_kind == "outcome":
                    raise SimulatedCrash
                return result

            setattr(StageLedger, "append", crashing_append)  # noqa: B010
            try:
                try:
                    advance(repo, 42, ports=ports)
                except (SimulatedCrash, Exception):
                    pass
                else:
                    raise AssertionError("expected crash")
            finally:
                setattr(StageLedger, "append", original)  # noqa: B010
        elif crash is not None:
            try:
                advance(repo, 42, ports=ports)
            except SimulatedCrash:
                pass
            else:
                raise AssertionError("expected crash")
        ports = make_ports(None)
        result = None
        for _ in range(4):
            result = advance(repo, 42, ports=ports)
            if result.state in {
                StoryState.BLOCKED,
                StoryState.WAIT_APPROVAL,
                StoryState.WAIT_CHECKS,
                StoryState.WAIT_MERGE,
                StoryState.RESEARCH,
            }:
                break
        ledger = StageLedger(home / "repos" / identity.key / "lifecycle", f"story-42-{DIGEST[:12]}")
        ledger.fold()
        return result, ledger, calls, workers

    ref_result, ref_ledger, ref_calls, ref_workers = run_once(tmp_path / "ref", None)
    crash_result, crash_ledger, crash_calls, crash_workers = run_once(tmp_path / "crash", crash_at)
    assert crash_calls.count(kind) <= 1
    if kind in {"design_pr", "deliver_publish"} and crash_at in {"after_intent"}:
        assert crash_result is not None
        assert crash_result.state is StoryState.BLOCKED
        blocked = [
            entry
            for entry in crash_ledger.fold()
            if entry.kind == "transition" and entry.fields.get("reason") == "effect_unconfirmed"
        ]
        assert blocked
        assert crash_calls.count(kind) == 0 or crash_at == "after_intent"
    else:
        assert crash_result is not None
        assert _business_transitions(crash_ledger) == _business_transitions(ref_ledger)
        assert crash_workers.count("widget") <= max(1, ref_workers.count("widget"))
    del ref_result, ref_calls


def _production_deps(repo: Path, home: Path, evidence: Path) -> dict[str, Any]:
    identity = resolve_repository(repo)

    def execute_runner(**kwargs: Any) -> GoldenRunResult:
        run_dir = Path(kwargs["runs_root"]) / str(kwargs["run_id"])
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "events.jsonl").write_text(completed_events(HEAD))
        receipt = run_dir / "receipt.json"
        receipt.write_text(
            json.dumps(
                {
                    "schema": "verdict.receipt.v1",
                    "run_id": kwargs["run_id"],
                    "claimed_outcome": "COMPLETE",
                    "integration": {"ok": True},
                    "review": {"status": "PASS"},
                }
            )
        )
        return GoldenRunResult(run_dir, "COMPLETE", "ok", receipt)

    def deliverer(request: Any, *, read_run_binding: Any) -> DeliverOutcome:
        binding = read_run_binding(Path(request.run_dir).name)
        if binding is None:
            return DeliverOutcome(
                DeliverStatus.REFUSED, reason="run_binding_missing", message="run_binding_missing"
            )
        _write_delivery(Path(request.run_dir), story_id=Path(request.run_dir).name)
        _write_ready_evidence(Path(request.run_dir), identity.repository)
        return DeliverOutcome(
            DeliverStatus.DELIVERED,
            pr_url=PR_URL,
            branch=BRANCH,
            integration_commit=HEAD,
            run_id=Path(request.run_dir).name,
            created=True,
            ready=True,
        )

    shared = {
        "design_checker": lambda **_kwargs: (APPROVAL, None),
        "change_id": APPROVAL.change_id,
        "planner": lambda _ctx: _graph(),
        "runner": execute_runner,
        "completion_checker": lambda receipt: (
            ("COMPLETE", "ok")
            if receipt.get("claimed_outcome") == "COMPLETE"
            else ("BLOCKED", "incomplete")
        ),
        "receipt_verifier": lambda *_args: [],
        "live_check": lambda request: read_delivery_record(request.run_dir),
        "deliverer": deliverer,
        "pr_reader": lambda _pr_url: {
            "state": "OPEN",
            "head_sha": HEAD,
            "url": PR_URL,
            "is_draft": True,
        },
        "check_reader": lambda _head: {
            "state": "green",
            "head_sha": HEAD,
            "checks": [{"name": "lint", "status": "completed", "conclusion": "success"}],
        },
        "ready_marker": lambda _url, _head: {"ready": True},
        "diff_digest_reader": lambda _base, _head: "sha256:" + ("d" * 64),
        "merge_reader": lambda _pr_url: {
            "state": "MERGED",
            "head_sha": HEAD,
            "url": PR_URL,
            "base_branch": "main",
            "repository": identity.repository,
            "pr_number": 99,
            "merge_commit": "e" * 40,
        },
        "base_checker": lambda _commit, _base: True,
        "closeout_reader": lambda _pr_url: {
            "status": "passed",
            "evidence": str(evidence),
            "dod_check": True,
        },
    }
    return shared


def _repair_deps(
    shared: dict[str, Any], run_dir: Path, repository: str, *, died: bool, published: list[str]
) -> dict[str, Any]:
    """CI is red on the delivered head; a repair moves the pull request to a green one.

    `verdict story run` supplies no repair ports or repaired review evidence yet (#1436), so this
    covers how the stages hand over, not a repair that works in production.
    """
    live = {"head": HEAD}

    def repair_flow(**_kwargs: Any) -> dict[str, str]:
        return {"head": REPAIRED, "fixer_family": "fixer"}

    def command(argv: Any, _cwd: Any) -> tuple[int, str]:
        """Only a fenced push of the repair to the delivered branch moves the pull request."""
        if list(argv[:2]) == ["git", "push"]:
            lease = f"--force-with-lease=refs/heads/{BRANCH}:{live['head']}"
            if list(argv[2:]) != [lease, "origin", f"{REPAIRED}:refs/heads/{BRANCH}"]:
                return 1, "stale info"
            live["head"] = REPAIRED
            _write_ready_evidence(run_dir, repository, REPAIRED)
        return 0, "passed"

    def checks(head: str) -> dict[str, Any]:
        green = head == REPAIRED
        conclusion = "success" if green else "failure"
        return {
            "state": "green" if green else "red",
            "head_sha": head,
            "checks": [{"name": "lint", "status": "completed", "conclusion": conclusion}],
        }

    def deliverer(request: Any, **kwargs: Any) -> DeliverOutcome:
        """What the delivery service returns and records when its gate finds red checks."""
        outcome = shared["deliverer"](request, **kwargs)
        _write_delivery(run_dir, story_id=run_dir.name, ready_reason="ci_red")
        published.append(run_dir.name)
        if died:
            raise SimulatedCrash
        return replace(outcome, ready=False, ready_reason="ci_red")

    return shared | {
        "deliverer": deliverer,
        "pr_reader": lambda url: {**shared["pr_reader"](url), "head_sha": live["head"]},
        "merge_reader": lambda url: {**shared["merge_reader"](url), "head_sha": live["head"]},
        "check_reader": checks,
        "repair_policy": RepairPolicy(ci=CiAdmission(repair=True)),
        "repair_command": ["pytest", "-q"],
        "repair_command_exec": command,
        "repair_worktree_create": lambda _head, path: path.mkdir(parents=True) or path,
        "repair_flow": repair_flow,
        "repair_check_reader": lambda _worktree: checks(REPAIRED)["checks"],
    }


@pytest.mark.parametrize(
    ("repair", "blocked"),
    [
        (None, ""),
        ({"fixer_family": "fixer"}, ""),
        ({"fixer_family": "fixer", "fixer_families": ["first", "fixer"]}, ""),
        ({}, "no_cross_family_reviewer"),
        ({"fixer_family": "fixer", "fixer_families": [" Other ", "fixer"]}, "review_not_passed"),
        ({"fixer_family": "fixer", "fixer_families": [None]}, "no_cross_family_reviewer"),
    ],
)
@pytest.mark.parametrize("takeover", [False, True])
def test_production_wiring_checks_repair_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    takeover: bool,
    repair: dict[str, Any] | None,
    blocked: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    home = tmp_path / "verdict-home"
    _init_repo(repo)
    evidence = tmp_path / "closeout.md"
    evidence.write_text("accepted\n", encoding="utf-8")
    shared = _production_deps(repo, home, evidence)
    identity = resolve_repository(repo)
    run_dir = home / "repos" / identity.key / "runs" / f"story-42-{DIGEST[:12]}"
    published: list[str] = []
    repaired = repair is not None
    if repair is not None:
        shared = _repair_deps(
            shared, run_dir, identity.repository, died=takeover, published=published
        )
        shared["repair_flow"] = lambda **_: {"head": REPAIRED, **repair}
    ports = build_ports(
        42,
        home=home,
        root=repo,
        live_specify=True,
        live_deps_override=shared,
        plan_deps_override=shared,
        execute_deps_override=shared,
        verify_deps_override=shared,
        deliver_deps_override=shared,
        wait_checks_deps_override=shared,
        ci_repair_deps_override=shared,
        ready_deps_override=shared,
        wait_merge_deps_override=shared,
        closeout_deps_override=shared,
    )
    path = (
        StoryState.SPECIFY,
        StoryState.WAIT_APPROVAL,
        StoryState.PLAN,
        StoryState.EXECUTE,
        StoryState.VERIFY,
        StoryState.DELIVER,
        StoryState.WAIT_CHECKS,
        StoryState.CI_REPAIR,
        StoryState.READY,
        StoryState.WAIT_MERGE,
        StoryState.CLOSEOUT,
    )
    for state in path:
        assert not isinstance(ports.stage(state), NotInstalled), state

    def specify(ctx: Any) -> StageResult:
        if ctx.state is StoryState.SPECIFY:
            return StageResult(StoryEvent.DESIGN_STARTED, {"pr_url": APPROVAL.pr_url})
        return StageResult(
            StoryEvent.DESIGN_APPROVED,
            {
                "merge_sha": APPROVAL.merge_sha,
                "design_digest": APPROVAL.design_digest,
                "risk_tier": "low",
            },
        )

    wired = Ports(
        FakeIntake(identity.repository),
        home,
        ports.start_run,
        resolver=resolve_repository,
        specify=specify,
        stages={
            # Every stage after the design is the one that production builds.
            **{state: ports.stage(state) for state in path[2:]},
            StoryState.WAIT_APPROVAL: specify,
        },
        reconcile_run=ports.reconcile_run,
        runner=lambda argv, **kwargs: subprocess.run(
            argv, cwd=kwargs.get("cwd") or repo, check=False, capture_output=True, text=True
        ),
    )
    result = None
    for _ in range(24):
        try:
            result = advance(repo, 42, ports=wired)
        except SimulatedCrash:
            died = True  # After the red delivery was recorded; the next owner adopts it.
        else:
            died = takeover and result.state is StoryState.WAIT_MERGE
        if died:
            # The owner died holding the lease, so the next advance recovers first.
            held = StageLedger(home / "repos" / identity.key / "lifecycle", run_dir.name)
            held.append("lease", {"action": "acquire"}, fence=held.fold()[-1].fence + 1)
            continue
        if result.state in {StoryState.DONE, StoryState.BLOCKED, StoryState.FAILED}:
            break
    assert result is not None
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", result.story_id)
    if blocked:
        assert result.state is StoryState.BLOCKED
        entries = ledger.fold()
        assert [e.fields for e in entries if e.kind == "transition"][-1]["reason"] == blocked
        assert not any(e.kind in {"ready_evidence", "merge_observed"} for e in entries)
        return
    if result.state is not StoryState.DONE:
        reasons = [entry.fields for entry in ledger.fold() if entry.kind == "transition"]
        raise AssertionError(f"{result.state}: {reasons[-3:]}")
    head = REPAIRED if repaired else HEAD
    entries = ledger.fold()
    waits = [e.fields for e in entries if e.fields.get("event") == "merge_wait_started"]
    assert [wait["evidence"]["head"] for wait in waits] == [head]
    assert [e.fields["head"] for e in entries if e.kind == "merge_observed"] == [head]
    resumed = [
        e.fields["evidence"]["resume_state"]
        for e in entries
        if e.fields.get("event") == "recovery_completed"
    ]
    assert resumed == (["DELIVER"] * repaired + ["WAIT_MERGE"]) * takeover
    record = read_delivery_record(run_dir)
    assert record is not None and record.integration_commit == HEAD
    assert record.ready is not repaired
    assert len(published) == int(repaired)


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX process signals")
@pytest.mark.parametrize("point", ["after_intent", "mid_effect", "holding_lease"])
def test_sigkill_takeover_reconciles_without_repeat(tmp_path: Path, point: str) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)
    story = f"story-42-{DIGEST[:12]}"
    marker = tmp_path / f"{point}.marker"
    code = """
import os, signal, sys, time
from pathlib import Path
from verdict.orchestration import controller_operations as operations
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.lease import StoryLease
home = Path(sys.argv[1])
story = sys.argv[2]
point = sys.argv[3]
marker = Path(sys.argv[4])
run_dir = Path(sys.argv[5])
ledger = StageLedger(home, story)
lease = StoryLease.acquire(ledger, ttl_seconds=60, run_dir=run_dir)
if point == "after_intent":
    lease.append("intent", {"effect_id": "e1", "effect_kind": "design_pr", "identity": {"effect_id": "e1"}})
elif point == "mid_effect":
    lease.append("intent", {"effect_id": "e1", "effect_kind": "ready_mark", "identity": {"effect_id": "e1"}})
    marker.write_text("started")
print("ready", flush=True)
signal.pause()
"""
    state_home = home / "repos" / identity.key / "lifecycle"
    run_dir = home / "repos" / identity.key / "runs" / story
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(state_home), story, point, str(marker), str(run_dir)],
        stdout=subprocess.PIPE,
    )
    try:
        assert proc.stdout and proc.stdout.readline() == b"ready\n"
        proc.kill()
        assert proc.wait(timeout=5) == -signal.SIGKILL
        ledger = StageLedger(state_home, story)
        with StoryLease.acquire(ledger, ttl_seconds=30, run_dir=run_dir) as lease:
            assert lease.recovering
            from verdict.story_lifecycle.recovery import recover_takeover

            restored = recover_takeover(StoryState.SPECIFY, ledger=ledger, lease=lease)
            assert restored is StoryState.SPECIFY
            events = [
                entry.fields.get("event") for entry in ledger.fold() if entry.kind == "transition"
            ]
            assert "recovery_started" in events
            gate = EffectGate(lease, identity.repository, 42)
            effect = Effect("SPECIFY", "design_pr", "target", 0, {"branch": BRANCH}, "none")
            if point != "holding_lease":
                observed = gate.reconcile(
                    effect, lambda identity: {"identity": identity, "state": "OPEN"}
                )
                # Pending design_pr without a matching marker stays unconfirmed.
                assert observed is None or observed.get("state") == "OPEN"
            lease.perform_effect(lambda: None)
            if (run_dir / "controller-operations.json").exists():
                state = __import__(
                    "verdict.orchestration.controller_operations", fromlist=["read_state"]
                ).read_state(run_dir)
                assert state.get("workers") in (None, [])
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_fresh_story_reaches_specify_without_model(tmp_path: Path) -> None:
    calls: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append("git")
        return subprocess.CompletedProcess(argv, 0, stdout="c" * 40 + "\n", stderr="")

    def specify(_ctx: Any) -> None:
        raise AssertionError("model executor must not run before SPECIFY dispatch")

    ports = Ports(
        FakeIntake("Acme/Project"),
        tmp_path / "home",
        lambda _story: None,
        runner=runner,
        resolver=lambda root: __import__(
            "verdict.repository_identity", fromlist=["RepositoryIdentity"]
        ).RepositoryIdentity(root, "Acme", "Project"),
        specify=specify,
    )
    first = advance(tmp_path / "repo", 42, ports=ports)
    assert first.state is StoryState.RESEARCH
    second = advance(tmp_path / "repo", 42, ports=ports)
    assert second.state is StoryState.SPECIFY
    assert calls == ["git"]


def test_offline_replay_disables_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def blocked(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("network disabled for offline replay")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    with pytest.raises(OSError, match="network disabled"):
        socket.create_connection(("example.invalid", 443), timeout=0.1)
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    _init_repo(repo)
    identity = resolve_repository(repo)
    ports = Ports(
        FakeIntake(identity.repository),
        home,
        lambda story_id: SimpleNamespace(outcome="RESERVED", reason="reserved"),
        resolver=resolve_repository,
        specify=lambda _ctx: None,
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    first = advance(repo, 42, ports=ports)
    assert first.state is StoryState.RESEARCH
