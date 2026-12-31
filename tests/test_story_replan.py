"""Synthetic, offline legacy runs for replan authorization and recovery."""

import asyncio
import hashlib
import json
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_story_execute_stage import APPROVAL, FakeIntake, _graph, _init_repo, _plan_deps

from verdict.orchestration.contracts import EligibilityStage, RouteVerdict, WorkGraph
from verdict.orchestration.receipt import (
    EventLog,
    verify_run_receipt,
    verify_run_receipt_from_bytes,
    write_run_receipt,
)
from verdict.orchestration.recovery import FailureIntelligence
from verdict.orchestration.run import run_golden_path
from verdict.orchestration.runtime import NodeRun
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.budget import DEFAULT_BUDGET_CEILINGS, restore_budget
from verdict.story_lifecycle.checkpoint import (
    CheckpointUnrestorableError,
    SupervisorState,
    checkpoint,
    restore_checkpoint,
)
from verdict.story_lifecycle.controller import Ports, StageResult, advance, clear_block
from verdict.story_lifecycle.lease import StoryBusyError, StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_run import build_ports, make_execute_port, make_plan_port


def _write_ledger_entries(ledger: StageLedger, entries: list[Any]) -> None:
    from verdict.closeout.ledger import GENESIS, _canonical, _digest

    previous = GENESIS
    lines = []
    for seq, entry in enumerate(entries, start=1):
        body = {
            "schema_version": "1.0",
            "seq": seq,
            "prev": previous,
            "fence": entry.fence,
            "kind": entry.kind,
            **entry.fields,
        }
        previous = _digest(body)
        lines.append(_canonical({**body, "sha256": previous}))
    ledger.path.write_text("\n".join(lines) + "\n")


class NoRoute:
    def select(self, requirements: Any, *, now: Any) -> Any:
        return None, (
            RouteVerdict(
                "cc/test", "cc", EligibilityStage.TASK_ELIGIBLE, None, "probe_budget_exhausted"
            ),
        )


@dataclass
class BlockedRun:
    repo: Path
    ports: Ports
    ledger: StageLedger
    run_dir: Path
    graph: WorkGraph
    calls: list[str]

    def clear(self) -> Any:
        return clear_block(
            self.repo, 42, ports=self.ports, reason="replace unused graph", replan=True
        )


@pytest.fixture
def preflight_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> BlockedRun:
    outages = getattr(request, "param", 0)
    repo, home = tmp_path / "repo", tmp_path / "home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    _init_repo(repo)
    identity = resolve_repository(repo)
    runs = home / "repos" / identity.key / "runs"
    calls: list[str] = []
    node = _graph().nodes[0]
    graph = replace(
        _graph(),
        nodes=(
            node,
            replace(node, node_id="client", depends_on=("widget",), owned_files=("client.py",)),
        ),
    )

    def plan(ctx: Any) -> WorkGraph:
        calls.append("plan")
        events = EventLog(runs / ctx.story_id / "events.jsonl")
        events.emit("plan_started", route_id="cc/planner", attempt=1)
        events.emit("plan_context")
        events.emit("controller", state="HEALTHY", route_id="cc/planner", detail="plan produced")
        events.emit("decision_signals")
        return graph

    def execute(**kwargs: Any) -> Any:
        calls.append("execute")
        kwargs.pop("execution_base")
        save = kwargs["checkpoint_save"]

        def save_globals(nodes: Any, ids: set[str], supervisor: Any, counters: Any) -> None:
            if calls.count("execute") == 1:
                ids.add("control-before-replan")
                supervisor.restart_count = 2
                counters["prior_counter"] = 7
            save(nodes, ids, supervisor, counters)

        kwargs["checkpoint_save"] = save_globals
        return asyncio.run(
            run_golden_path(
                **kwargs,
                selector=NoRoute(),
                executor=object(),
                classifier=FailureIntelligence(),
                reviewer=None,
            )
        )

    failed: list[int] = []

    def specify(_ctx: Any) -> StageResult:
        if len(failed) < outages:
            failed.append(1)
            return StageResult(StoryEvent.BLOCK, {"reason": "x"}, recovery="infrastructure")
        return StageResult(StoryEvent.DESIGN_STARTED, {})

    deps = _plan_deps([]) | {"planner": plan, "runner": execute}
    ports = replace(
        build_ports(42, root=repo, home=home),
        intake=FakeIntake(identity.repository),
        budget_ceilings=DEFAULT_BUDGET_CEILINGS
        | {"specify": 1, "plan": 2}
        | ({"specify_infrastructure": 5} if outages else {}),
        bind_policy=None,
        specify=specify,
        stages={
            StoryState.WAIT_APPROVAL: lambda ctx: StageResult(
                StoryEvent.DESIGN_APPROVED, {"merge_sha": APPROVAL.merge_sha}
            ),
            StoryState.PLAN: make_plan_port(root=repo, home=home, issue=42, deps=deps),
            StoryState.EXECUTE: make_execute_port(root=repo, home=home, issue=42, deps=deps),
        },
    )
    for _ in range(6 + outages):
        result = advance(repo, 42, ports=ports)
    assert result.state is StoryState.BLOCKED
    run_dir = runs / result.story_id
    ledger = StageLedger(runs.parent / "lifecycle", result.story_id)
    assert not verify_run_receipt(run_dir, repair=False)
    return BlockedRun(repo, ports, ledger, run_dir, graph, calls)


@pytest.mark.parametrize("preflight_block", [2], indirect=True)
def test_a_returned_design_attempt_does_not_prevent_replan(preflight_block: BlockedRun) -> None:
    assert sum(e.kind == "debit_move" for e in preflight_block.ledger.fold()) == 2
    assert preflight_block.clear().state is StoryState.INTAKE


def test_only_proven_preflight_block_allows_replan(preflight_block: BlockedRun) -> None:
    run = preflight_block
    before = restore_budget(run.ledger)
    assert before.spent["execute"] == before.spent["plan"] == 1
    assert before.remaining["specify"] == 0
    original = {p.name: p.read_bytes() for p in run.run_dir.iterdir()}
    assert "design_digest" not in json.loads(original["graph.json"])
    receipt = json.loads(original["receipt.json"])
    assert receipt["nodes"][0]["attempts"][0]["attempt"] == 1
    assert run.clear().state is StoryState.INTAKE
    with pytest.raises(ValueError, match="story_not_blocked"):
        run.clear()
    entries = run.ledger.fold()
    (clear,) = [e for e in entries if e.fields.get("event") == "clear_block"]
    assert clear.fields["cleared_reason"] == "replace unused graph"
    auth = clear.fields["replan"]
    assert auth["design_digest"] == APPROVAL.design_digest
    assert auth["merge_sha"] == APPROVAL.merge_sha
    assert auth["execution_base"] == next(
        e.fields["base_revision"] for e in entries if e.kind == "execution_base"
    )
    assert auth["graph_digest"] == run.graph.digest()
    assert auth["run_id"] == run.run_dir.name
    assert auth["intake_seq"] == 7 and auth["intake_decision_sha256"] == "a" * 64
    assert auth["binding_digest"] == next(
        e.fields["self_digest"] for e in entries if e.kind == "story_bound"
    )
    assert auth["checkpoint_digest"] == next(e.sha256 for e in entries if e.kind == "checkpoint")
    for name, key in [
        ("receipt.json", "receipt_digest"),
        ("events.jsonl", "events_digest"),
        ("graph.json", "graph_file_digest"),
    ]:
        assert auth[key] == "sha256:" + hashlib.sha256(original[name]).hexdigest()
    assert auth["events_bytes"] == len(original["events.jsonl"])
    assert restore_budget(run.ledger) == before
    assert run.calls == ["plan", "execute"]
    assert {p.name: p.read_bytes() for p in run.run_dir.iterdir()} == original


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "torn",
        "symlink",
        "binding",
        "receipt",
        "graph",
        "progress",
        "populated",
        "artifact",
        "outcomes",
        "decision",
        "superseded",
        "deadline",
        "live",
        "reason",
        "nonbool",
    ],
)
def test_ambiguous_or_stale_proof_never_clears(
    preflight_block: BlockedRun, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = preflight_block
    path = run.run_dir / "events.jsonl"
    if case == "missing":
        (run.run_dir / "receipt.json").unlink()
    elif case == "torn":
        path.write_bytes(path.read_bytes() + b"{")
    elif case == "symlink":
        path.symlink_to(path.rename(run.repo / "other"))
    elif case == "binding":
        next(run.ports.home.rglob("binding.json")).unlink()
    elif case == "artifact":
        (run.run_dir / "workers").mkdir()
    elif case == "outcomes":
        (run.run_dir / "outcome-records.jsonl").write_text("{}\n")
    elif case in ("receipt", "graph", "progress", "populated"):
        file, key, value = {
            "receipt": ("receipt", "outcome", "COMPLETE"),
            "graph": ("graph", "goal", "changed"),
            "progress": ("progress", "seq", 2),
            "populated": ("run", "populated", 1),
        }[case]
        target = run.run_dir / (file + ".json")
        target.write_text(json.dumps(json.loads(target.read_bytes()) | {key: value}))
        if case == "graph":
            write_run_receipt(run.run_dir)
    elif case == "deadline":
        run.ports = replace(run.ports, clock=lambda: restore_budget(run.ledger).deadline)
    elif case == "decision":
        old = run.ports.intake.verify_intake
        monkeypatch.setattr(
            run.ports.intake,
            "verify_intake",
            lambda *args: dict(old(*args), decision_sha256="f" * 64),
        )
    elif case == "superseded":
        monkeypatch.setattr(
            run.ports.intake, "recheck_eligibility", lambda *_: {"status": "newer_acceptance"}
        )
    before = path.read_bytes()
    if case == "live":
        with StoryLease.acquire(run.ledger, ttl_seconds=30), pytest.raises(StoryBusyError):
            run.clear()
    elif case in ("reason", "nonbool"):
        with pytest.raises(ValueError):
            clear_block(
                run.repo,
                42,
                reason=" " if case == "reason" else "retry",
                ports=run.ports,
                replan=True if case == "reason" else "yes",
            )
    else:
        with pytest.raises(ValueError):
            run.clear()
    assert path.read_bytes() == before
    assert not any("replan" in e.fields for e in run.ledger.fold())


@pytest.mark.parametrize(
    "case",
    [
        "dispatch",
        "exposure",
        "selection",
        "attempt",
        "route",
        "failure",
        "dependency",
        "resumed",
        "gap",
        "second_start",
        "completion",
        "no_eligibility",
        "abandoned",
        "false_commit",
        "selected_candidate",
        "omitted_selection",
        "omitted_missing",
        "omitted_null",
        "omitted_malformed",
        "omitted_wrong_total",
        "omitted_unknown",
        "omitted_boolean",
        "omitted_spurious",
        "candidate_null",
        "candidate_unknown",
        "terminal_reason",
        "plan_topology",
        "runtime_layers",
        "foreign_repository",
        "foreign_issue",
        "missing_graph_id",
    ],
)
def test_even_verified_receipts_need_positive_preflight_proof(
    preflight_block: BlockedRun, case: str
) -> None:
    run = preflight_block
    path = run.run_dir / "events.jsonl"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    rows = {e["type"]: e for e in events}
    if case in ("dispatch", "exposure"):
        rows["understand"].update(
            type=case, node_id="widget", data={"route_id": "cc/x", "attempt": 1}
        )
    elif case == "selection":
        rows["eligibility"]["data"]["selected"] = "cc/x"
    elif case == "selected_candidate":
        rows["eligibility"]["data"]["candidates"][0]["reached"] = "SELECTED"
    elif case == "omitted_selection":
        rows["eligibility"]["data"].update(
            candidates_omitted=1, omitted_summary={"selected": {"count": 1}}
        )
    elif case.startswith("omitted_"):
        evidence = rows["eligibility"]["data"]
        evidence["candidates_omitted"] = 0 if case == "omitted_spurious" else 1
        if case == "omitted_missing":
            del evidence["omitted_summary"]
        else:
            evidence["omitted_summary"] = {
                "omitted_null": None,
                "omitted_malformed": {"rejected": {}},
                "omitted_wrong_total": {"rejected": {"count": 2, "first_reason": "quota"}},
                "omitted_unknown": {"unknown": {"count": 1, "first_reason": "quota"}},
                "omitted_boolean": {"rejected": {"count": True, "first_reason": "quota"}},
                "omitted_spurious": {"rejected": {"count": 1, "first_reason": "quota"}},
            }[case]
    elif case in ("candidate_null", "candidate_unknown"):
        rows["eligibility"]["data"]["candidates"][0]["reached"] = (
            None if case == "candidate_null" else "UNRECOGNIZED"
        )
    elif case == "terminal_reason":
        rows["run_finished"]["data"]["reason"] = "widget: worker died"
    elif case == "plan_topology":
        rows["plan_ready"]["data"]["topology"] = "SINGLE_AGENT"
    elif case == "runtime_layers":
        rows["topology"]["data"]["layers"] = [["client"], ["widget"]]
    elif case in ("foreign_repository", "foreign_issue", "missing_graph_id"):
        graph_path = run.run_dir / "graph.json"
        graph = json.loads(graph_path.read_bytes())
        if case == "missing_graph_id":
            del graph["run_id"]
        elif case == "foreign_repository":
            graph["repository"] = "other/project"
        else:
            graph["issue"] = 99
        graph_path.write_text(json.dumps(graph))
    elif case == "attempt":
        next(e for e in events if e["type"] == "node_state")["data"]["attempt"] = 1
    elif case == "route":
        rows["failure"]["data"]["route_id"] = "cc/x"
    elif case == "failure":
        rows["failure"]["data"]["category"] = "timeout"
    elif case == "dependency":
        rows["node_state"]["data"]["reason"] = "worker died"
    elif case == "resumed":
        rows["run_started"]["data"]["resumed_nodes"] = ["widget"]
    elif case == "gap":
        events.pop(1)
    elif case == "second_start":
        rows["understand"].update(type="run_started", data=rows["run_started"]["data"])
    elif case == "completion":
        rows["run_finished"]["data"]["outcome"] = "COMPLETE"
    elif case == "abandoned":
        rows["controller"]["data"]["state"] = "ABANDONED_ATTEMPT"
    elif case == "false_commit":
        next(e for e in events if e["type"] == "node_state")["data"]["commit"] = "a" * 40
    elif case == "no_eligibility":
        rows["eligibility"].update(type="topology", node_id="", data={})
    path.write_text("".join(json.dumps(row) + "\n" for row in events))
    write_run_receipt(run.run_dir)
    assert not verify_run_receipt(run.run_dir, repair=False)
    with pytest.raises(ValueError):
        run.clear()
    assert not any("replan" in e.fields for e in run.ledger.fold())


@pytest.mark.parametrize(
    "case",
    [
        "wrong_stage",
        "approval",
        "base",
        "plan",
        "plan_budget",
        "execute_budget",
        "wait_budget",
        "excluded",
        "attempt",
        "checkpoint",
        "unmatched",
        "intent",
        "wrong_outcome",
        "duplicate",
        "run_completed",
        "delivery_published",
        "prior_request",
        "stray_outcome",
        "second_execution",
        "missing_effect_id",
        "wrong_effect_id",
        "missing_leases",
        "stale_fence",
        "missing_wait_approval",
        "worker_started",
    ],
)
def test_inconsistent_ledger_never_authorizes(preflight_block: BlockedRun, case: str) -> None:
    run = preflight_block
    entries = run.ledger.fold()
    by_kind = {e.kind: e.fields for e in entries}
    transitions = {e.fields["event"]: e.fields for e in entries if e.kind == "transition"}
    if case == "wrong_stage":
        transitions["block"]["from"] = "PLAN"
    elif case == "approval":
        del transitions["plan_created"]["evidence"]["merge_sha"]
    elif case == "base":
        by_kind["execution_base"]["base_revision"] = "f" * 40
    elif case == "plan":
        by_kind["plan_recorded"]["graph_digest"] = "sha256:" + "0" * 64
    elif case.endswith("_budget"):
        by_kind["story_bound"]["ceilings"][
            {"plan_budget": "plan", "execute_budget": "execute", "wait_budget": "wait_approval"}[
                case
            ]
        ] = 1
    elif case == "excluded":
        by_kind["checkpoint"]["nodes"]["widget"]["excluded_routes"] = ["cc/x"]
    elif case == "attempt":
        by_kind["checkpoint"]["nodes"]["widget"]["attempt"] = 1
    elif case == "checkpoint":
        entries = [e for e in entries if e.kind != "checkpoint"]
    elif case == "unmatched":
        entries = [e for e in entries if e.fields is not by_kind["outcome"]]
    elif case == "wrong_outcome":
        by_kind["outcome"]["stage"] = "PLAN"
    elif case in ("missing_effect_id", "wrong_effect_id"):
        by_kind["intent"]["effect_id"] = by_kind["intent"]["identity"]["effect_id"] = next(
            e.fields for e in entries if e.kind == "outcome"
        )["effect_id"] = "" if case == "missing_effect_id" else "0" * 64
    elif case == "missing_leases":
        entries = [e for e in entries if e.kind != "lease"]
    elif case == "stale_fence":
        entries = [
            replace(e, fence=e.fence - 1) if e.kind == "execution_base" else e for e in entries
        ]
    elif case == "missing_wait_approval":
        entries = [
            e
            for e in entries
            if e.fields.get("budget") != "wait_approval"
            and e.fields.get("stage") != "WAIT_APPROVAL"
        ]
    elif case == "worker_started":
        saved = next(e for e in entries if e.kind == "handoff")
        saved.fields["children"]["widget"]["attempts"] = [{"attempt": 1}]
    elif case == "prior_request":
        transitions["design_started"]["replan"] = {}
    run.ledger.path.unlink()
    if case == "stale_fence":
        _write_ledger_entries(run.ledger, entries)
    else:
        for e in entries:
            run.ledger.append(e.kind, e.fields, fence=e.fence)
    if case == "stray_outcome":
        run.ledger.append(
            "outcome", {"stage": "EXECUTE", "status": "returned"}, fence=entries[-1].fence
        )
    if case == "second_execution":
        run.ledger.append(
            "debit",
            by_kind["debit"] | {"ordinal": 2, "dispatch_id": "other"},
            fence=entries[-1].fence,
        )
        run.ledger.append(
            "outcome", by_kind["outcome"] | {"dispatch_id": "other"}, fence=entries[-1].fence
        )
    if case == "duplicate":
        run.ledger.append("outcome", by_kind["outcome"], fence=entries[-1].fence)
    if case in ("intent", "run_completed", "delivery_published"):
        run.ledger.append(case, {"effect_id": "pending"}, fence=entries[-1].fence)
    with pytest.raises(ValueError):
        run.clear()
    assert not any(e.fields.get("event") == "clear_block" for e in run.ledger.fold())


def test_counted_nonselected_omissions_permit_clearance(preflight_block: BlockedRun) -> None:
    run = preflight_block
    path = run.run_dir / "events.jsonl"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    eligibility = next(row["data"] for row in events if row["type"] == "eligibility")
    eligibility.update(
        candidates_omitted=1, omitted_summary={"rejected": {"count": 1, "first_reason": "quota"}}
    )
    path.write_text("".join(json.dumps(row) + "\n" for row in events))
    write_run_receipt(run.run_dir)
    assert run.clear().state is StoryState.INTAKE


def test_same_fence_wrong_owner_cannot_authorize(
    preflight_block: BlockedRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.story_lifecycle.binding import BindingStore
    from verdict.story_lifecycle.replan import prove_replan

    run = preflight_block
    repository = resolve_repository(run.repo).repository
    accepted = run.ports.intake.verify_intake(repository, 42)
    store = BindingStore(
        run.ledger.directory.parent.parent, repository, 42, accepted["content_digest"]
    )
    with StoryLease.acquire(run.ledger, ttl_seconds=30) as lease, monkeypatch.context() as patch:
        patch.setattr(lease, "owner", dict(lease.owner, pid=lease.owner["pid"] + 1))
        with pytest.raises(ValueError, match="replan_not_proven"):
            prove_replan(lease, store, accepted, run.run_dir, run.ports.clock)


def test_concurrent_replans_commit_once(preflight_block: BlockedRun) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(2)

    def request() -> bool:
        ready.wait(timeout=10)
        try:
            preflight_block.clear()
        except (StoryBusyError, ValueError):
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(request) for _ in range(2)]
    assert sum(f.result() for f in results) == 1
    assert sum("replan" in e.fields for e in preflight_block.ledger.fold()) == 1


class Interrupted(BaseException):
    """Simulated process exit; normal stage error handling must not catch this."""


def _request_replacement(
    run: BlockedRun, *, approval: Any = APPROVAL, planner: Any = None, checker: Any = None
) -> WorkGraph:
    assert run.clear().state is StoryState.INTAKE
    for expected in (
        StoryState.RESEARCH,
        StoryState.SPECIFY,
        StoryState.WAIT_APPROVAL,
        StoryState.PLAN,
    ):
        assert advance(run.repo, 42, ports=run.ports).state is expected
    graph = replace(run.graph, nodes=(replace(run.graph.nodes[0], node_id="replacement"),))

    def invoke(ctx: Any) -> WorkGraph:
        run.calls.append("replacement")
        archive = run.run_dir / "prior-plan"
        assert not verify_run_receipt(archive, repair=False)
        assert (archive / "events.jsonl").read_bytes() == (
            run.run_dir / "events.jsonl"
        ).read_bytes()
        EventLog(run.run_dir / "events.jsonl").emit("plan_started", route_id="cc/replan", attempt=1)
        return graph if planner is None else planner(ctx, graph)

    deps = {
        "planner": invoke,
        "change_id": APPROVAL.change_id,
        "design_checker": checker or (lambda **_: (approval, None)),
    }
    port = make_plan_port(root=run.repo, home=run.ports.home, issue=42, deps=deps)
    run.ports = replace(run.ports, stages={**run.ports.stages, StoryState.PLAN: port})
    return graph


def test_replan_consumes_authorization_once(preflight_block: BlockedRun) -> None:
    run = preflight_block
    original = {
        name: (run.run_dir / name).read_bytes()
        for name in ("graph.json", "events.jsonl", "receipt.json")
    }
    expected = _request_replacement(run)
    budget = restore_budget(run.ledger)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.EXECUTE
    assert run.calls == ["plan", "execute", "replacement"]
    archive = run.run_dir / "prior-plan"
    assert all((archive / name).read_bytes() == raw for name, raw in original.items())
    assert not verify_run_receipt(archive, repair=False)
    assert (run.run_dir / "events.jsonl").read_bytes().startswith(original["events.jsonl"])
    payload = json.loads((run.run_dir / "graph.json").read_bytes())
    assert WorkGraph.from_dict(payload) == expected
    entries = run.ledger.fold()
    (request,) = [e for e in entries if "replan" in e.fields]
    (link,) = [e for e in entries if e.kind == "plan_replaced"]
    assert link.fields["request_digest"] == request.sha256
    assert link.fields["prior_graph_digest"] == run.graph.digest()
    assert link.fields["graph_digest"] == expected.digest()
    assert (
        link.fields["execution_base"]
        == payload["execution_base"]
        == request.fields["replan"]["execution_base"]
    )
    assert link.fields["events_bytes"] == len(original["events.jsonl"])
    assert link.fields["checkpoint_digest"] == next(
        e.sha256 for e in entries if e.kind == "checkpoint"
    )
    after = restore_budget(run.ledger)
    assert after.spent == budget.spent | {"plan": 2}
    assert after.deadline == budget.deadline and not after.unmatched


@pytest.mark.parametrize(
    "boundary",
    [
        "debit",
        "archive_complete",
        "replan_started",
        "planner_returned",
        "replan_staged",
        "published_file",
        "plan_replaced",
        "outcome",
        "transition",
    ],
)
def test_replan_crash_boundaries(
    preflight_block: BlockedRun, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    run = preflight_block
    expected = _request_replacement(run)
    old = (run.run_dir / "graph.json").read_bytes()
    append = StoryLease.append

    def stop(self: StoryLease, kind: str, fields: dict[str, Any], **kwargs: Any) -> None:
        if (boundary, kind) in {
            ("archive_complete", "replan_started"),
            ("planner_returned", "replan_staged"),
            ("published_file", "plan_replaced"),
        }:
            raise Interrupted
        append(self, kind, fields, **kwargs)
        if kind == boundary:
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(StoryLease, "append", stop)
        with pytest.raises(Interrupted):
            advance(run.repo, 42, ports=run.ports)
    if boundary == "transition":
        assert (
            next(e for e in reversed(run.ledger.fold()) if e.kind == "transition").fields["to"]
            == "EXECUTE"
        )
    else:
        result = advance(run.repo, 42, ports=run.ports)
        if boundary in ("replan_started", "planner_returned"):
            assert result.state is StoryState.BLOCKED
            assert (run.run_dir / "graph.json").read_bytes() == old
        else:
            assert result.state is StoryState.EXECUTE
    assert run.calls.count("replacement") == (0 if boundary == "replan_started" else 1)
    assert restore_budget(run.ledger).spent["plan"] == 2
    entries = run.ledger.fold()
    assert len([e for e in entries if e.kind == "debit" and e.fields["budget"] == "plan"]) == 2
    assert len([e for e in entries if e.kind == "outcome" and e.fields.get("stage") == "PLAN"]) == 2
    if boundary not in ("replan_started", "planner_returned"):
        assert (
            WorkGraph.from_dict(json.loads((run.run_dir / "graph.json").read_bytes())) == expected
        )
        assert sum(e.kind == "plan_replaced" for e in entries) == 1
    assert not verify_run_receipt(run.run_dir / "prior-plan", repair=False)


@pytest.mark.parametrize(
    "case",
    [
        "design_digest",
        "merge_sha",
        "content_digest",
        "base",
        "graph",
        "receipt",
        "events",
        "partial_archive",
    ],
)
def test_replan_rechecks_before_invoking(preflight_block: BlockedRun, case: str) -> None:
    run = preflight_block
    approval = SimpleNamespace(**vars(APPROVAL))
    if case in ("design_digest", "merge_sha", "content_digest"):
        setattr(approval, case, "c" * len(getattr(approval, case)))
    _request_replacement(run, approval=approval)
    if case == "base":
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "drift",
                "--allow-empty",
            ],
            cwd=run.repo,
            check=True,
        )
    if case in ("graph", "receipt", "events"):
        path = run.run_dir / ("events.jsonl" if case == "events" else f"{case}.json")
        path.write_bytes(path.read_bytes() + b" ")
    if case == "partial_archive":
        (run.run_dir / "prior-plan").mkdir()
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert run.calls == ["plan", "execute"]
    assert not any(e.kind == "replan_started" for e in run.ledger.fold())


@pytest.mark.parametrize(
    "case",
    ["competing_graph", "archive", "deadline", "intake", "worker", "active_reservation", "suffix"],
)
def test_replan_recovery_cannot_adopt_conflicting_evidence(
    preflight_block: BlockedRun, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    run = preflight_block
    _request_replacement(run)
    append = StoryLease.append

    def stop(self: StoryLease, kind: str, fields: dict[str, Any], **kwargs: Any) -> None:
        append(self, kind, fields, **kwargs)
        if kind == "replan_staged":
            raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(StoryLease, "append", stop)
        with pytest.raises(Interrupted):
            advance(run.repo, 42, ports=run.ports)
    if case == "competing_graph":
        (run.run_dir / "graph.json").write_text("{}")
    elif case == "archive":
        (run.run_dir / "prior-plan" / "events.jsonl").write_bytes(b"")
    elif case == "worker":
        (run.run_dir / "context_artifacts").mkdir()
    elif case == "active_reservation":
        (run.run_dir / "run.json").write_text("{}")
    elif case == "suffix":
        EventLog(run.run_dir / "events.jsonl").emit("dispatch", "widget", route_id="cc/worker")
    elif case == "deadline":
        run.ports = replace(run.ports, clock=lambda: restore_budget(run.ledger).deadline)
    else:
        monkeypatch.setattr(
            run.ports.intake, "recheck_eligibility", lambda *_: {"status": "newer_acceptance"}
        )
    old = (run.run_dir / "graph.json").read_bytes()
    if case == "intake":
        with pytest.raises(ValueError, match="superseded"):
            advance(run.repo, 42, ports=run.ports)
    else:
        assert advance(run.repo, 42, ports=run.ports).state in (
            StoryState.BLOCKED,
            StoryState.FAILED,
        )
    assert (run.run_dir / "graph.json").read_bytes() == old
    assert run.calls.count("replacement") == 1
    assert not any(e.kind == "plan_replaced" for e in run.ledger.fold())


@pytest.mark.parametrize(
    "case", ["archive_graph", "planner_base", "planner_error", "invalid_result", "worker_event"]
)
def test_replan_never_publishes_uncertain_result(preflight_block: BlockedRun, case: str) -> None:
    run = preflight_block
    old = (run.run_dir / "graph.json").read_bytes()

    def planner(ctx: Any, graph: WorkGraph) -> Any:
        if case == "archive_graph":
            (run.run_dir / "prior-plan" / "graph.json").write_bytes(b"{}")
        elif case == "planner_base":
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.org",
                    "commit",
                    "-qm",
                    "drift",
                    "--allow-empty",
                ],
                cwd=run.repo,
                check=True,
            )
        elif case == "planner_error":
            raise RuntimeError("planner failed after dispatch")
        elif case == "invalid_result":
            return {"nodes": []}
        elif case == "worker_event":
            EventLog(run.run_dir / "events.jsonl").emit("dispatch", "widget", route_id="cc/worker")
        return graph

    _request_replacement(run, planner=planner)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert (run.run_dir / "graph.json").read_bytes() == old
    assert not any(e.kind == "plan_replaced" for e in run.ledger.fold())
    assert restore_budget(run.ledger).spent["plan"] == 2
    assert run.calls.count("replacement") == 1


@pytest.mark.parametrize(
    "case", ["revoked", "superseded", "lost_start", "no_start", "empty_route", "invalid_attempt"]
)
def test_replan_requires_current_approval_and_planner_start(
    preflight_block: BlockedRun, case: str
) -> None:
    run = preflight_block
    path = run.run_dir / "events.jsonl"
    prefix = path.read_bytes()
    original = (run.run_dir / "graph.json").read_bytes()

    def checker(**kwargs: Any) -> Any:
        if "replacement" in run.calls:
            if case == "revoked":
                return None, "revoked"
            if case == "superseded":
                return SimpleNamespace(**(vars(APPROVAL) | {"design_digest": "0" * 64})), None
        return APPROVAL, None

    def planner(ctx: Any, graph: WorkGraph) -> WorkGraph:
        if case == "lost_start":
            path.write_bytes(prefix)
        elif case in {"no_start", "empty_route", "invalid_attempt"}:
            path.write_bytes(prefix)
            EventLog(path).emit(
                "plan_context" if case == "no_start" else "plan_started",
                route_id="" if case == "empty_route" else "cc/planner",
                attempt=0 if case == "invalid_attempt" else 1,
            )
        return graph

    _request_replacement(run, planner=planner, checker=checker)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert run.calls.count("replacement") == 1
    assert (run.run_dir / "graph.json").read_bytes() == original
    assert not any(e.kind in {"replan_staged", "plan_replaced"} for e in run.ledger.fold())


@pytest.mark.parametrize("boundary", ["staged", "renamed"])
def test_replan_rechecks_stream_at_publication(
    preflight_block: BlockedRun, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from verdict.story_lifecycle import replan

    run = preflight_block
    _request_replacement(run)
    original = (run.run_dir / "graph.json").read_bytes()
    append, write = StoryLease.append, replan._atomic_write_bytes

    def intervene() -> None:
        EventLog(run.run_dir / "events.jsonl").emit("dispatch", "widget", route_id="cc/worker")

    def after_stage(self: StoryLease, kind: str, fields: dict[str, Any]) -> None:
        append(self, kind, fields)
        if kind == "replan_staged" and boundary == "staged":
            intervene()

    def after_rename(path: Path, raw: bytes) -> None:
        write(path, raw)
        if path == run.run_dir / "graph.json" and boundary == "renamed":
            intervene()

    monkeypatch.setattr(StoryLease, "append", after_stage)
    monkeypatch.setattr(replan, "_atomic_write_bytes", after_rename)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert not any(e.kind == "plan_replaced" for e in run.ledger.fold())
    if boundary == "staged":
        assert (run.run_dir / "graph.json").read_bytes() == original


def _published(run: BlockedRun, *, reused: bool = False) -> WorkGraph:
    def replacement(ctx: Any, graph: WorkGraph) -> WorkGraph:
        return (
            replace(graph, nodes=(replace(graph.nodes[0], node_id="widget"),)) if reused else graph
        )

    graph = _request_replacement(run, planner=replacement)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.EXECUTE
    return replacement(None, graph)


@pytest.mark.parametrize("reused", [False, True])
def test_replanned_checkpoint_and_receipt_isolation(
    preflight_block: BlockedRun, reused: bool
) -> None:
    run = preflight_block
    graph = _published(run, reused=reused)
    key = graph.nodes[0].node_id
    nodes = {key: NodeRun(graph.nodes[0])}
    controls: set[str] = set()
    supervisor = SupervisorState(0, 0)
    before = restore_budget(run.ledger)
    counts = restore_checkpoint(run.ledger, nodes, controls, supervisor)
    assert controls == {"control-before-replan"}
    assert supervisor == SupervisorState(2, before.deadline)
    assert counts["prior_counter"] == 7 and counts["plan"] == 2 and counts["execute"] == 1
    assert nodes[key].attempt == 0 and not nodes[key].failures
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert not verify_run_receipt(run.run_dir, repair=False)
    assert not verify_run_receipt(run.run_dir / "prior-plan", repair=False)
    receipt = json.loads((run.run_dir / "receipt.json").read_bytes())
    events = (run.run_dir / "events.jsonl").read_bytes()
    assert receipt["event_count"] == len(events.splitlines())
    assert receipt["events_digest"] == "sha256:" + hashlib.sha256(events).hexdigest()
    assert [row["node_id"] for row in receipt["nodes"]] == [key]
    assert len(receipt["nodes"][0]["attempts"]) == 1
    assert (
        sum(e["route_id"] == "cc/replan" for e in receipt["planner_attempts"] if "route_id" in e)
        == 1
    )
    assert restore_budget(run.ledger).spent["execute"] == 2
    assert restore_budget(run.ledger).deadline == before.deadline
    # A later restore uses the new checkpoint, not another empty generation.
    nodes[key].attempt = 2
    nodes[key].excluded_routes.add("cc/tried")
    with StoryLease.acquire(run.ledger, ttl_seconds=30) as lease:
        checkpoint(lease, nodes, controls | {"control-after"}, supervisor, counts)
    resumed = {key: NodeRun(graph.nodes[0])}
    ids: set[str] = set()
    counts = restore_checkpoint(run.ledger, resumed, ids, supervisor)
    assert resumed[key].attempt == 2 and resumed[key].excluded_routes == {"cc/tried"}
    assert ids == {"control-before-replan", "control-after"}
    assert counts["execute"] == 2 and counts["prior_counter"] == 7
    with pytest.raises(CheckpointUnrestorableError):
        restore_checkpoint(run.ledger, {"foreign": NodeRun(graph.nodes[0])}, set(), supervisor)


def test_replanned_receipt_is_checked_against_the_bytes_already_read(
    preflight_block: BlockedRun,
) -> None:
    """A resume that appends after the read changes neither the receipt nor the events checked."""
    run = preflight_block
    graph = _published(run)
    log = EventLog(run.run_dir / "events.jsonl")
    log.emit("run_started", run_id=run.run_dir.name, goal=graph.goal)
    log.emit("run_finished", outcome="BLOCKED", reason="cancelled")
    receipt = write_run_receipt(run.run_dir).read_bytes()
    events = log.path.read_bytes()
    with log.path.open("ab") as stream:
        stream.write(b'{"seq": ')  # A second read would find a line that is still being written.
    assert verify_run_receipt(run.run_dir, repair=False)
    (run.run_dir / "receipt.json").write_bytes(b"{")
    assert not verify_run_receipt_from_bytes(receipt, events, run.run_dir)
    assert verify_run_receipt_from_bytes(receipt, log.path.read_bytes(), run.run_dir)
    assert verify_run_receipt_from_bytes(b"{", events, run.run_dir)


def test_replanned_receipt_does_not_inherit_reused_node_failure(
    preflight_block: BlockedRun,
) -> None:
    run = preflight_block
    graph = _published(run, reused=True)
    events = EventLog(run.run_dir / "events.jsonl")
    events.emit("run_started", run_id=run.run_dir.name, goal=graph.goal)
    events.emit("node_state", "widget", state="BLOCKED", reason="cancelled")
    events.emit("run_finished", outcome="BLOCKED", reason="cancelled")
    receipt = json.loads(write_run_receipt(run.run_dir).read_bytes())
    assert receipt["nodes"][0]["attempts"] == []
    assert receipt["route_identity_summary"]["attempts"] == 0
    assert not verify_run_receipt(run.run_dir, repair=False)


@pytest.mark.parametrize(
    "case",
    [
        "archive_graph",
        "archive_receipt",
        "archive_events",
        "missing_archive",
        "prefix",
        "planner_suffix",
        "active_graph",
        "link",
        "missing_link",
        "duplicate_link",
        "missing_transition",
        "missing_ledger",
        "foreign_identity",
        "foreign_start",
        "foreign_node",
        "stale_fence",
        "orphan_request",
        "deep_row",
    ],
)
def test_replanned_proof_tampering_blocks_execution_and_verification(
    preflight_block: BlockedRun, case: str
) -> None:
    run = preflight_block
    graph = _published(run, reused=True)
    archive = run.run_dir / "prior-plan"
    events = EventLog(run.run_dir / "events.jsonl")
    events.emit("run_started", run_id=run.run_dir.name, goal=graph.goal)
    events.emit("run_finished", outcome="BLOCKED", reason="cancelled")
    write_run_receipt(run.run_dir)
    assert not verify_run_receipt(run.run_dir, repair=False)
    if case.startswith("archive_"):
        name = case.removeprefix("archive_")
        path = archive / ("events.jsonl" if name == "events" else f"{name}.json")
        path.write_bytes(path.read_bytes() + b" ")
    elif case == "missing_archive":
        archive.rename(run.repo / "removed")
    elif case in ("prefix", "planner_suffix"):
        path = run.run_dir / "events.jsonl"
        raw = path.read_bytes()
        prior = b"cc/planner" if case == "prefix" else b"cc/replan"
        assert prior in raw
        path.write_bytes(raw.replace(prior, b"cc/forged"))
    elif case == "active_graph":
        path = run.run_dir / "graph.json"
        path.write_text(json.dumps(json.loads(path.read_bytes()) | {"goal": "different"}))
    elif case == "foreign_identity":
        path = run.run_dir / "graph.json"
        path.write_text(json.dumps(json.loads(path.read_bytes()) | {"repository": "other/repo"}))
    elif case == "foreign_start":
        events.emit("run_started", run_id="other", goal=graph.goal)
    elif case == "foreign_node":
        events.emit("dispatch", "client", route_id="cc/unexpected", attempt=1)
    elif case == "deep_row":
        path = run.run_dir / "events.jsonl"
        path.write_bytes(path.read_bytes() + b"[" * 200_000 + b"]" * 200_000 + b"\n")
    elif case == "missing_ledger":
        run.ledger.path.unlink()
    else:
        entries = run.ledger.fold()
        run.ledger.path.unlink()
        if case == "orphan_request":
            archive.rename(run.repo / "removed")
        if case == "stale_fence":
            entries = [
                replace(e, fence=e.fence - 1) if e.kind == "plan_replaced" else e for e in entries
            ]
            _write_ledger_entries(run.ledger, entries)
        else:
            for e in entries:
                if case == "orphan_request" and e.kind in {
                    "replan_started",
                    "replan_staged",
                    "plan_replaced",
                }:
                    continue
                if e.kind == "plan_replaced":
                    if case == "missing_link":
                        continue
                    if case == "link":
                        e.fields["events_bytes"] += 1
                    if case == "duplicate_link":
                        run.ledger.append(e.kind, e.fields, fence=e.fence)
                if (
                    case == "missing_transition"
                    and e.fields.get("event") == "plan_created"
                    and e.fields["evidence"]["graph_digest"] != run.graph.digest()
                ):
                    continue
                run.ledger.append(e.kind, e.fields, fence=e.fence)
    assert verify_run_receipt(run.run_dir, repair=False)
    if case == "missing_ledger":
        return
    with pytest.raises(CheckpointUnrestorableError):
        restore_checkpoint(
            run.ledger, {"widget": NodeRun(graph.nodes[0])}, set(), SupervisorState(0, 0)
        )
    if case != "missing_transition":
        before = run.calls.copy()
        assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
        assert run.calls == before


@pytest.mark.parametrize("case", ["base", "forged_current_plan", "sequence_gap"])
def test_replanned_run_rechecks_effective_inputs(preflight_block: BlockedRun, case: str) -> None:
    run = preflight_block
    graph = _published(run)
    if case == "base":
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "drift",
                "--allow-empty",
            ],
            cwd=run.repo,
            check=True,
        )
    else:
        path = run.run_dir / "events.jsonl"
        log = EventLog(path)
        log.emit("run_started", run_id=run.run_dir.name, goal=graph.goal)
        if case == "forged_current_plan":
            log.emit("plan_ready", nodes=run.graph.to_dict()["nodes"])
        else:
            last = json.loads(path.read_bytes().splitlines()[-1])
            last["seq"] += 2
            with path.open("a") as stream:
                stream.write(json.dumps(last) + "\n")
    before = run.calls.copy()
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert run.calls == before


def test_replanned_execute_resumes_after_checkpoint(
    preflight_block: BlockedRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = preflight_block
    graph = _published(run, reused=True)
    append = StoryLease.append

    def interrupt(self: StoryLease, kind: str, fields: dict[str, Any]) -> None:
        if kind == "transition" and fields.get("event") == "block":
            raise Interrupted
        append(self, kind, fields)

    with monkeypatch.context() as patch:
        patch.setattr(StoryLease, "append", interrupt)
        with pytest.raises(Interrupted):
            advance(run.repo, 42, ports=run.ports)
    assert advance(run.repo, 42, ports=run.ports).state is StoryState.BLOCKED
    assert run.calls == ["plan", "execute", "replacement", "execute", "execute"]
    controls: set[str] = set()
    supervisor = SupervisorState(0, 0)
    counts = restore_checkpoint(
        run.ledger, {"widget": NodeRun(graph.nodes[0])}, controls, supervisor
    )
    assert counts["prior_counter"] == 7 and counts["execute"] == 3
    assert supervisor == SupervisorState(2, restore_budget(run.ledger).deadline)
    assert controls == {"control-before-replan"}
    assert not verify_run_receipt(run.run_dir, repair=False)
    assert not verify_run_receipt(run.run_dir / "prior-plan", repair=False)


def test_plain_clear_reuses_plan_without_authorization(preflight_block: BlockedRun) -> None:
    run = preflight_block
    clear_block(run.repo, 42, ports=run.ports, reason="retry")
    for _ in range(5):
        result = advance(run.repo, 42, ports=run.ports)
    assert result.state is StoryState.EXECUTE
    assert run.calls == ["plan", "execute"]
    assert not any("replan" in e.fields for e in run.ledger.fold())
