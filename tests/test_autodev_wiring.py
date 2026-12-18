from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from verdict.autodev_run import AUTODEV_SCOPE, AutodevError
from verdict.autodev_run import run_autodev as _run_autodev
from verdict.decomposer import Decomposer, DecompositionConfig, DecompositionError
from verdict.orchestration.contracts import CapacityClass, EligibilityStage, RouteVerdict
from verdict.patch_executor import PatchExecutor, PatchExecutorConfig
from verdict.receipt_store import ReceiptStore
from verdict.session_economics import ConcreteRoute

PLAN = [
    {
        "unit_id": "fix-a",
        "objective": "drop the unused import in a.py",
        "owned_files": ["a.py"],
        "verification_command": [sys.executable, "-m", "ruff", "check", "--select", "F401", "a.py"],
        "context": "",
    },
    {
        "unit_id": "fix-b",
        "objective": "drop the unused import in b.py",
        "owned_files": ["b.py"],
        "verification_command": [sys.executable, "-m", "ruff", "check", "--select", "F401", "b.py"],
        "context": "",
    },
]

A_DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1 @@
-import os
 x = 1
"""

ESCAPING_DIFF = """diff --git a/b.py b/b.py
--- a/b.py
+++ b/b.py
@@ -1,2 +1 @@
-import os
 y = 2
"""


def run_autodev(*args: Any, **kwargs: Any) -> Any:
    """Supply the explicit optimizer fixture required by the launch API."""
    if kwargs.get("execution_path_decision") is None:
        from tests.test_worker_launch_authority import _decision

        kwargs["execution_path_decision"] = _decision(
            ConcreteRoute(
                "cheap/model",
                "http://127.0.0.1:20128/v1",
                "fixture-provider",
                "cheap/model",
                "fixture",
                1,
                True,
            )
        )
    return _run_autodev(*args, **kwargs)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "."], cwd=tmp_path, check=True)
    (tmp_path / "a.py").write_text("import os\nx = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("import os\ny = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


@pytest.fixture(autouse=True)
def _permissive_planner_band(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch compute_planner_bands so every inventory route is in the frontier band.

    test_autodev_wiring.py tests autodev wiring, not band computation (that lives in
    test_planner_band.py).  Without live metadata, bands are empty and
    ``_live_planner_models`` raises.  This fixture makes every inventory route a
    frontier candidate so the wiring tests can exercise the planner wiring without
    a real metadata store.

    Scores are assigned in inventory order (first route = 90, second = 89, …).
    ADR-051 D5 uses score as the primary sort key (highest score first), with cost
    class as a tiebreaker only for routes that have an identical score.  A route that
    appears earlier in the inventory receives a higher band score and therefore sorts
    first; cost class does not reorder routes with different scores.
    """
    from verdict.planner_band import BandComputation, _strip_suffix

    def _permissive_compute(
        inventory_route_ids: Any, metadata: Any, identity_map: Any, *, config: Any, now: Any
    ) -> BandComputation:
        seen: dict[str, int] = {}
        for route_id in inventory_route_ids:
            stripped = _strip_suffix(str(route_id))
            if stripped not in seen:
                seen[stripped] = len(seen)
        model_scores = {k: 90.0 - i for k, i in seen.items()}
        all_stripped = frozenset(seen)
        model_ranks = {k: i for k, i in seen.items()}
        return BandComputation(
            frontier_model_keys=all_stripped,
            fallback_model_keys=frozenset(),
            cutoff_frontier=0.0,
            cutoff_fallback=0.0,
            rated_models=len(all_stripped),
            fetched_at="2026-11-23T09:00:00Z",
            model_scores=model_scores,
            model_ranks=model_ranks,
        )

    monkeypatch.setattr("verdict.planner_band.compute_planner_bands", _permissive_compute)


def _decomposer(
    plan: Any,
    *,
    usage: dict[str, int] | None = None,
    model: str = "cheap/model",
    base_url: str = "http://127.0.0.1:20128/v1",
) -> Decomposer:
    content = plan if isinstance(plan, str) else json.dumps(plan)

    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        body: dict[str, Any] = {"choices": [{"message": {"content": content}}]}
        if usage is not None:
            body["usage"] = usage
        return {"status_code": 200, "body": body}

    return Decomposer(DecompositionConfig(model=model, base_url=base_url), transport=transport)


def _executor(
    repo: Path,
    diffs: dict[str, str],
    *,
    model: str = "cheap/model",
    base_url: str = "http://127.0.0.1:20128/v1",
) -> PatchExecutor:
    """Serve a diff per unit, keyed by the owned file named in the prompt."""

    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        prompt = str(payload["messages"][-1]["content"])
        content = next((d for name, d in diffs.items() if f"- {name}" in prompt), "no diff")
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    return PatchExecutor(
        repo, PatchExecutorConfig(model=model, base_url=base_url), transport=transport
    )


def test_decomposition_yields_more_than_one_validated_unit(repo: Path) -> None:
    result = _decomposer(PLAN).decompose("fix ruff errors", repo_root=repo)

    assert len(result.units) == 2
    assert all(u.verification_command for u in result.units)


def test_unit_lacking_a_verification_command_fails_decomposition(repo: Path) -> None:
    broken = [dict(PLAN[0], verification_command=[])]

    with pytest.raises(DecompositionError):
        _decomposer(broken).decompose("fix ruff errors", repo_root=repo)


def test_full_loop_verifies_units_and_persists_receipts(repo: Path, tmp_path: Path) -> None:
    db = tmp_path / "receipts.db"
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(db),
        decomposer=_decomposer(PLAN, usage={"prompt_tokens": 800, "completion_tokens": 200}),
        executor=_executor(repo, {"a.py": A_DIFF, "b.py": ESCAPING_DIFF}),
        mechanical=False,
    )

    assert report.units_planned == 2
    assert len(report.verified) == 2, report.summary()
    assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"

    # The split is measured, not estimated.
    assert report.orchestrator_usage.total_tokens == 1000
    assert report.executor_usage.total_tokens == 240
    assert report.to_dict()["tokens"]["expensive_share"] == pytest.approx(1000 / 1240, rel=1e-3)

    # One receipt per unit, and it survives the process holding the handle.
    reopened = ReceiptStore(db)
    records = reopened.query_receipts(scope=AUTODEV_SCOPE)
    assert len(records) == 2
    assert {r.payload["unit_id"] for r in records} == {"fix-a", "fix-b"}
    assert all(r.payload["verified"] for r in records)


def test_receipts_keep_the_measured_token_counts(repo: Path, tmp_path: Path) -> None:
    """The store redacts `*_tokens` keys by default; the split needs the numbers."""
    db = tmp_path / "receipts.db"
    run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(db),
        decomposer=_decomposer([PLAN[0]]),
        executor=_executor(repo, {"a.py": A_DIFF}),
        mechanical=False,
    )

    usage = ReceiptStore(db).query_receipts(scope=AUTODEV_SCOPE)[0].payload["usage"]
    assert usage["prompt_tokens"] == 100
    assert usage["completion_tokens"] == 20
    assert usage["total_tokens"] == 120


def test_out_of_bounds_patch_leaves_the_unit_unverified(repo: Path) -> None:
    stray = """diff --git a/b.py b/b.py
--- a/b.py
+++ b/b.py
@@ -1,2 +1 @@
-import os
 y = 2
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,2 @@
 import os
-x = 1
+x = 99
"""
    store = ReceiptStore(":memory:")
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[1]]),
        executor=_executor(repo, {"b.py": stray}),
        mechanical=False,
    )

    assert len(report.failed) == 1
    assert "outside the unit boundary" in report.failed[0].reason
    assert (repo / "a.py").read_text(encoding="utf-8") == "import os\nx = 1\n"
    assert (repo / "b.py").read_text(encoding="utf-8") == "import os\ny = 2\n"
    assert store.query_receipts(scope=AUTODEV_SCOPE)[0].payload["verified"] is False


def test_failing_verification_is_recorded_as_a_failure(repo: Path) -> None:
    # The patch applies but leaves the F401 in place, so the unit's own command fails.
    noop = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,2 @@
 import os
-x = 1
+x = 2
"""
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(":memory:"),
        decomposer=_decomposer([PLAN[0]]),
        executor=_executor(repo, {"a.py": noop}),
        mechanical=False,
    )

    assert len(report.failed) == 1
    assert "verification exited" in report.failed[0].reason


def test_mechanical_tier_fixes_units_at_zero_tokens(repo: Path) -> None:
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(":memory:"),
        decomposer=_decomposer(PLAN, usage={"prompt_tokens": 800, "completion_tokens": 200}),
        executor=_executor(repo, {}),  # would return "no diff" and fail
        mechanical=True,
    )

    assert len(report.verified) == 2, report.summary()
    assert len(report.mechanical) == 2
    assert report.executor_usage.total_tokens == 0
    assert all(o.model == "none" for o in report.mechanical)
    assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_units_are_attributed_their_own_changes_not_the_whole_dirty_tree(repo: Path) -> None:
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(":memory:"),
        decomposer=_decomposer(PLAN),
        executor=_executor(repo, {"a.py": A_DIFF, "b.py": ESCAPING_DIFF}),
        mechanical=False,
    )

    by_id = {o.unit_id: o for o in report.outcomes}
    assert by_id["fix-a"].changed_files == ("a.py",)
    # fix-b runs second, with a.py already dirty; it must not inherit that change.
    assert by_id["fix-b"].changed_files == ("b.py",)


def test_a_partial_mechanical_fix_is_still_attributed_when_the_unit_fails(repo: Path) -> None:
    """`ruff --fix` writes before the tier decides; those edits must be reported.

    The unit owns a file with one auto-fixable import and one error ruff cannot
    fix, so the mechanical tier repairs part of it and then declines the unit.
    The model tier then fails. The tree changed regardless, and a report that
    said `changed_files=[]` would understate what the run did to the repo.
    """
    (repo / "a.py").write_text("import os\nundefined_name\n", encoding="utf-8")
    unit = dict(
        PLAN[0],
        verification_command=[sys.executable, "-m", "ruff", "check", "--select", "F", "a.py"],
    )

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(":memory:"),
        decomposer=_decomposer([unit]),
        executor=_executor(repo, {}),  # returns "no diff", so the model tier fails
        mechanical=True,
    )

    outcome = report.outcomes[0]
    assert outcome.verified is False
    assert outcome.tier == "model"
    assert outcome.changed_files == ("a.py",)
    assert "import os" not in (repo / "a.py").read_text(encoding="utf-8")


def test_run_requires_a_git_repository(tmp_path: Path) -> None:
    with pytest.raises(AutodevError, match="not a git repository"):
        run_autodev("x", tmp_path, decomposer=_decomposer(PLAN))


def test_missing_provider_usage_is_reported_as_unknown(repo: Path) -> None:
    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {"status_code": 200, "body": {"choices": [{"message": {"content": A_DIFF}}]}}

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(":memory:"),
        decomposer=_decomposer([PLAN[0]]),
        executor=PatchExecutor(
            repo,
            PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
            transport=transport,
        ),
        mechanical=False,
    )

    assert report.unreported_units == ("fix-a",)
    assert "not estimated" in report.summary()


def test_legacy_default_routes_fail_closed_without_execution_path_decision() -> None:
    from verdict.autodev_run import (
        _resolve_default_executor_model,
        _resolve_default_orchestrator_model,
    )

    with pytest.raises(AutodevError, match="ExecutionPathDecision"):
        _resolve_default_executor_model()
    with pytest.raises(AutodevError, match="ExecutionPathDecision"):
        _resolve_default_orchestrator_model()


def _public_request_payload() -> dict[str, Any]:
    return {
        "schema_version": "1",
        "trajectory_id": "traj-cli-authority",
        "slice_id": "slice-cli-authority",
        "acceptance_criteria": ["worker launches only on the selected route"],
        "proof_criteria": ["selected and served identities match"],
        "candidates": [
            {
                "strategy": "direct_cheap",
                # Route id must match the fixture live snapshot's admitted id
                # (BOD-432 preparation path) so the pool can build a trusted
                # receipt for it.
                "route_id": "provider/model",
                "gateway": "http://gateway.test/v1",
                "provider": "provider-a",
                "model": "provider/model",
                "capability_tier": 2,
                "eligible": True,
                "is_free": True,
                "execution_tokens": 16,
                "verification_tokens": 4,
                "certification_state": "ready",
                "certification_freshness": "fresh",
            }
        ],
    }


def _write_request(path: Path) -> None:
    path.write_text(json.dumps(_public_request_payload()), encoding="utf-8")


def _cli_preparation_service() -> Any:
    """Fixture-loaded IntelligenceService for CLI public-request preparation.

    Mirrors the API's live preparation path (BOD-432): an admit snapshot,
    Core metadata and fresh passports for the requested route, so the pool
    receipt is built without any network call.
    """
    from datetime import datetime, timedelta, timezone

    from verdict.free_tier_admit import snapshot_from_payloads
    from verdict.intelligence import IntelligenceService
    from verdict.metadata.records import (
        SOURCE_MODELS_DEV,
        CapabilityCaps,
        FieldProvenance,
        ModelMetadataRecord,
        ProvenancedField,
        SoftScores,
    )
    from verdict.metadata.store import MetadataSnapshot
    from verdict.model_passports import ModelPassport

    fetched = "2026-10-19T00:00:00Z"

    def prov(value: bool | int | float) -> ProvenancedField:
        return ProvenancedField(
            value=value, provenance=FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=fetched)
        )

    snapshot = snapshot_from_payloads(
        catalog={"data": [{"id": "provider/model", "owned_by": "provider-a"}]},
        free_tier={
            "perModel": [{"modelId": "model", "provider": "provider-a", "freeType": "keyless"}]
        },
        providers={
            "connections": [{"provider": "provider-a", "isActive": True, "testStatus": "active"}]
        },
    )
    metadata = MetadataSnapshot(
        schema_version="1",
        refreshed_at=fetched,
        sources={},
        records=(
            ModelMetadataRecord(
                id="provider/model",
                provider="provider-a",
                omniroute_ids=("provider/model",),
                caps=CapabilityCaps(tools=prov(True), context=prov(128_000)),
                scores=SoftScores(aa_coding=prov(90.0)),
            ),
        ),
    )
    now = datetime.now(timezone.utc)
    passport = ModelPassport(
        provider="provider-a",
        model_id="provider/model",
        auth_state="authorized",
        availability_state="eligible",
        qualified_at=now - timedelta(minutes=1),
        last_verified_timestamp=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=10),
        latency_p95=1.0,
        tool_support=True,
    )
    return IntelligenceService(
        primary_model="provider/model",
        providers={},
        profile="production",
        log_path="",
        log_full_task=False,
        discovery_ttl=60,
        admit_snapshot=snapshot,
        metadata_snapshot=metadata,
        passports={"provider/model": passport},
        admit_now=now,
        context_roots=(),
        mcp_root="",
    )


def _patch_cli_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the CLI/resolver preparation boundary at fixture live evidence."""
    monkeypatch.setattr(
        "verdict.subagent_resolver._preparation_intelligence", _cli_preparation_service
    )


def test_cli_request_file_builds_in_process_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from verdict.autodev_run import _require_launch_decision
    from verdict.cli import _execution_path_decision_from_request_file

    path = tmp_path / "request.json"
    _write_request(path)
    # The core CLI must work without importing the optional FastAPI server module.
    monkeypatch.setitem(sys.modules, "verdict.api", None)
    _patch_cli_preparation(monkeypatch)
    decision = _execution_path_decision_from_request_file(str(path), task="bounded task")
    trusted = _require_launch_decision(decision, surface="test")
    assert trusted.selected_route.model == "provider/model"
    assert trusted.task_slice_id == "slice-cli-authority"


def test_cli_request_file_rejects_invalid_contract(tmp_path: Path) -> None:
    from verdict.cli import _execution_path_decision_from_request_file
    from verdict.execution_path import ExecutionPathError

    path = tmp_path / "request.json"
    path.write_text(json.dumps({"schema_version": "999"}), encoding="utf-8")
    with pytest.raises(ExecutionPathError, match="schema_version"):
        _execution_path_decision_from_request_file(str(path), task="bounded task")


def test_cli_main_supplies_in_process_decision_to_autodev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import verdict.cli as cli

    path = tmp_path / "request.json"
    _write_request(path)
    captured: dict[str, Any] = {}

    def fake_cmd_autodev(*args: Any, **kwargs: Any) -> None:
        captured["args"] = args
        captured.update(kwargs)

    monkeypatch.setattr(cli, "cmd_autodev", fake_cmd_autodev)
    _patch_cli_preparation(monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verdict",
            "autodev",
            "--objective",
            "bounded task",
            "--repo",
            str(tmp_path),
            "--execution-path-request",
            str(path),
        ],
    )
    cli.main()
    decision = captured["execution_path_decision"]
    assert decision.selected_route.model == "provider/model"
    assert decision.task_slice_id == "slice-cli-authority"


def test_cli_packet_execute_binds_request_to_packet_objective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    import verdict.cli as cli

    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps({"objective": "packet task"}), encoding="utf-8")
    request_path = tmp_path / "request.json"
    _write_request(request_path)
    captured: dict[str, Any] = {}

    def fake_execute(*args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(cli, "cmd_autodev_packet_execute", fake_execute)
    _patch_cli_preparation(monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "verdict",
            "autodev",
            "packet",
            "execute",
            "--packet",
            str(packet_path),
            "--repo",
            str(tmp_path),
            "--execution-path-request",
            str(request_path),
        ],
    )
    cli.main()
    decision = captured["execution_path_decision"]
    assert decision.task_slice_id == "slice-cli-authority"
    assert decision.selected_route.model == "provider/model"


def test_resolver_main_launches_from_public_request_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from verdict.subagent_resolver import main as resolver_main

    path = tmp_path / "request.json"
    _write_request(path)
    _patch_cli_preparation(monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "resolver",
            "--role",
            "worker",
            "--execution-path-request",
            str(path),
            "--task",
            "bounded task",
            "--json",
        ],
    )
    assert resolver_main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["model_id"] == "provider/model"
    assert payload["provider"] == "provider-a"


@pytest.mark.parametrize("output_json", [False, True])
def test_cli_dry_run_plans_without_launch_authority(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_json: bool,
) -> None:
    import verdict.autodev_run as autodev
    import verdict.cli as cli
    from verdict.orchestration.contracts import CapacityClass

    planner = _decomposer(PLAN)
    monkeypatch.setattr("verdict.decomposer.Decomposer", lambda config: planner)

    def forbid_execution(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("dry-run must not authorize or execute a worker")

    monkeypatch.setattr(autodev, "_require_launch_decision", forbid_execution)
    monkeypatch.setattr(autodev, "run_autodev", forbid_execution)

    # Mock the eligibility ladder so explicit --orchestrator-model "cheap/model"
    # passes admission (free capacity, task-eligible, not premium-reserved).
    class _FakeRouteVerdict:
        def __init__(self, route_id: str, capacity: CapacityClass) -> None:
            self.route_id = route_id
            self.capacity_class = capacity
            from verdict.orchestration.eligibility import EligibilityStage

            self.reached = EligibilityStage.SELECTED

    class _FakeSelector:
        def select(self, req: Any, *, now: Any) -> Any:
            return None, (_FakeRouteVerdict("cheap/model", CapacityClass.FREE),)

        def capacity_fact(self, route_id: str) -> Any:
            return CapacityClass.FREE, ""

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        lambda gateway, **kwargs: _FakeSelector(),
    )

    cli.cmd_autodev(
        "fix ruff errors",
        str(repo),
        orchestrator_model="cheap/model",
        executor_model=None,
        base_url="http://127.0.0.1:20128/v1",
        dry_run=True,
        output_json=output_json,
    )
    output = capsys.readouterr().out
    if output_json:
        plan = json.loads(output)
        assert plan["unit_count"] == 2
        assert plan["units"][0]["owned_files"] == ["a.py"]
        assert plan["units"][0]["verification_command"] == PLAN[0]["verification_command"]
    else:
        assert "fix-a" in output and "fix-b" in output
        assert "a.py" in output and "b.py" in output
    assert (repo / "a.py").read_text() == "import os\nx = 1\n"
    assert (repo / "b.py").read_text() == "import os\ny = 2\n"


def test_cli_dry_run_explicit_orchestrator_model_paid_refused(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Explicit --orchestrator-model that is paid/inadmissible is refused with named error."""
    import verdict.cli as cli
    from verdict.orchestration.contracts import CapacityClass

    class _FakeRouteVerdict:
        def __init__(self, route_id: str, capacity: CapacityClass) -> None:
            self.route_id = route_id
            self.capacity_class = capacity
            from verdict.orchestration.eligibility import EligibilityStage

            self.reached = EligibilityStage.SELECTED

    class _FakeSelector:
        def select(self, req: Any, *, now: Any) -> Any:
            # mistral/codestral-latest is metered (cost > 0), so inadmissible as planner
            return None, (_FakeRouteVerdict("mistral/codestral-latest", CapacityClass.METERED),)

        def capacity_fact(self, route_id: str) -> Any:
            return CapacityClass.METERED, "positive_price"

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        lambda gateway, **kwargs: _FakeSelector(),
    )

    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_autodev(
            "fix ruff errors",
            str(repo),
            orchestrator_model="mistral/codestral-latest",
            executor_model=None,
            base_url="http://127.0.0.1:20128/v1",
            dry_run=True,
            output_json=True,
        )
    assert excinfo.value.code == 1
    output = capsys.readouterr().out
    reason = json.loads(output)["reason"]
    assert reason.startswith(
        "explicit --orchestrator-model 'mistral/codestral-latest' is not admissible: "
        "pay-per-token routes are not eligible for planning"
    )
    assert "capacity=metered" in reason


@pytest.mark.parametrize("probe_ok", [True, False])
def test_live_bootstrap_requires_observed_probe_and_binds_plan(
    repo: Path, monkeypatch: pytest.MonkeyPatch, probe_ok: bool
) -> None:
    import verdict.autodev_run as autodev
    from verdict.autodev_run import _require_launch_decision

    class Response:
        def __init__(self) -> None:
            self.headers = {"x-omniroute-model": "model:free", "x-omniroute-response-cost": "0"}

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(*args: Any) -> Any:
            kwargs["opener"](None, timeout=1)
            return {
                "status_code": 200,
                "body": {"choices": [{"message": {"content": "OK" if probe_ok else "not OK"}}]},
            }

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_planner_ladder())
    )
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)
    if not probe_ok:
        with pytest.raises(AutodevError, match="probe failed"):
            autodev.prepare_live_autodev(
                "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
            )
        return
    decision, plan, headers = autodev.prepare_live_autodev(
        "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
    )
    assert (
        _require_launch_decision(decision, surface="test").selected_route.model
        == "provider/model:free"
    )
    assert decision.task_slice_id == "fix-a,fix-b"
    assert len(plan.units) == 2
    assert headers["x-omniroute-response-cost"] == "0"


def test_pinned_bootstrap_plans_on_live_ladder_planners(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-406: a pinned executor must not leave the planner unset (no model = refused plan)."""
    import verdict.autodev_run as autodev

    class Response:
        def __init__(self) -> None:
            self.headers = {"x-omniroute-model": "model:free", "x-omniroute-response-cost": "0"}

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(*args: Any) -> Any:
            kwargs["opener"](None, timeout=1)
            return {"status_code": 200, "body": {"choices": [{"message": {"content": "OK"}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_planner_ladder())
    )
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)
    autodev.prepare_live_autodev(
        "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
    )
    assert configs[0].model == FREE_A
    assert configs[0].planner_models == (FREE_A, "agy/gemini-x")


def test_pinned_bootstrap_single_family_proceeds_with_d39(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D39: a single planner family proceeds instead of failing closed; band record is annotated."""
    import verdict.autodev_run as autodev

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder([_route_verdict(FREE_A, rank=0)]),
    )
    _scripted_probe(monkeypatch)
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)
    autodev.prepare_live_autodev(
        "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
    )
    # D39: single-family planner proceeds; band record is annotated
    assert configs[0].planner_models == (FREE_A,)
    assert configs[0].planner_band_records[FREE_A]["single_family_planner"] is True


def test_pinned_bootstrap_no_probe_when_ladder_empty(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an empty ladder (zero planner families), the pinned path fails before probing (BOD-406)."""
    import verdict.autodev_run as autodev

    monkeypatch.setattr("verdict.orchestration.eligibility_report.build_selector", _ladder([]))
    monkeypatch.setattr(
        "verdict.probes.openai_probe_transport",
        lambda *a, **kw: pytest.fail("no probe without a planner"),
    )
    with pytest.raises(AutodevError, match="no_frontier_or_fallback_planner"):
        autodev.prepare_live_autodev(
            "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
        )


# AD-03: without an --executor-model pin, autodev selects its own free executor.

FREE_A = "free/alpha:free"
FREE_B = "free/beta:free"
GATEWAY = "http://127.0.0.1:20128/v1"


def _route_verdict(
    route_id: str,
    *,
    rank: int | None,
    capacity: CapacityClass = CapacityClass.FREE,
    reached: EligibilityStage | None = EligibilityStage.TASK_ELIGIBLE,
    failed_stage: EligibilityStage | None = None,
    reason: str = "ranked",
) -> RouteVerdict:
    return RouteVerdict(
        route_id=route_id,
        provider=route_id.split("/", 1)[0],
        reached=reached,
        failed_stage=failed_stage,
        reason=reason,
        capacity_class=capacity,
        rank=rank,
    )


def _ladder(
    verdicts: Sequence[RouteVerdict],
    built: dict[str, Any] | None = None,
    requirements: list[Any] | None = None,
) -> Any:
    """Fake ``build_selector`` result whose ``select`` returns ``verdicts``."""

    class _Selector:
        def inventory_route_ids(self) -> list[str]:
            return [v.route_id for v in verdicts if "/" in v.route_id]

        def set_planner_band(self, band: Any) -> None:
            pass

        def select(self, req: Any, *, now: Any) -> Any:
            if requirements is not None:
                requirements.append(req)
            return None, tuple(verdicts)

        def capacity_fact(self, route_id: str) -> Any:
            for v in verdicts:
                if str(v.route_id) == route_id:
                    return v.capacity_class, "fixture"
            return CapacityClass.UNKNOWN, "not_in_verdicts"

    def build_selector(gateway: str, **kwargs: Any) -> Any:
        if built is not None:
            built["gateway"] = gateway
            built.update(kwargs)
        return _Selector()

    return build_selector


# Capacity class expected for each (auth, pricing, plan_label) combo:
#   METERED  — positive declared price: fact-proven paid; must never be probed.
#   UNKNOWN  — no cost facts on an apikey connection: allowed under assume_free
#              (ADR-049); probing is permitted.
#   SUBSCRIPTION — oauth connection: prepaid quota; probing is permitted.
#   FREE     — plan_label contains "free" or all-zero pricing: probing is permitted.
# ``expect_zero_probes`` is True only for METERED combos.
@pytest.mark.parametrize("mode", ["unpinned", "pinned", "dry-run", "explicit-dry-run"])
@pytest.mark.parametrize(
    "auth,pricing,plan_label,expect_zero_probes",
    [
        ("apikey", {"input": 1.0, "output": 2.0}, "standard", True),  # METERED
        ("apikey", {}, "standard", False),  # UNKNOWN (assume_free)
        ("oauth", {}, "standard", False),  # SUBSCRIPTION
        ("apikey", {}, "free trial", False),  # FREE (plan_label)
        ("apikey", {"input": 0.0, "output": 0.0}, "standard", False),  # FREE (all_zero)
    ],
)
def test_autodev_never_probes_fact_metered_routes(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_gateway_network: None,
    mode: str,
    auth: str,
    pricing: dict[str, float],
    plan_label: str,
    expect_zero_probes: bool,
) -> None:
    """Fact-metered routes (positive declared price) are never probed by autodev.

    UNKNOWN routes (no cost facts) are allowed under ADR-049 ``assume_free``
    and are not blocked; they may appear in ``attempts``.  FREE and SUBSCRIPTION
    routes are also not blocked.  The test only enforces the METERED guard.
    """
    from tests.test_orch_eligibility import conn, row
    from verdict import autodev_run as autodev
    from verdict import cli
    from verdict.admission import RuntimeEvidence
    from verdict.subagent_selection import HealthResult

    target = "example/gemini-2.5-pro"
    monkeypatch.setattr(
        "verdict.orchestration.run.fetch_inventory", lambda *a, **kw: [row(target, pricing=pricing)]
    )
    monkeypatch.setattr(
        "verdict.orchestration.run.fetch_connections",
        lambda *a, **kw: [conn("example", auth=auth, plan=plan_label)],
    )
    monkeypatch.setattr(
        "verdict.omniroute_health.load_omniroute_health", lambda *a, **kw: RuntimeEvidence()
    )
    attempts: list[str] = []

    def initial_probe(candidate: Any) -> HealthResult:
        attempts.append(candidate.route_id)
        return HealthResult(False, "fixture_refusal")

    def direct_probe(model: str, *args: Any) -> Any:
        attempts.append(model)
        return {"status_code": 402, "body": {}}

    monkeypatch.setattr(
        "verdict.subagent_selection.openai_health_probe", lambda *a, **kw: initial_probe
    )
    monkeypatch.setattr("verdict.probes.openai_probe_transport", lambda *a, **kw: direct_probe)
    monkeypatch.setattr(
        "verdict.actions.verified_models.selection_refresh_hook", lambda *a, **kw: None
    )
    if mode == "pinned":
        with pytest.raises(AutodevError):
            autodev.prepare_live_autodev("fix", repo, model=target, base_url=GATEWAY, api_key=None)
    elif mode == "unpinned":
        with pytest.raises(AutodevError):
            autodev.prepare_live_autodev_selected("fix", repo, base_url=GATEWAY, api_key=None)
    else:
        with pytest.raises(SystemExit) as exc:
            cli.cmd_autodev(
                "fix",
                str(repo),
                orchestrator_model=target if mode == "explicit-dry-run" else None,
                executor_model=None,
                base_url=GATEWAY,
                dry_run=True,
                output_json=True,
            )
        assert exc.value.code == 1
    if expect_zero_probes:
        assert attempts == [], (
            f"METERED route {target!r} was probed ({attempts!r}); "
            "fact-metered routes must never be probed"
        )


def test_autodev_pinned_metered_is_allowed_and_probed(
    repo: Path, monkeypatch: pytest.MonkeyPatch, no_gateway_network: None
) -> None:
    """Pinned METERED executor is allowed and probed; capacity class is recorded in headers.

    Policy update: a METERED pinned route is an explicit operator choice — it
    must NOT be fail-closed.  The probe proceeds, the zero-cost check is bypassed
    for METERED, and ``x-verdict-route-capacity: metered`` appears in the
    returned headers so it flows into the receipt.

    The parametrised ``test_autodev_never_probes_fact_metered_routes`` test
    cannot exercise this path because the single-route inventory makes
    ``_live_planner_models`` required two families before D39; with D39 a single
    family now proceeds.  Two FREE planner families here bypass the D39 path.
    Here we fake the selector so two FREE planner families are available.
    """
    from verdict import autodev_run as autodev

    metered_model = "example/gemini-2.5-pro"

    # Two free planner families (FREE_A="free/alpha:free" → family "alpha:free",
    # "agy/gemini-x" → family "gemini") so ``_live_planner_models`` succeeds.
    # ``capacity_fact`` returns METERED for the pinned model.
    class _MeterAllowSelector:
        def inventory_route_ids(self) -> list[str]:
            return [FREE_A, "agy/gemini-x", metered_model]

        def set_planner_band(self, band: Any) -> None:
            pass

        def select(self, req: Any, *, now: Any) -> Any:
            return None, (
                _route_verdict(FREE_A, rank=0, capacity=CapacityClass.FREE),
                _route_verdict("agy/gemini-x", rank=1, capacity=CapacityClass.FREE),
            )

        def capacity_fact(self, route_id: str) -> tuple[CapacityClass, str]:
            if route_id == metered_model:
                return CapacityClass.METERED, "positive_price"
            return CapacityClass.FREE, "all_zero_pricing"

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        lambda gateway, **kwargs: _MeterAllowSelector(),
    )

    # Non-zero cost confirms the zero-cost check is bypassed for METERED routes.
    attempts = _scripted_probe(monkeypatch, costs={metered_model: "0.05"})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    _decision, _plan, headers = autodev.prepare_live_autodev(
        "fix", repo, model=metered_model, base_url=GATEWAY, api_key=None
    )

    assert metered_model in attempts, f"METERED pinned route {metered_model!r} was not probed"
    assert headers.get("x-verdict-route-capacity") == "metered", (
        f"Expected capacity recorded in headers; got: {headers!r}"
    )


def _planner_ladder() -> list[RouteVerdict]:
    """Two free planner families, so ``_live_planner_models`` can plan (BOD-406)."""
    return [_route_verdict(FREE_A, rank=0), _route_verdict("agy/gemini-x", rank=1)]


def _scripted_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answers: Mapping[str, str] | None = None,
    costs: Mapping[str, str] | None = None,
    served: Mapping[str, str | None] | None = None,
) -> list[str]:
    """Scripted probe transport per route; returns the list of probed route ids.

    ``served`` maps a route id to the ``x-omniroute-model`` header value the
    gateway reports for it; ``None`` omits the header. Routes not in the map
    report the route id minus its first segment, the historical default.
    """
    probed: list[str] = []
    headers: dict[str, str] = {}
    reply = dict(answers or {})
    price = dict(costs or {})
    served_map = dict(served or {})

    class Response:
        def __init__(self) -> None:
            self.headers = dict(headers)

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(model: str, payload: Any, timeout_seconds: float) -> Any:
            probed.append(model)
            headers.clear()
            if model in served_map:
                value = served_map[model]
                if value is not None:
                    headers["x-omniroute-model"] = value
            else:
                headers["x-omniroute-model"] = model.split("/", 1)[1]
            headers["x-omniroute-response-cost"] = price.get(model, "0")
            kwargs["opener"](None, timeout=1)
            content = reply.get(model, "OK")
            return {"status_code": 200, "body": {"choices": [{"message": {"content": content}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.actions.verified_models.selection_refresh_hook", lambda *a, **kw: None
    )
    return probed


def _two_candidate_decision() -> Any:
    """A real optimizer decision over two probed-OK free routes."""
    from verdict.execution_path import optimize_execution_path
    from verdict.subagent_resolver import public_execution_path_request

    def candidate(route_id: str) -> dict[str, Any]:
        return {
            "strategy": "direct_cheap",
            "route_id": route_id,
            "gateway": GATEWAY,
            "provider": route_id.split("/", 1)[0],
            "model": route_id,
            "eligible": True,
            "is_free": True,
            "certification_state": "ready",
            "certification_freshness": "fresh",
            "probe_observed_at": 1_760_000_000.0,
            "probe_headers": {
                "x-omniroute-model": route_id.split("/", 1)[1],
                "x-omniroute-response-cost": "0",
            },
        }

    from dataclasses import replace

    from verdict.candidate_pool import build_live_probe_receipt

    request = {
        "schema_version": "1",
        "trajectory_id": "traj-ad03-selection",
        "slice_id": "fix-a",
        "acceptance_criteria": ["drop the unused import in a.py"],
        "proof_criteria": ["ruff check --select F401 a.py"],
        "candidates": [candidate(FREE_A), candidate(FREE_B)],
    }
    prepared = public_execution_path_request(request, task="fix ruff errors")
    prepared = replace(
        prepared,
        pool_receipt=build_live_probe_receipt(
            objective="fix ruff errors",
            candidates=request["candidates"],
            requirements=request["proof_criteria"],
            now=1_760_000_000.0,
        ),
    )
    return optimize_execution_path(prepared)


def test_prepare_live_autodev_selected_probes_top_n_and_keeps_ladder_order(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    # Deliberately out of rank order: rank, not list order, is the ladder.
    # cc/paid-model is now eligible (SUBSCRIPTION capacity, D22 lifted).
    verdicts = [
        _route_verdict(FREE_B, rank=1, reached=EligibilityStage.SELECTED, reason="selected"),
        _route_verdict("cc/paid-model", rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(FREE_A, rank=0),
        _route_verdict(
            "free/dead:free",
            rank=3,
            reached=EligibilityStage.ENTITLED,
            failed_stage=EligibilityStage.HEALTHY,
            reason="unhealthy",
        ),
    ]
    built: dict[str, Any] = {}
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts, built)
    )
    probed = _scripted_probe(monkeypatch)
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, plan, headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # Free and subscription, task-eligible routes are probed, in rank order.
    # cc/paid-model (rank 2, SUBSCRIPTION) is now eligible and probed.
    assert probed == [FREE_A, FREE_B, "cc/paid-model"]
    assert dropped == ()  # all probes answered correctly
    assert built["prefer"] == ""
    assert built["required_capabilities"] == frozenset({"tools"})
    # Candidates include cc/paid-model (one per family: FREE_A family, FREE_B family, cc family)
    routes = [item["route_id"] for item in candidates]
    assert len(routes) == 3
    assert set(routes) == {FREE_A, FREE_B, "cc/paid-model"}
    assert len({item["route_id"] for item in candidates}) == 3
    assert all(item["probe_headers"]["x-omniroute-response-cost"] == "0" for item in candidates)
    assert decision.selected_route.model in routes
    loser = set(routes) - {decision.selected_route.model}
    assert {item.candidate_id for item in decision.rejected} == loser
    assert decision.why_selected.strip()
    assert headers["x-omniroute-response-cost"] == "0"
    assert len(plan.units) == 2


def test_prepare_live_autodev_selected_fails_closed_without_free_route(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restored after the D22 lift: metered and unhealthy routes still never launch."""
    import verdict.autodev_run as autodev

    verdicts = [
        _route_verdict("anthropic/claude-sonnet-5", rank=0, capacity=CapacityClass.METERED),
        _route_verdict(
            "free/dead:free",
            rank=1,
            reached=EligibilityStage.ENTITLED,
            failed_stage=EligibilityStage.HEALTHY,
            reason="unhealthy",
        ),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)

    def forbid_planning(config: Any) -> Any:
        pytest.fail("without a free route there is nothing to plan")

    monkeypatch.setattr(autodev, "Decomposer", forbid_planning)

    with pytest.raises(AutodevError) as excinfo:
        autodev.prepare_live_autodev_selected(
            "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
        )

    message = str(excinfo.value)
    assert "no paid or frontier fallback" in message
    assert probed == []
    assert "anthropic/" not in message


def test_live_planner_models_does_not_exclude_non_band_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-051: the band narrows ordering/probing, not ladder admission.

    ``exclude_routes`` must stay empty so an eligible route outside frontier/fallback
    remains represented; the band itself is applied via set_planner_band(band).
    """
    import verdict.autodev_run as autodev
    from verdict.planner_band import BandComputation

    verdicts = [
        _route_verdict("cc/claude-sonnet-5:free", rank=0, capacity=CapacityClass.FREE),
        _route_verdict("cx/gpt-6:free", rank=1, capacity=CapacityClass.FREE),
        _route_verdict("cc/gemini-3:free", rank=2, capacity=CapacityClass.FREE),
    ]
    requirements: list[Any] = []
    selector = _ladder(verdicts, requirements=requirements)(GATEWAY)

    def _narrow_band(
        inventory_route_ids: Any,
        metadata: Any,
        identity_map: Any,
        *,
        config: Any,
        now: Any,
    ) -> BandComputation:
        # Narrow band: claude and gemini are frontier/fallback, gpt-6 is outside.
        return BandComputation(
            frontier_model_keys=frozenset({"cc/claude-sonnet-5", "cc/gemini-3", "cx/gpt-6"}),
            fallback_model_keys=frozenset(),
            cutoff_frontier=0.0,
            cutoff_fallback=0.0,
            rated_models=1,
            fetched_at="2026-11-23T09:00:00Z",
            model_scores={"claude-sonnet-5": 90.0, "gpt-6": 80.0},
            model_ranks={"claude-sonnet-5": 0, "gpt-6": 1},
        )

    monkeypatch.setattr("verdict.planner_band.compute_planner_bands", _narrow_band)

    # The fake ladder ignores the band, so gpt-6 is returned even though it is outside
    # the narrowed band; the guard is on the requirements object, not the fake result.
    autodev._live_planner_models(selector, top_n=3)

    assert requirements, "selector must receive one TaskRequirements"
    assert requirements[0].exclude_routes == frozenset(), (
        "exclude_routes must not drop non-band routes; band narrowing belongs in "
        "set_planner_band/_probe_order"
    )
    assert "cx/gpt-6" not in requirements[0].exclude_routes


def test_live_planner_models_single_family_proceeds_with_d39(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D39: _live_planner_models proceeds with one family; band record notes single_family_planner and unavailable."""
    import verdict.autodev_run as autodev

    # Only one planner family (claude) is eligible; dead:free is unhealthy.
    verdicts = [
        _route_verdict("cc/claude-sonnet-5", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(
            "free/dead:free",
            rank=1,
            reached=EligibilityStage.ENTITLED,
            failed_stage=EligibilityStage.HEALTHY,
            reason="unhealthy",
        ),
    ]

    route_ids, band_records = autodev._live_planner_models(_ladder(verdicts)(GATEWAY), top_n=3)

    assert route_ids == ("cc/claude-sonnet-5",)
    assert band_records["cc/claude-sonnet-5"]["single_family_planner"] is True
    # The fix in planner_band.py uses the full route id (free/dead:free) rather than the
    # stripped key (free/dead) when looking up families, so the reason is preserved correctly.
    assert band_records["cc/claude-sonnet-5"]["unavailable_families"] == {"dead:free": "unhealthy"}


def test_live_planner_models_metered_route_gets_explicit_exclusion_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D39/finding-2: a task-eligible METERED route records 'metered_excluded' in
    unavailable_families, never the ladder success reason 'ranked'."""
    import verdict.autodev_run as autodev

    # Both routes are TASK_ELIGIBLE; GPT is METERED so the local capacity guard rejects it.
    # Before the fix, v.reason="ranked" (a success reason) would leak into unavailable_families.
    verdicts = [
        _route_verdict("cc/claude-sonnet-5", rank=0, capacity=CapacityClass.FREE),
        _route_verdict("cx/gpt-4o", rank=1, capacity=CapacityClass.METERED),
    ]

    route_ids, band_records = autodev._live_planner_models(_ladder(verdicts)(GATEWAY), top_n=3)

    assert route_ids == ("cc/claude-sonnet-5",)
    assert band_records["cc/claude-sonnet-5"]["single_family_planner"] is True
    unavail = band_records["cc/claude-sonnet-5"]["unavailable_families"]
    assert unavail.get("gpt") == "metered_excluded"
    assert "ranked" not in unavail.values()


def test_live_planner_models_premium_reserved_route_gets_explicit_exclusion_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D39/finding-2: a task-eligible premium-reserved route records 'premium_reserved' in
    unavailable_families, never the ladder success reason 'ranked'."""
    import verdict.autodev_run as autodev

    # gc/grok-4.7 is premium-reserved; it reaches TASK_ELIGIBLE on the ladder but the local
    # premium-reservation guard rejects it.  The reason must be explicit, not "ranked".
    verdicts = [
        _route_verdict("cc/claude-sonnet-5", rank=0, capacity=CapacityClass.FREE),
        _route_verdict("gc/grok-4.7", rank=1, capacity=CapacityClass.FREE),
    ]

    route_ids, band_records = autodev._live_planner_models(_ladder(verdicts)(GATEWAY), top_n=3)

    assert route_ids == ("cc/claude-sonnet-5",)
    assert band_records["cc/claude-sonnet-5"]["single_family_planner"] is True
    unavail = band_records["cc/claude-sonnet-5"]["unavailable_families"]
    assert unavail.get("grok") == "premium_reserved"
    assert "ranked" not in unavail.values()


def test_prepare_live_autodev_selected_works_with_two_subscription_families(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With D22 lifted, two subscription routes from different families work as planners and executors."""
    import verdict.autodev_run as autodev

    # Use model names that map to different families (claude vs gpt)
    verdicts = [
        _route_verdict("cc/claude-sonnet-5", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("cx/gpt-6", rank=1, capacity=CapacityClass.SUBSCRIPTION),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)

    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # Both subscription routes from different families are eligible for both planner and executor
    assert probed == ["cc/claude-sonnet-5", "cx/gpt-6"]
    assert dropped == ()
    routes = [item["route_id"] for item in candidates]
    assert set(routes) == {"cc/claude-sonnet-5", "cx/gpt-6"}
    assert _decision.selected_route.model in routes


def test_prepare_live_autodev_selected_drops_route_that_fails_probe(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch, answers={FREE_A: "not OK"})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == [FREE_A, FREE_B]
    assert [item["route_id"] for item in candidates] == [FREE_B]
    assert decision.selected_route.model == FREE_B
    # A route that failed its probe never becomes a candidate, but it stays visible.
    assert {item.candidate_id for item in decision.rejected} == set()
    assert dropped == ({"route_id": FREE_A, "reason": "content"},)

    # The recorded drop reason is reported when nothing survives probing.
    both_bad = _scripted_probe(monkeypatch, costs={FREE_A: "0.02", FREE_B: "0.02"})
    with pytest.raises(AutodevError) as excinfo:
        autodev.prepare_live_autodev_selected(
            "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
        )
    message = str(excinfo.value)
    assert both_bad == [FREE_A, FREE_B]
    assert "probed 2 free route" in message
    assert f"{FREE_A}=" in message and f"{FREE_B}=" in message


def test_run_autodev_receipt_records_why_selected_and_rejected(repo: Path, tmp_path: Path) -> None:
    db = tmp_path / "receipts.db"
    decision = _two_candidate_decision()
    selected = decision.selected_route.model
    dropped = [item.candidate_id for item in decision.rejected]

    run_autodev(
        "fix ruff errors",
        repo,
        execution_path_decision=decision,
        store=ReceiptStore(db),
        decomposer=_decomposer([PLAN[0]], model=selected),
        executor=_executor(repo, {"a.py": A_DIFF}, model=selected),
        mechanical=False,
        probe_dropped=({"route_id": "free/gamma:free", "reason": "identity"},),
    )

    payload = ReceiptStore(db).query_receipts(scope=AUTODEV_SCOPE)[0].payload
    why = payload["execution_path_why_selected"]
    rejected = payload["execution_path_rejected"]
    assert isinstance(why, str) and why.strip()
    assert why != "[REDACTED]"
    assert rejected != "[REDACTED]"
    assert [item["candidate_id"] for item in rejected] == dropped
    assert all(item["reason"] and item["reason"] != "[REDACTED]" for item in rejected)
    # A route dropped at probe time stays visible in the same receipt.
    probe_dropped = payload["executor_probe_dropped"]
    assert probe_dropped != "[REDACTED]"
    assert probe_dropped == [{"route_id": "free/gamma:free", "reason": "identity"}]
    assert all(value != "[REDACTED]" for item in probe_dropped for value in item.values())


def test_run_autodev_records_pinned_capacity_class_in_receipt(repo: Path) -> None:
    """pinned_capacity_class is stored in the receipt and survives redaction.

    Non-sensitive key/value: 'pinned_route_capacity_class' / 'metered'.
    Neither matches _SENSITIVE_KEY_PARTS nor the string credential pattern,
    so it must reach the stored payload unchanged.
    """
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        db = f.name
        store = ReceiptStore(db)
        run_autodev(
            "fix ruff errors",
            repo,
            store=store,
            decomposer=_decomposer([PLAN[0]]),
            executor=_executor(repo, {"a.py": A_DIFF}),
            mechanical=False,
            pinned_capacity_class="metered",
        )
        payload = ReceiptStore(db).query_receipts(scope=AUTODEV_SCOPE)[0].payload
        assert payload.get("pinned_route_capacity_class") == "metered", (
            f"Expected 'metered' in receipt; got: {payload.get('pinned_route_capacity_class')!r}"
        )


def test_cmd_autodev_without_pin_uses_selected_route(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import verdict.autodev_run as autodev
    import verdict.cli as cli

    decision = _two_candidate_decision()
    selected = decision.selected_route.model
    planner = _decomposer(PLAN, model=selected)
    prepared = planner.decompose("fix ruff errors", repo_root=repo)
    calls: dict[str, Any] = {}

    def fake_selected(objective: str, repo_path: Path, **kwargs: Any) -> Any:
        calls["objective"] = objective
        calls["repo"] = repo_path
        calls.update(kwargs)
        headers = {"x-omniroute-response-cost": "0"}
        candidates = (
            {"route_id": FREE_A, "gateway": GATEWAY, "model": FREE_A, "probe_headers": headers},
            {"route_id": FREE_B, "gateway": GATEWAY, "model": FREE_B, "probe_headers": headers},
        )
        dropped = ({"route_id": "free/gamma:free", "reason": "identity"},)
        return decision, prepared, headers, candidates, dropped

    monkeypatch.setattr(autodev, "prepare_live_autodev_selected", fake_selected)
    monkeypatch.setattr("verdict.credentials_store.resolve_api_key", lambda: "fake-key")
    configs: dict[str, Any] = {}

    def decomposer_factory(config: Any) -> Any:
        configs["decomposer"] = config
        return _decomposer(PLAN, model=config.model, base_url=config.base_url)

    def executor_factory(repo_path: Path, config: Any) -> Any:
        configs["executor"] = config
        return _executor(
            repo_path,
            {"a.py": A_DIFF, "b.py": ESCAPING_DIFF},
            model=config.model,
            base_url=config.base_url,
        )

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)
    monkeypatch.setattr(autodev, "PatchExecutor", executor_factory)

    cli.cmd_autodev(
        "fix ruff errors",
        str(repo),
        orchestrator_model=None,
        executor_model=None,
        base_url=None,
        output_json=True,
        allow_live=True,
        dry_run=False,
    )

    payload = json.loads(capsys.readouterr().out)
    selection = payload["executor_selection"]
    assert selection["why_selected"].strip()
    assert selection["selected"] == decision.selected_route.route_id
    assert selection["probed"] == [FREE_A, FREE_B]
    assert selection["dropped"] == [{"route_id": "free/gamma:free", "reason": "identity"}]
    assert [item["candidate_id"] for item in selection["rejected"]] == [
        item.candidate_id for item in decision.rejected
    ]
    # The same drop reaches the persisted receipt through cmd_autodev.
    stored = ReceiptStore(repo / ".verdict" / "receipts.db").query_receipts(scope=AUTODEV_SCOPE)
    assert stored[0].payload["executor_probe_dropped"] == [
        {"route_id": "free/gamma:free", "reason": "identity"}
    ]
    # The command line carried no pin: the SELECTED route built both models.
    assert calls["api_key"] == "fake-key"
    assert configs["executor"].model == selected
    assert configs["decomposer"].model == selected
    assert configs["executor"].base_url == GATEWAY


def test_prepare_live_autodev_selected_drops_route_whose_probe_raises_http_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import urllib.error

    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)
    import verdict.probes as probes

    real_factory = probes.openai_probe_transport

    def factory(base_url: str, **kwargs: Any) -> Any:
        inner = real_factory(base_url, **kwargs)

        def transport(model: str, payload: Any, timeout_seconds: float) -> Any:
            if model == FREE_A:
                probed.append(model)
                raise urllib.error.HTTPError(GATEWAY, 401, "Unauthorized", {}, None)
            return inner(model, payload, timeout_seconds)

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # A provider-side 401 on one route drops that route instead of aborting selection.
    assert probed == [FREE_A, FREE_B]
    assert [item["route_id"] for item in candidates] == [FREE_B]
    assert decision.selected_route.model == FREE_B
    assert dropped == ({"route_id": FREE_A, "reason": "http_401"},)


def test_prepare_live_autodev_selected_fails_closed_when_the_ladder_raises(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    class _Broken:
        def select(self, requirements: Any, *, now: Any) -> Any:
            raise ConnectionError("gateway unreachable")

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", lambda gateway, **kw: _Broken()
    )
    _scripted_probe(monkeypatch)

    with pytest.raises(AutodevError) as excinfo:
        autodev.prepare_live_autodev_selected(
            "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
        )
    assert "could not read the eligibility ladder" in str(excinfo.value)
    assert "ConnectionError" in str(excinfo.value)


def test_run_autodev_retries_next_ranked_candidate_when_executor_attempt_fails(
    repo: Path, tmp_path: Path
) -> None:
    """Primary executor fails; retry with next model succeeds."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    def primary_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=primary_transport,
    )

    def retry_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": A_DIFF}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    def retry_factory(route: Mapping[str, Any]) -> Any:
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=retry_transport,
        )

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=retry_factory,
    )

    # Unit should be verified with the retry model
    assert len(report.verified) == 1
    assert report.verified[0].model == "prov/other:free"

    # Receipt should record both attempts
    records = store.query_receipts(scope=AUTODEV_SCOPE)
    assert len(records) == 1
    payload = records[0].payload
    assert "executor_retry" in payload
    assert payload["executor_retry"]["failed_model"] == "cheap/model"
    assert payload["executor_retry"]["retry_model"] == "prov/other:free"


def test_run_autodev_executor_exception_is_recorded_and_retried_once(
    repo: Path, tmp_path: Path
) -> None:
    """Primary executor raises exception; retry succeeds."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    def primary_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        raise RuntimeError("boom")

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=primary_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=lambda m, p, t: {
                "status_code": 200,
                "body": {
                    "choices": [{"message": {"content": A_DIFF}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            },
        )

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=retry_factory,
    )

    # Unit should be verified after retry
    assert len(report.verified) == 1
    assert report.verified[0].model == "prov/other:free"

    # Receipt should show executor error in failed_reason
    records = store.query_receipts(scope=AUTODEV_SCOPE)
    payload = records[0].payload
    # The error message may be wrapped by transport layer
    assert "RuntimeError: boom" in payload["executor_retry"]["failed_reason"]


def test_run_autodev_retry_is_bounded_to_one_attempt(repo: Path, tmp_path: Path) -> None:
    """Primary fails, retry also fails; outcome is from retry, no further attempts."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    def failing_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=failing_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=failing_transport,
        )

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer(PLAN),  # two units
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=retry_factory,
    )

    # Both units should fail but not crash; outcome is from retry model
    assert len(report.failed) == 2
    assert all(u.model == "prov/other:free" for u in report.failed)

    # Receipt should show the retry was attempted
    records = store.query_receipts(scope=AUTODEV_SCOPE)
    assert len(records) == 2
    for payload in [r.payload for r in records]:
        assert "executor_retry" in payload


def test_run_autodev_skips_retry_route_equal_to_selected_model(repo: Path, tmp_path: Path) -> None:
    """Retry route with model equal to primary is silently dropped; no retry happens."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    factory_calls = []

    def failing_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=failing_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        factory_calls.append(route)
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=failing_transport,
        )

    # Include a route that matches the primary model (should be skipped)
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("cheap/model"), _ad03_candidate("prov/other:free")),
        retry_executor_factory=retry_factory,
    )

    # Should fail (primary failed)
    assert len(report.failed) == 1

    # Factory should be called only for the non-matching route (cheap/model is filtered out before calling factory)
    # Actually, after filtering, only prov/other:free remains, so factory is called once for it
    assert len(factory_calls) == 1
    assert factory_calls[0]["model"] == "prov/other:free"


def test_autodev_cli_passes_selection_ladder_as_retry_routes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI passes selected_candidates as retry_routes to run_autodev."""
    import verdict.autodev_run as autodev
    import verdict.cli as cli

    captured: dict[str, Any] = {}

    def fake_run_autodev(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return autodev.AutodevReport(
            objective="fix ruff errors",
            repo_path=str(args[1]),
            orchestrator_model="cheap/model",
            executor_model="cheap/model",
            units_planned=0,
            outcomes=(),
            orchestrator_usage=autodev.TokenUsage(),
        )

    monkeypatch.setattr(autodev, "run_autodev", fake_run_autodev)

    # Mock the selection process
    def fake_selected(objective: str, repo_path: Any, **kwargs: Any) -> Any:
        from tests.test_autodev_wiring import _decomposer, _two_candidate_decision

        decision = _two_candidate_decision()
        prepared = _decomposer([PLAN[0]], model=decision.selected_route.model).decompose(
            "fix ruff errors", repo_root=repo_path
        )
        # Candidates must match what prepare_live_autodev_selected returns:
        # with route_id, gateway, model, probe_headers, etc.
        candidates = (
            {
                "route_id": "free/a:free",
                "gateway": GATEWAY,
                "model": "free/a:free",
                "probe_headers": {"x-omniroute-response-cost": "0"},
            },
            {
                "route_id": "free/b:free",
                "gateway": GATEWAY,
                "model": "free/b:free",
                "probe_headers": {"x-omniroute-response-cost": "0"},
            },
        )
        return decision, prepared, {}, candidates, ()

    monkeypatch.setattr(autodev, "prepare_live_autodev_selected", fake_selected)
    monkeypatch.setattr("verdict.credentials_store.resolve_api_key", lambda: "fake-key")

    # Call the CLI with live selection
    cli.cmd_autodev(
        "fix ruff errors",
        str(repo),
        orchestrator_model=None,
        executor_model=None,
        base_url=None,
        allow_live=True,
        dry_run=False,
        output_json=False,
    )

    # Verify retry_routes was passed
    assert "retry_routes" in captured
    # The retry_routes should be exactly the selected candidates
    retry_routes = captured["retry_routes"]
    assert isinstance(retry_routes, (list, tuple))
    assert len(retry_routes) == 2
    # Verify the routes match what fake_selected returned
    assert retry_routes[0]["route_id"] == "free/a:free"
    assert retry_routes[1]["route_id"] == "free/b:free"


def test_run_autodev_no_retry_when_all_routes_equal_primary(repo: Path, tmp_path: Path) -> None:
    """All retry_routes entries have model == primary executor's model; no retry happens."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    factory_calls = []

    def failing_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=failing_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        factory_calls.append(route)
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=failing_transport,
        )

    # All retry routes have the same model as primary (should all be filtered)
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("cheap/model"), _ad03_candidate("cheap/model")),
        retry_executor_factory=retry_factory,
    )

    # Should fail (primary failed, no retry routes available after filtering)
    assert len(report.failed) == 1

    # Factory should never be called since all routes were filtered out
    assert len(factory_calls) == 0


def test_run_autodev_retry_executor_built_once_per_model(repo: Path, tmp_path: Path) -> None:
    """Two failing units with same retry model call factory exactly once (lazy cache)."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    factory_calls = []

    def failing_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=failing_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        factory_calls.append(route)
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=failing_transport,
        )

    # Single retry route; both units will fail primary and hit the same retry route
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer((PLAN[0], PLAN[1])),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=retry_factory,
    )

    # Both units should fail (all executors return "no diff")
    assert len(report.failed) == 2

    # Factory should be called exactly once: the lazy cache reuses the executor for the second unit
    assert len(factory_calls) == 1
    assert factory_calls[0]["model"] == "prov/other:free"


def test_run_autodev_receipt_retry_served_headers(repo: Path, tmp_path: Path) -> None:
    """Retry_served_headers in receipt: present when retry happened, absent when no retry."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    def failing_transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
            "headers": {"x-test-header": "value"} if "retry" in model_id else {},
        }

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=failing_transport,
    )

    def retry_factory(route: Mapping[str, Any]) -> Any:
        return PatchExecutor(
            repo,
            PatchExecutorConfig(model=str(route["model"]), base_url=str(route["gateway"])),
            transport=failing_transport,
        )

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer((PLAN[0], PLAN[1])),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/retry:free"),),
        retry_executor_factory=retry_factory,
    )

    # Both units fail; both should have retry attempted
    assert len(report.failed) == 2

    # Get receipts from store
    records = store.query_receipts(scope=AUTODEV_SCOPE)
    assert len(records) >= 2

    # Both receipts should have retry_served_headers present (from retry executor)
    for record in records:
        payload = record.payload
        # When retry happened, retry_served_headers key should be present
        assert "retry_served_headers" in payload
        # The value should be empty dict (from failing_transport for retry model)
        assert payload["retry_served_headers"] == {}


def test_run_autodev_malformed_retry_route_raises_autodevarror(repo: Path, tmp_path: Path) -> None:
    """Malformed retry_routes entry (missing gateway) raises AutodevError."""
    db = tmp_path / "receipts.db"
    store = ReceiptStore(db)

    primary = PatchExecutor(
        repo,
        PatchExecutorConfig(model="cheap/model", base_url="http://127.0.0.1:20128/v1"),
        transport=lambda m, p, t: {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": "no diff"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        },
    )

    with pytest.raises(AutodevError, match="autodev retry route entry missing model/gateway"):
        run_autodev(
            "fix ruff errors",
            repo,
            store=store,
            decomposer=_decomposer([PLAN[0]]),
            executor=primary,
            mechanical=False,
            retry_routes=({"model": "prov/other:free"},),  # Missing gateway
        )


# BOD-303: the default ``run_autodev`` path builds each unit's worker context through the
# real context compiler, once per unit, and records the digest of the exact pack sent.

ADR_LINE = "Widgets must stay pure and side-effect free."
AGENTS_LINE = "Always run ruff before committing."


def _context_repo(repo: Path) -> Path:
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "docs" / "adr" / "0001-widgets.md").write_text(
        f"# ADR 0001: widgets\n\n{ADR_LINE}\n", encoding="utf-8"
    )
    (repo / "AGENTS.md").write_text(f"# Rules\n\n{AGENTS_LINE}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "docs"],
        cwd=repo,
        check=True,
    )
    return repo


def _sent_context(payload: Mapping[str, Any]) -> str:
    prompt = str(payload["messages"][-1]["content"])
    after = prompt.split("Additional context:\n", 1)[1]
    return after.split("\n\n--- current contents of ", 1)[0]


def _recording_executor(
    repo: Path, sent: list[Mapping[str, Any]], content: str, *, model: str = "cheap/model"
) -> PatchExecutor:
    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        sent.append(payload)
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    return PatchExecutor(
        repo,
        PatchExecutorConfig(model=model, base_url="http://127.0.0.1:20128/v1"),
        transport=transport,
    )


def test_run_autodev_worker_request_carries_the_compiled_context_pack(
    repo: Path, tmp_path: Path
) -> None:
    import hashlib

    _context_repo(repo)
    store = ReceiptStore(tmp_path / "receipts.db")
    sent: list[Mapping[str, Any]] = []

    run_autodev(
        "drop unused imports",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=_recording_executor(repo, sent, A_DIFF),
        mechanical=False,
    )

    assert len(sent) == 1
    prompt = str(sent[0]["messages"][-1]["content"])
    # Owned source still reaches the worker, and the compiled pack adds the governing
    # ADR and repository instructions the bare prompt never carried.
    assert "x = 1" in prompt
    context = _sent_context(sent[0])
    assert ADR_LINE in context
    assert AGENTS_LINE in context
    assert "drop the unused import in a.py" in context

    payload = store.query_receipts(scope=AUTODEV_SCOPE)[0].payload
    expected = "sha256:" + hashlib.sha256(context.encode("utf-8")).hexdigest()
    assert payload["context_pack_digest"] == expected
    assert 0 < payload["context_pack_used_tokens"] <= payload["context_pack_token_budget"]


def test_run_autodev_retry_executor_receives_the_identical_pack_compiled_once(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    import verdict.autodev_run as autodev_run

    _context_repo(repo)
    calls: list[str] = []
    real_compile = autodev_run.compile_worker_context

    def counting_compile(**kwargs: Any) -> Any:
        calls.append(str(kwargs["objective"]))
        return real_compile(**kwargs)

    monkeypatch.setattr(autodev_run, "compile_worker_context", counting_compile)
    store = ReceiptStore(tmp_path / "receipts.db")
    primary_sent: list[Mapping[str, Any]] = []
    retry_sent: list[Mapping[str, Any]] = []

    run_autodev(
        "drop unused imports",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=_recording_executor(repo, primary_sent, "no diff"),
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=lambda route: _recording_executor(
            repo, retry_sent, A_DIFF, model=str(route["model"])
        ),
    )

    # "no diff" is an unparseable patch-shape rejection, so the primary executor
    # gets its one internal repair turn (also "no diff") before the unit is
    # handed to the external retry ladder.
    assert len(primary_sent) == 2 and len(retry_sent) == 1
    assert _sent_context(retry_sent[0]) == _sent_context(primary_sent[0])
    assert calls == ["drop the unused import in a.py"]
    payload = store.query_receipts(scope=AUTODEV_SCOPE)[0].payload
    digest = "sha256:" + hashlib.sha256(_sent_context(retry_sent[0]).encode("utf-8")).hexdigest()
    assert payload["context_pack_digest"] == digest
    assert payload["executor_retry"]["retry_model"] == "prov/other:free"


BAD_A_DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1 @@
-import sys
 x = 1
"""


def _replies_executor(repo: Path, replies: list[str], *, model: str = "cheap/model") -> Any:
    calls: list[Mapping[str, Any]] = []

    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        calls.append(payload)
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": replies[min(len(calls), len(replies)) - 1]}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    executor = PatchExecutor(
        repo,
        PatchExecutorConfig(model=model, base_url="http://127.0.0.1:20128/v1"),
        transport=transport,
    )
    return executor, calls


def test_run_autodev_repairs_a_rejected_patch_and_records_it(repo: Path, tmp_path: Path) -> None:
    store = ReceiptStore(tmp_path / "receipts.db")
    primary, calls = _replies_executor(repo, [BAD_A_DIFF, "```file:a.py\nx = 1\n```"])

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
    )

    assert len(report.verified) == 1
    assert report.verified[0].model == "cheap/model"
    assert len(calls) == 2
    payload = store.query_receipts(scope=AUTODEV_SCOPE)[0].payload
    assert payload["repair_attempt"]["repaired"] is True
    assert payload["repair_attempt"]["format"] == "full_file"
    assert "patch failed" in payload["repair_attempt"]["first_error"]
    assert "executor_retry" not in payload


def test_run_autodev_failed_repair_still_runs_the_retry_ladder(repo: Path, tmp_path: Path) -> None:
    store = ReceiptStore(tmp_path / "receipts.db")
    primary, primary_calls = _replies_executor(repo, [BAD_A_DIFF, BAD_A_DIFF])

    def retry_factory(route: Mapping[str, Any]) -> Any:
        executor, _ = _replies_executor(repo, [A_DIFF], model=str(route["model"]))
        return executor

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=primary,
        mechanical=False,
        retry_routes=(_ad03_candidate("prov/other:free"),),
        retry_executor_factory=retry_factory,
    )

    assert len(primary_calls) == 2
    assert len(report.verified) == 1
    assert report.verified[0].model == "prov/other:free"
    payload = store.query_receipts(scope=AUTODEV_SCOPE)[0].payload
    assert payload["executor_retry"]["failed_repair_attempt"]["repaired"] is False
    assert payload["executor_retry"]["failed_reason"].startswith("patch repair failed:")


def test_prepare_live_autodev_selected_plans_on_live_free_families_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-393: planner candidates come from the live ladder; cc/* and cx/* are now eligible (D22 lifted)."""
    import verdict.autodev_run as autodev

    verdicts = [
        _route_verdict(FREE_A, rank=0),
        _route_verdict("kilocode/alpha:free", rank=1),  # same family as FREE_A
        _route_verdict("cc/claude-haiku-5-5", rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("cx/gpt-6", rank=3, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("anthropic/claude-sonnet-5", rank=4, capacity=CapacityClass.METERED),
        _route_verdict("agy/gemini-x", rank=5, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(FREE_B, rank=6),
    ]
    built: dict[str, Any] = {}
    requirements: list[Any] = []

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder(verdicts, built, requirements),
    )
    _scripted_probe(monkeypatch)
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN, model=config.model)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)

    autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # ADR-051 D5: highest band score first; cost class is a tiebreaker only.
    # The _permissive_planner_band fixture assigns scores by inventory order
    # (first route = 90, second = 89, …).  After family deduplication the top 3
    # unique-family routes by score are FREE_A (score=90), cc/claude-haiku-5-5
    # (score=88, skips kilocode/alpha which shares FREE_A's family), cx/gpt-6
    # (score=87).  FREE_B (score=84) is ranked lower and does not make top_n=3.
    # cc/* and cx/* are eligible (D22 lifted); a higher score beats a lower cost tier.
    planners = configs[0].planner_models
    assert planners == (FREE_A, "cc/claude-haiku-5-5", "cx/gpt-6")
    assert configs[0].model == FREE_A
    assert any(req.reasoning and "reasoning" in req.required_capabilities for req in requirements)


def test_prepare_live_autodev_selected_single_family_proceeds_with_d39(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D39: when both planner candidates share one family, planning proceeds with single_family_planner=True."""
    import verdict.autodev_run as autodev

    # Both FREE_A and kilocode/alpha:free have family "alpha:free" (route_family strips the
    # provider prefix and matches no known family name) — only one family, so D39 applies.
    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict("kilocode/alpha:free", rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    _scripted_probe(monkeypatch)
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)

    autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )
    # D39: single-family planner proceeds; band record is annotated
    assert configs[0].planner_models == (FREE_A,)
    assert configs[0].planner_band_records[FREE_A]["single_family_planner"] is True
    # No "unavailable" families because kilocode/alpha:free shares the same family as FREE_A
    assert configs[0].planner_band_records[FREE_A]["unavailable_families"] == {}


# BOD-396: the executor of every model call is a route an execution-path decision
# selected, and the outcome, the report and the served header name the same model.


def _ad03_candidate(route_id: str) -> dict[str, Any]:
    return {
        "strategy": "direct_cheap",
        "route_id": route_id,
        "gateway": GATEWAY,
        "provider": route_id.split("/", 1)[0],
        "model": route_id,
        "eligible": True,
        "is_free": True,
        "certification_state": "ready",
        "certification_freshness": "fresh",
        "probe_observed_at": time.time(),
        "probe_headers": {
            "x-omniroute-model": route_id.split("/", 1)[1],
            "x-omniroute-response-cost": "0",
        },
    }


def _served_executor(
    repo: Path, model: str, content: str, *, served: str | None = None
) -> PatchExecutor:
    """An executor whose gateway answers with ``x-omniroute-model: served``."""
    holder: list[PatchExecutor] = []

    def transport(model_id: str, payload: Mapping[str, Any], timeout_seconds: float) -> Any:
        holder[0].response_headers = {
            "x-omniroute-model": served if served is not None else model_id.split("/", 1)[1]
        }
        return {
            "status_code": 200,
            "body": {
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        }

    executor = PatchExecutor(
        repo, PatchExecutorConfig(model=model, base_url=GATEWAY), transport=transport
    )
    holder.append(executor)
    return executor


def test_run_autodev_builds_the_executor_from_the_selected_route(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev_run

    decision = _two_candidate_decision()
    selected = decision.selected_route.model
    assert {item.candidate_id for item in decision.rejected} == {FREE_A, FREE_B} - {selected}
    built: list[str] = []

    def build(repo_root: Path, config: PatchExecutorConfig, **_: Any) -> PatchExecutor:
        built.append(config.model)
        return _served_executor(Path(repo_root), config.model, A_DIFF)

    monkeypatch.setattr(autodev_run, "PatchExecutor", build)
    report = run_autodev(
        "fix ruff errors",
        repo,
        execution_path_decision=decision,
        store=ReceiptStore(tmp_path / "receipts.db"),
        decomposer=_decomposer([PLAN[0]], model=selected),
        mechanical=False,
    )

    outcome = report.to_dict()["outcomes"][0]
    assert built == [selected]
    assert outcome["model"] == report.to_dict()["tokens"]["executor_model"] == selected
    assert outcome["served_model"] == selected.split("/", 1)[1]
    assert outcome["verified"] is True


def test_run_autodev_served_header_mismatch_fails_closed_by_name(
    repo: Path, tmp_path: Path
) -> None:
    report = run_autodev(
        "fix ruff errors",
        repo,
        store=ReceiptStore(tmp_path / "receipts.db"),
        decomposer=_decomposer([PLAN[0]]),
        executor=_served_executor(repo, "cheap/model", A_DIFF, served="other-model"),
        mechanical=False,
    )

    outcome = report.outcomes[0]
    assert outcome.verified is False
    assert outcome.reason == (
        "provider identity mismatch: selected 'cheap/model', served 'other-model'"
    )


def test_run_autodev_retry_runs_only_on_a_freshly_selected_route(
    repo: Path, tmp_path: Path
) -> None:
    """A route the first decision rejected may run only after a new decision selects it."""
    store = ReceiptStore(tmp_path / "receipts.db")
    built: list[str] = []

    def retry_factory(route: Mapping[str, Any]) -> PatchExecutor:
        built.append(str(route["model"]))
        return _served_executor(repo, str(route["model"]), A_DIFF)

    report = run_autodev(
        "fix ruff errors",
        repo,
        store=store,
        decomposer=_decomposer([PLAN[0]]),
        executor=_served_executor(repo, "cheap/model", "no diff"),
        mechanical=False,
        retry_routes=(_ad03_candidate("cheap/model"), _ad03_candidate(FREE_B)),
        retry_executor_factory=retry_factory,
    )

    outcome = report.to_dict()["outcomes"][0]
    retry = outcome["executor_retry"]
    assert built == [FREE_B]
    assert outcome["model"] == FREE_B and outcome["verified"] is True
    assert outcome["served_model"] == FREE_B.split("/", 1)[1]
    assert retry["failed_model"] == "cheap/model"
    assert retry["retry_model"] == FREE_B
    assert retry["execution_path_selected_route"]["model"] == FREE_B
    assert retry["execution_path_decision_digest"]
    payload = store.query_receipts(scope=AUTODEV_SCOPE)[0].payload
    assert payload["executor_retry"]["execution_path_selected_route"]["model"] == FREE_B


# BOD-406: the executor ladder keeps free or subscription candidates from two
# families, never paid ones, and a cache HIT never decides admission.


def _bod406_verdicts() -> list[RouteVerdict]:
    return [
        _route_verdict("mistral/codestral-latest", rank=0, reached=EligibilityStage.SELECTED),
        _route_verdict("cc/claude-haiku-5-5", rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("cx/gpt-6", rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(
            "antigravity/gemini-3.1-flash-lite", rank=3, capacity=CapacityClass.SUBSCRIPTION
        ),
        _route_verdict("antigravity/gemini-3-flash", rank=4, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("anthropic/claude-sonnet-5", rank=5, capacity=CapacityClass.METERED),
        _route_verdict("gc/grok-4.5", rank=6, capacity=CapacityClass.SUBSCRIPTION),
    ]


def test_prepare_live_autodev_selected_ladder_spans_free_and_subscription_families(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_bod406_verdicts())
    )
    # codestral reports a sub-cent cost on a real (cache MISS) answer: it is dropped.
    probed = _scripted_probe(monkeypatch, costs={"mistral/codestral-latest": "0.0000051000"})
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # One route per family; cc/* and cx/* pools are now eligible (D22 lifted, operator ruling 2026-11-17).
    # mistral/codestral-latest is metered (cost > 0) so it's dropped.
    # cc/claude-haiku-5-5 and cx/gpt-6 are SUBSCRIPTION capacity, so they are probed.
    # With top_n=3 (default), we get 3 candidates: cc/claude-haiku-5-5, cx/gpt-6, antigravity/gemini-3.1-flash-lite
    # gc/grok-4.5 (rank 6) is not probed because we hit top_n candidates first.
    assert probed == [
        "mistral/codestral-latest",
        "cc/claude-haiku-5-5",
        "cx/gpt-6",
        "antigravity/gemini-3.1-flash-lite",
    ]
    assert dropped == ({"route_id": "mistral/codestral-latest", "reason": "cost_0.0000051000"},)
    routes = [item["route_id"] for item in candidates]
    # Expected candidates (one per family, in ladder order):
    # cc/claude-haiku-5-5 (claude family, rank 1), cx/gpt-6 (codex family, rank 2),
    # antigravity/gemini-3.1-flash-lite (antigravity family, rank 3)
    assert routes == ["cc/claude-haiku-5-5", "cx/gpt-6", "antigravity/gemini-3.1-flash-lite"]
    assert all(item["selection_reason"].strip() for item in candidates)
    assert all("capacity=subscription" in item["selection_reason"] for item in candidates)
    assert decision.selected_route.model in routes


# --- New tests for autodev-live-planner-selection (BOD-342 D22 lifted) ---


def _bod406_verdicts_with_cc_cx_eligible() -> list[RouteVerdict]:
    """Verdicts where cc/* and cx/* pools are eligible (no D22 exclusion)."""
    return [
        _route_verdict("cc/claude-haiku-5-5", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("cx/gpt-6", rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(
            "antigravity/gemini-3.1-flash-lite", rank=2, capacity=CapacityClass.SUBSCRIPTION
        ),
        _route_verdict("antigravity/gemini-3-flash", rank=3, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("gc/grok-4.5", rank=4, capacity=CapacityClass.SUBSCRIPTION),
    ]


def test_prepare_live_autodev_selected_cc_cx_pools_are_eligible(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After D22 lift, cc/* and cx/* pool routes are eligible for planner and executor."""
    import verdict.autodev_run as autodev

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder(_bod406_verdicts_with_cc_cx_eligible()),
    )
    _scripted_probe(monkeypatch)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    # cc/* and cx/* routes should now be probed and eligible (not dropped for D22)
    # They should appear in candidates if they pass probe
    routes = [item["route_id"] for item in candidates]
    # At least one of cc/claude-haiku-5-5 or cx/gpt-6 should be in candidates
    assert any(r.startswith("cc/") or r.startswith("cx/") for r in routes), (
        f"Expected cc/* or cx/* route in candidates, got {routes}"
    )
    # No route should be dropped for D22 exclusion
    for drop in dropped:
        assert drop["reason"] != "excluded_pool", f"Route dropped for excluded pool: {drop}"


def test_live_planner_models_includes_cc_cx_pools(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_live_planner_models should return cc/* and cx/* routes when they are eligible."""
    import verdict.autodev_run as autodev

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder(_bod406_verdicts_with_cc_cx_eligible()),
    )
    # Need to create a real selector for _live_planner_models
    from verdict.free_tier_admit import normalize_omniroute_origin
    from verdict.orchestration.eligibility_report import build_selector

    gateway = normalize_omniroute_origin(GATEWAY)
    selector = build_selector(
        gateway,
        scope="",
        prefer="",
        required_capabilities=frozenset({"reasoning"}),
        sync_visibility=False,
    )

    planners, _ = autodev._live_planner_models(selector, top_n=3)

    # Should include cc/claude-haiku-5-5 and/or cx/gpt-6
    assert any(p.startswith("cc/") or p.startswith("cx/") for p in planners), (
        f"Expected cc/* or cx/* in planners, got {planners}"
    )
    assert len(planners) >= 2, f"Need at least 2 planners from different families, got {planners}"


def test_prepare_live_autodev_selected_probe_bypasses_cache_and_drops_cache_hits(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    sent: list[Mapping[str, str]] = []
    hit = {FREE_A: True, FREE_B: False}
    served: dict[str, str] = {}

    class Response:
        def __init__(self) -> None:
            self.headers = dict(served)

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        sent.append(dict(kwargs.get("extra_headers") or {}))

        def transport(model: str, payload: Any, timeout_seconds: float) -> Any:
            served["x-omniroute-model"] = model.split("/", 1)[1]
            served["x-omniroute-response-cost"] = "0"
            served["x-omniroute-cache-hit"] = "true" if hit[model] else "false"
            kwargs["opener"](None, timeout=1)
            return {"status_code": 200, "body": {"choices": [{"message": {"content": "OK"}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.actions.verified_models.selection_refresh_hook", lambda *a, **kw: None
    )
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert sent and all(item.get("X-OmniRoute-No-Cache") == "true" for item in sent)
    # A cached answer proves nothing about the route; it never admits one.
    assert dropped == ({"route_id": FREE_A, "reason": "cache_hit"},)
    assert [item["route_id"] for item in candidates] == [FREE_B]


def test_prepare_live_autodev_selected_keeps_premium_grok_off_the_ladder(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator policy: gc/grok-4.7 and gc/grok-4.7-build-fast are premium-reserved."""
    import verdict.autodev_run as autodev

    verdicts = [
        _route_verdict("gc/grok-4.7-build-fast", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("gc/grok-4.7", rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("gc/grok-4.5", rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(FREE_A, rank=3),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN, model=config.model)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == ["gc/grok-4.5", FREE_A]
    assert [item["route_id"] for item in candidates] == ["gc/grok-4.5", FREE_A]
    assert dropped == (
        {"route_id": "gc/grok-4.7-build-fast", "reason": "premium_reserved"},
        {"route_id": "gc/grok-4.7", "reason": "premium_reserved"},
    )
    # ADR-051 D5: gc/grok-4.5 has a higher band score than FREE_A (earlier in
    # inventory after premium routes are removed), so it sorts first.
    assert configs[0].planner_models == ("gc/grok-4.5", FREE_A)


def test_prepare_live_autodev_selected_reserves_premium_grok_model_on_any_provider(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The premium reservation follows the model name, not one provider prefix."""
    import verdict.autodev_run as autodev

    verdicts = [
        _route_verdict("gc/grok-4.5", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("grok-cli/grok-4.7", rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(
            "omniroute/gc/grok-4.7-build-fast", rank=2, capacity=CapacityClass.SUBSCRIPTION
        ),
        _route_verdict("gc/grok-4.7", rank=3, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(FREE_A, rank=4),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)
    configs: list[Any] = []

    def decomposer_factory(config: Any) -> Any:
        configs.append(config)
        return _decomposer(PLAN, model=config.model)

    monkeypatch.setattr(autodev, "Decomposer", decomposer_factory)

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == ["gc/grok-4.5", FREE_A]
    assert [item["route_id"] for item in candidates] == ["gc/grok-4.5", FREE_A]
    # Ranked after the allowed grok-4.5, the premium routes are still recorded.
    assert dropped == (
        {"route_id": "grok-cli/grok-4.7", "reason": "premium_reserved"},
        {"route_id": "omniroute/gc/grok-4.7-build-fast", "reason": "premium_reserved"},
        {"route_id": "gc/grok-4.7", "reason": "premium_reserved"},
    )
    # ADR-051 D5: gc/grok-4.5 (rank=0 in surviving routes) has a higher band score
    # than FREE_A (rank=4 in original inventory), so it sorts first.
    assert configs[0].planner_models == ("gc/grok-4.5", FREE_A)


def test_live_planner_models_reserves_premium_grok_model_on_any_provider() -> None:
    import verdict.autodev_run as autodev

    verdicts = [
        _route_verdict("grok-cli/grok-4.7-build-fast", rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("omniroute/gc/grok-4.7", rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict("gc/grok-4.5", rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(FREE_A, rank=3),
    ]

    # ADR-051 D5: highest band score first; cost class is a tiebreaker only.
    # gc/grok-4.5 appears before FREE_A in inventory (after premium routes filtered),
    # so it receives a higher score and sorts first regardless of cost class.
    planners, _ = autodev._live_planner_models(_ladder(verdicts)(GATEWAY), top_n=3)
    assert planners == ("gc/grok-4.5", FREE_A)


def test_prepare_live_autodev_selected_drops_x_omniroute_cache_hit_header(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    served: dict[str, str] = {}

    class Response:
        def __init__(self) -> None:
            self.headers = dict(served)

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(model: str, payload: Any, timeout_seconds: float) -> Any:
            served["x-omniroute-model"] = model.split("/", 1)[1]
            served["x-omniroute-response-cost"] = "0"
            served["x-omniroute-cache"] = "Hit" if model == FREE_A else "MISS"
            kwargs["opener"](None, timeout=1)
            return {"status_code": 200, "body": {"choices": [{"message": {"content": "OK"}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.actions.verified_models.selection_refresh_hook", lambda *a, **kw: None
    )
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert dropped == ({"route_id": FREE_A, "reason": "cache_hit"},)
    assert [item["route_id"] for item in candidates] == [FREE_B]


def test_retry_selection_accepts_subscription_candidates_from_live_selection(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-406 x BOD-396: the retry decision takes the selected candidate dicts as they are."""
    import verdict.autodev_run as autodev

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_bod406_verdicts())
    )
    _scripted_probe(monkeypatch, costs={"mistral/codestral-latest": "0.0000051000"})
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    decision, plan, _headers, candidates, _dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )
    remaining = [c for c in candidates if c["route_id"] != decision.selected_route.model]

    retry = autodev._select_retry_route(plan.units[0], remaining, "fix ruff errors")

    assert [c["selection_reason"] for c in remaining]
    assert retry.selected_route.model == remaining[0]["route_id"]
    assert "capacity=subscription" in remaining[0]["selection_reason"]


# ── autodev-executor-ladder acceptance tests ──────────────────────────────


def test_prepare_live_autodev_selected_admits_provider_prefixed_served_model(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.1 A provider-prefixed served-model header admits the route."""
    import verdict.autodev_run as autodev

    route_a = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    route_b = "devin-desktop/swe-2-flash-medium"
    verdicts = [
        _route_verdict(route_a, rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(route_b, rank=1, capacity=CapacityClass.SUBSCRIPTION),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    # route_a gateway header is provider-prefixed: "nvidia/nemotron-3.5-super-vl-120b-a12b"
    probed = _scripted_probe(monkeypatch, served={route_a: route_a})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == [route_a, route_b]
    assert dropped == ()
    assert [item["route_id"] for item in candidates] == [route_a, route_b]
    assert decision.selected_route.model in {route_a, route_b}


def test_prepare_live_autodev_selected_drops_other_served_model_as_identity(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.2 Another served model is dropped as identity."""
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch, served={FREE_A: "wrong-model"})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == [FREE_A, FREE_B]
    assert dropped == ({"route_id": FREE_A, "reason": "identity"},)
    assert [item["route_id"] for item in candidates] == [FREE_B]
    assert decision.selected_route.model == FREE_B


def test_prepare_live_autodev_selected_drops_missing_served_model_as_identity(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1.3 A response without a served-model header is dropped as identity."""
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    # None indicates missing header
    probed = _scripted_probe(monkeypatch, served={FREE_A: None})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert probed == [FREE_A, FREE_B]
    assert dropped == ({"route_id": FREE_A, "reason": "identity"},)
    assert [item["route_id"] for item in candidates] == [FREE_B]
    assert decision.selected_route.model == FREE_B


@pytest.mark.parametrize(
    ("served_header", "should_admit"),
    [("provider/model:free", True), ("model:free", True), ("other-model:free", False)],
)
def test_prepare_live_autodev_pinned_probe_accepts_both_served_model_forms(
    repo: Path, monkeypatch: pytest.MonkeyPatch, served_header: str, should_admit: bool
) -> None:
    """1.4 The pinned probe accepts a provider-prefixed header and refuses another model before planning."""
    import verdict.autodev_run as autodev

    class Response:
        def __init__(self) -> None:
            self.headers = {"x-omniroute-model": served_header, "x-omniroute-response-cost": "0"}

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(*args: Any) -> Any:
            kwargs["opener"](None, timeout=1)
            return {"status_code": 200, "body": {"choices": [{"message": {"content": "OK"}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_planner_ladder())
    )
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    if not should_admit:
        with pytest.raises(AutodevError, match="probe failed"):
            autodev.prepare_live_autodev(
                "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
            )
        return

    decision, plan, _headers = autodev.prepare_live_autodev(
        "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
    )
    assert decision.selected_route.model == "provider/model:free"
    assert len(plan.units) == 2


def test_prepare_live_autodev_selected_backfills_after_probe_failures(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.1 Lower-ranked routes are probed after higher-ranked probes fail."""
    import verdict.autodev_run as autodev

    # Four routes from four distinct model families:
    # 0: groq (gpt) - probe fails
    # 1: gemini - probe fails
    # 2: mistral - probe passes
    # 3: qwen - probe passes
    r0 = "groq/openai/gpt-oss-120b"
    r1 = "antigravity/gemini-3.1-flash-lite"
    r2 = "mistral/codestral-latest"
    r3 = "groq/qwen/qwen3.8-27b"
    verdicts = [
        _route_verdict(r0, rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(r1, rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(r2, rank=2, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(r3, rank=3, capacity=CapacityClass.SUBSCRIPTION),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch, answers={r0: "not OK", r1: "not OK"})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key", top_n=2
    )

    assert probed == [r0, r1, r2, r3]
    assert dropped == ({"route_id": r0, "reason": "content"}, {"route_id": r1, "reason": "content"})
    assert [item["route_id"] for item in candidates] == [r2, r3]
    assert decision.selected_route.model in {r2, r3}


def test_prepare_live_autodev_selected_stops_at_top_n_admitted_routes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.2 The walk stops at top_n admitted routes."""
    import verdict.autodev_run as autodev

    # Five routes from five distinct families:
    routes = [
        "mistral/codestral-latest",  # codestral
        "antigravity/gemini-3.1-flash-lite",  # gemini
        "gc/grok-4.5",  # grok
        "groq/qwen/qwen3.8-27b",  # qwen
        "devin-desktop/swe-2-flash-medium",  # swe
    ]
    verdicts = [
        _route_verdict(r, rank=i, capacity=CapacityClass.SUBSCRIPTION) for i, r in enumerate(routes)
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch)
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key", top_n=3
    )

    assert probed == routes[:3]
    assert dropped == ()
    assert [item["route_id"] for item in candidates] == routes[:3]


def test_prepare_live_autodev_selected_probes_each_family_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.3 A model family is probed once, whether its probe passed or failed."""
    import verdict.autodev_run as autodev

    # r0 and r1 are both in the "gpt" family
    # r0 probe fails, r1 must NOT be probed even though r0 failed
    r0 = "groq/openai/gpt-oss-120b"
    r1 = "groq/openai/gpt-oss-20b"
    r2 = "antigravity/gemini-3.1-flash-lite"
    verdicts = [
        _route_verdict(r0, rank=0, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(r1, rank=1, capacity=CapacityClass.SUBSCRIPTION),
        _route_verdict(r2, rank=2, capacity=CapacityClass.SUBSCRIPTION),
    ]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch, answers={r0: "not OK"})
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    _decision, _plan, _headers, candidates, dropped = autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key", top_n=3
    )

    assert probed == [r0, r2]
    assert dropped == ({"route_id": r0, "reason": "content"},)
    assert [item["route_id"] for item in candidates] == [r2]


def test_prepare_live_autodev_selected_stops_at_the_probe_budget(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.4 The walk stops at eight probes and names every probed route."""
    import verdict.autodev_run as autodev

    # Ten distinct families, all answering not OK
    routes = [f"free/r{i}:free" for i in range(10)]
    verdicts = [_route_verdict(r, rank=i) for i, r in enumerate(routes)]
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(verdicts)
    )
    probed = _scripted_probe(monkeypatch, answers={r: "not OK" for r in routes})

    with pytest.raises(AutodevError) as excinfo:
        autodev.prepare_live_autodev_selected(
            "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key", top_n=3
        )

    assert probed == routes[:8]
    message = str(excinfo.value)
    assert "probed 8 free route(s) and none answered correctly" in message
    for r in routes[:8]:
        assert f"{r}=content" in message
    for r in routes[8:]:
        assert r not in message


def test_prepare_live_autodev_selected_excludes_reserved_pools_in_the_executor_request(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.1 The executor ladder request no longer excludes claude and codex pools (D22 lifted)."""
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    requirements_seen: list[Any] = []
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder(verdicts, requirements=requirements_seen),
    )
    _scripted_probe(monkeypatch)
    planner = _decomposer(PLAN)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: planner)

    autodev.prepare_live_autodev_selected(
        "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
    )

    assert len(requirements_seen) >= 1
    req = requirements_seen[0]
    # After D22 lift (operator ruling 2026-11-17), no pools are excluded
    assert req.exclude_pools == frozenset()


def test_live_planner_models_excludes_reserved_pools_in_the_planner_request() -> None:
    """3.2 The planner ladder request no longer excludes claude and codex pools (D22 lifted)."""
    import verdict.autodev_run as autodev

    verdicts = [_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]
    requirements_seen: list[Any] = []

    selector = _ladder(verdicts, requirements=requirements_seen)(GATEWAY)
    autodev._live_planner_models(selector, top_n=3)

    assert len(requirements_seen) == 1
    req = requirements_seen[0]
    # After D22 lift (operator ruling 2026-11-17), no pools are excluded
    assert req.exclude_pools == frozenset()


# ── BOD-432: live-probe receipt freshness and named refusals ────────────────


def test_retry_selection_refuses_stale_probe_evidence(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev

    stale = {
        **_ad03_candidate(FREE_A),
        "probe_observed_at": time.time() - 86_400,
        "probe_headers": {"x-omniroute-model": "alpha:free"},
    }
    plan = _decomposer(PLAN).decompose("fix ruff errors", repo_root=repo)
    with pytest.raises(AutodevError, match=r"retry selection refused.*probe_observed_at"):
        autodev._select_retry_route(plan.units[0], [stale], "fix ruff errors")


def test_prepare_live_autodev_selected_names_receipt_refusal_as_autodev_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev
    from verdict.candidate_pool import CandidatePoolError

    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector",
        _ladder([_route_verdict(FREE_A, rank=0), _route_verdict(FREE_B, rank=1)]),
    )
    _scripted_probe(monkeypatch)
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    def refuse(**kwargs: Any) -> Any:
        raise CandidatePoolError("live probe receipt requires probe_headers")

    monkeypatch.setattr("verdict.candidate_pool.build_live_probe_receipt", refuse)
    with pytest.raises(AutodevError, match="receipt refused"):
        autodev.prepare_live_autodev_selected(
            "fix ruff errors", repo, base_url=GATEWAY, api_key="fake-key"
        )


def test_prepare_live_autodev_names_receipt_refusal_as_autodev_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.autodev_run as autodev
    from verdict.candidate_pool import CandidatePoolError

    class Response:
        def __init__(self) -> None:
            self.headers = {"x-omniroute-model": "model:free", "x-omniroute-response-cost": "0"}

    monkeypatch.setattr("verdict.http_safety.open_no_redirect", lambda *a, **kw: Response())

    def factory(base_url: str, **kwargs: Any) -> Any:
        def transport(*args: Any) -> Any:
            kwargs["opener"](None, timeout=1)
            return {"status_code": 200, "body": {"choices": [{"message": {"content": "OK"}}]}}

        return transport

    monkeypatch.setattr("verdict.probes.openai_probe_transport", factory)
    monkeypatch.setattr(
        "verdict.orchestration.eligibility_report.build_selector", _ladder(_planner_ladder())
    )
    monkeypatch.setattr(autodev, "Decomposer", lambda config: _decomposer(PLAN))

    def refuse(**kwargs: Any) -> Any:
        raise CandidatePoolError("live probe receipt requires probe_headers")

    monkeypatch.setattr("verdict.candidate_pool.build_live_probe_receipt", refuse)
    with pytest.raises(AutodevError, match="receipt refused"):
        autodev.prepare_live_autodev(
            "fix", repo, model="provider/model:free", base_url="http://gateway/v1", api_key=None
        )
