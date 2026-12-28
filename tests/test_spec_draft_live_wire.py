"""Live SPECIFY drafting and approval-poll wiring tests (#1271)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from verdict.actions.registry import _action_story_run
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import (
    CapacityClass,
    EligibilityStage,
    RouteVerdict,
    WorkerTerminal,
    route_family,
)
from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.controller import StoryResult
from verdict.story_lifecycle.machine import StoryEvent, StoryState
from verdict.story_run import build_ports


def _verdict(route_id: str, capacity: CapacityClass) -> RouteVerdict:
    return RouteVerdict(
        route_id=route_id,
        provider=route_id.split("/", 1)[0],
        reached=EligibilityStage.TASK_ELIGIBLE,
        failed_stage=None,
        reason="eligible",
        capacity_class=capacity,
        rank=0,
    )


@pytest.fixture(autouse=True)
def _ratings(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_planner_band import _record, _score, _snapshot

    routes = ["pa/claude-alpha", "pb/gpt-beta", "pc/gemini-gamma", "pa/claude-paid"]
    snap = _snapshot(*[_record(r, (r,), aa_intelligence=_score(85)) for r in routes])
    monkeypatch.setattr("verdict.metadata.store.load_store", lambda: snap)


class _FakeSelector:
    def __init__(self, frontier: list[RouteVerdict], worker: list[RouteVerdict]) -> None:
        self.frontier = frontier
        self.worker = worker
        self.calls: list[Any] = []
        self.band: Any = None

    def inventory_route_ids(self) -> list[str]:
        return [v.route_id for v in self.frontier + self.worker]

    def set_planner_band(self, band: Any) -> None:
        self.band = band

    def select(
        self, requirements: Any, *, now: Any
    ) -> tuple[RouteVerdict | None, tuple[RouteVerdict, ...]]:
        from dataclasses import replace

        choices = sorted(
            (
                v
                for v in self.frontier
                if v.route_id not in requirements.exclude_routes
                and v.capacity_class
                in (CapacityClass.FREE, CapacityClass.SUBSCRIPTION, CapacityClass.UNKNOWN)
            ),
            key=lambda v: int(v.rank or 0),
        )
        return (replace(choices[0], reached=EligibilityStage.SELECTED) if choices else None), tuple(
            self.frontier
        )

    def evaluate(self, requirements: Any, *, now: Any) -> tuple[RouteVerdict, ...]:
        self.calls.append((requirements, now))
        return tuple(self.frontier if requirements.frontier_worthy else self.worker)


class _FakeExecutor:
    answer_only_supported = True

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float, tools: bool = True
    ) -> Any:
        self.calls.append(
            {
                "prompt": prompt,
                "route_id": route_id,
                "cwd": cwd,
                "timeout_seconds": timeout_seconds,
                "tools": tools,
            }
        )
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _routes() -> tuple[list[RouteVerdict], list[RouteVerdict]]:
    frontier = [
        _verdict("pa/claude-alpha:free", CapacityClass.FREE),
        _verdict("pb/gpt-beta:free", CapacityClass.FREE),
        _verdict("pc/gemini-gamma:free", CapacityClass.SUBSCRIPTION),
        _verdict("pm/claude-paid", CapacityClass.METERED),
    ]
    worker = [
        _verdict("pb/gpt-beta:free", CapacityClass.FREE),
        _verdict("pa/claude-alpha:free", CapacityClass.FREE),
        _verdict("pc/gemini-gamma:free", CapacityClass.FREE),
    ]
    return frontier, worker


def _deps(tmp_path: Path, executor: _FakeExecutor) -> dict[str, Any]:
    frontier, worker = _routes()
    selector = _FakeSelector(frontier, worker)
    return sd._build_live_specify_draft_deps(
        root=tmp_path,
        home=tmp_path / "home",
        issue=1271,
        gateway="http://gateway.invalid",
        selector_factory=lambda *args, **kwargs: selector,
        executor=executor,
    )


def test_live_deps_assembly_and_cross_family_routes(tmp_path: Path) -> None:
    executor = _FakeExecutor([])
    deps = _deps(tmp_path, executor)
    assert deps["draft_call"] is None
    assert deps["executor"] is executor
    assert deps["selection"] == "pa/claude-alpha:free"
    assert deps["builder_route"] == "pb/gpt-beta:free"
    assert deps["publish"] is True
    assert deps["publish_runner"] is not None
    assert deps["base_plan"].issue_number == 1271
    assert deps["base_plan"].base_branch == "main"
    excluded = {route_family(deps["selection"]), route_family(deps["builder_route"])}
    candidates = deps["reviewer_candidates"]
    assert candidates
    assert all(route_family(route) not in excluded for route in candidates)
    assert "pm/claude-paid" not in candidates


def test_drafter_429_fails_over_and_draft_proceeds(tmp_path: Path) -> None:
    import json

    from tests.test_spec_draft_gates import _valid_texts
    from tests.test_spec_draft_orchestration import _base_kwargs, _entry, _repo
    from verdict.orchestration.contracts import WorkerTerminal

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    executor = _FakeExecutor(
        [
            WorkerTerminal(ok=False, error="slow down", status_code=429),
            WorkerTerminal(ok=True, output=json.dumps(_valid_texts())),
            SimpleNamespace(ok=True, output='{"blocking": []}'),
            SimpleNamespace(ok=True, output='{"status":"PASS","findings":[],"detail":"clean"}'),
        ]
    )
    deps = _deps(tmp_path, executor)
    deps["publish"] = False
    outcome = sd._draft_spec(
        root=repo, home=home, issue=42, live_factory=lambda _goal: deps, **_base_kwargs(_entry())
    )

    assert outcome.status is sd._DraftStatus.AWAITING_APPROVAL
    assert [call["route_id"] for call in executor.calls[:2]] == [
        "pa/claude-alpha:free",
        "pb/gpt-beta:free",
    ]
    state = sd._read_draft_state(sd._issue_state_dir(home, "acme/widgets", 42, "c" * 64))
    assert state is not None
    assert [call["route"] for call in state.calls] == ["pa/claude-alpha:free", "pb/gpt-beta:free"]


def test_drafter_all_eligible_routes_429_has_truthful_detail(tmp_path: Path) -> None:
    from tests.test_spec_draft_orchestration import _base_kwargs, _entry, _repo
    from verdict.orchestration.contracts import WorkerTerminal

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    executor = _FakeExecutor(
        [
            WorkerTerminal(ok=False, error="slow down", status_code=429),
            WorkerTerminal(ok=False, error="slow down", status_code=429),
        ]
    )
    deps = _deps(tmp_path, executor)
    deps["publish"] = False
    outcome = sd._draft_spec(
        root=repo, home=home, issue=42, live_factory=lambda _goal: deps, **_base_kwargs(_entry())
    )

    assert outcome.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    assert "drafter_rate_limited status=429" in outcome.detail
    assert "pa/claude-alpha:free" in outcome.detail
    assert "pb/gpt-beta:free" in outcome.detail
    assert len(executor.calls) == 2


def test_malformed_drafter_output_does_not_fail_over(tmp_path: Path) -> None:
    from tests.test_spec_draft_orchestration import _base_kwargs, _entry, _repo

    repo = _repo(tmp_path)
    home = tmp_path / "home"
    executor = _FakeExecutor([SimpleNamespace(ok=True, output="{malformed") for _ in range(3)])
    deps = _deps(tmp_path, executor)
    deps["publish"] = False
    outcome = sd._draft_spec(
        root=repo, home=home, issue=42, live_factory=lambda _goal: deps, **_base_kwargs(_entry())
    )

    assert outcome.status is sd._DraftStatus.DRAFT_UNPARSEABLE
    assert len(executor.calls) == 3  # Revisions may repeat the selected route, never fail over.
    assert {call["route_id"] for call in executor.calls} == {"pa/claude-alpha:free"}


@pytest.mark.parametrize(
    "failure",
    [
        WorkerTerminal(ok=False, error="provider unavailable", status_code=503),
        WorkerTerminal(ok=False, error="transport: connection refused"),
        WorkerTerminal(ok=False, error="rate limit exceeded"),
        ConnectionError("private connection detail"),
    ],
)
def test_transport_and_provider_5xx_fail_over(tmp_path: Path, failure: Any) -> None:
    import json

    from tests.test_spec_draft_gates import _valid_texts

    executor = _FakeExecutor([failure, SimpleNamespace(ok=True, output=json.dumps(_valid_texts()))])
    budget = sd._RevisionBudget(max_calls=8)
    budget.calls = 1  # The revision loop has already charged for the first route.
    bundle, problem = sd._run_drafter_call(
        executor=executor,
        selection="pa/claude-alpha:free",
        prompt="prompt",
        cwd=tmp_path,
        budget=budget,
        next_route=lambda _attempted, _families: "pb/gpt-beta:free",
    )

    assert bundle is not None and problem is None
    assert [call["route_id"] for call in executor.calls] == [
        "pa/claude-alpha:free",
        "pb/gpt-beta:free",
    ]
    assert budget.calls == 2


def test_drafter_failover_attempt_cap_is_respected(tmp_path: Path) -> None:
    from verdict.orchestration.contracts import WorkerTerminal

    routes = iter(["pb/gpt-beta:free", "pc/gemini-gamma:free", "pd/other-delta:free"])
    selected: list[frozenset[str]] = []

    def next_route(attempted: frozenset[str], _families: frozenset[str]) -> str | None:
        selected.append(attempted)
        return next(routes, None)

    executor = _FakeExecutor(
        [WorkerTerminal(ok=False, error="slow down", status_code=429) for _ in range(3)]
    )
    budget = sd._RevisionBudget(max_calls=8)
    budget.calls = 1  # The revision loop has already charged for the first route.
    _bundle, outcome = sd._run_drafter_call(
        executor=executor,
        selection="pa/claude-alpha:free",
        prompt="prompt",
        cwd=tmp_path,
        budget=budget,
        next_route=next_route,
    )

    assert outcome is not None and outcome.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    assert len(executor.calls) == sd._DRAFTER_ROUTE_ATTEMPTS
    assert budget.calls == sd._DRAFTER_ROUTE_ATTEMPTS
    assert len(selected) == sd._DRAFTER_ROUTE_ATTEMPTS - 1


def test_live_deps_refuse_metered_only_or_missing_cross_family(tmp_path: Path) -> None:
    metered = [_verdict("pa/claude-paid", CapacityClass.METERED)]
    with pytest.raises(RuntimeError, match="route_unavailable"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home",
            issue=1,
            selector_factory=lambda *a, **k: _FakeSelector(metered, metered),
            executor=_FakeExecutor([]),
        )

    one_family = [_verdict("pa/claude-alpha:free", CapacityClass.FREE)]
    with pytest.raises(RuntimeError, match="no_cross_family_reviewer"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home",
            issue=1,
            selector_factory=lambda *a, **k: _FakeSelector(one_family, one_family),
            executor=_FakeExecutor([]),
        )


def test_builder_and_reviewer_calls_parse_strictly_and_use_no_tools(tmp_path: Path) -> None:
    executor = _FakeExecutor(
        [
            SimpleNamespace(ok=True, output='{"blocking": []}'),
            # The first builder route and the one it fails over to.
            SimpleNamespace(ok=False, output='{"blocking": []}'),
            SimpleNamespace(ok=False, output='{"blocking": []}'),
            SimpleNamespace(ok=True, output='{"status":"PASS","findings":[],"detail":"clean"}'),
            SimpleNamespace(ok=True, output="not json"),
            RuntimeError("gateway down"),
        ]
    )
    deps = _deps(tmp_path, executor)
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})

    assert sd._evaluate_builder_payload(deps["builder_call"](bundle)) is None
    assert executor.calls[0]["tools"] is False
    assert executor.calls[0]["route_id"] == deps["builder_route"]
    failed_builder = sd._evaluate_builder_payload(deps["builder_call"](bundle))
    assert failed_builder is not None

    review = deps["reviewer_call"]("pc/gemini-gamma:free", bundle)
    assert sd._evaluate_review_result(review) is None
    assert executor.calls[3]["tools"] is False
    assert "PASS requires an empty findings list" in executor.calls[3]["prompt"]
    for bad in (
        deps["reviewer_call"]("pc/gemini-gamma:free", bundle),
        deps["reviewer_call"]("pc/gemini-gamma:free", bundle),
    ):
        assert bad.status == "FAIL"
        assert bad.findings
        assert bad.findings_lost != 0


def test_review_accepts_one_json_fence_without_losing_findings(tmp_path: Path) -> None:
    passed = '```json\n{"status":"PASS","findings":[],"detail":"clean"}\n```'
    failed = '```json\n{"status":"FAIL","findings":["missing link"],"detail":"clarify this"}\n```'
    raw = [passed, failed, passed + " extra", passed + "\n" + passed, "```json\n{}\n```"]
    executor = _FakeExecutor([SimpleNamespace(ok=True, output=text) for text in raw])
    review = _deps(tmp_path, executor)["reviewer_call"]
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})
    ok, blocked, *invalid = [review("pc/gemini-gamma:free", bundle) for _ in raw]
    assert sd._evaluate_review_result(ok) is None
    assert blocked.status == "FAIL" and blocked.findings == ["missing link"]
    assert blocked.findings_lost == 0
    feedback = sd._evaluate_review_result(blocked)
    assert feedback is not None and feedback.status is sd._DraftStatus.REVIEW_FAILED
    assert "missing link" in feedback.detail and "clarify this" in feedback.detail
    assert all(result.status == "FAIL" and result.findings_lost for result in invalid)


def test_review_changes_route_only_on_next_revision_after_length(tmp_path: Path) -> None:
    rejected = SimpleNamespace(ok=True, output='{"status":"FAIL","findings":["fix it"]}')
    executor = _FakeExecutor([rejected, SimpleNamespace(ok=False, stop_reason="length"), rejected])
    frontier, worker = _routes()
    worker.append(_verdict("pd/mistral-delta:free", CapacityClass.FREE))
    deps = sd._build_live_specify_draft_deps(
        root=tmp_path,
        home=tmp_path / "home",
        issue=1271,
        gateway="http://gateway.invalid",
        selector_factory=lambda *a, **kw: _FakeSelector(frontier, worker),
        executor=executor,
    )
    route, alternate = deps["reviewer_candidates"][:2]
    bundle = sd._DraftBundle(proposal="p", design="d", tasks="t", specs={})
    first, truncated, last = [deps["reviewer_call"](route, bundle) for _ in range(3)]
    assert first.findings == last.findings == ["fix it"]
    assert truncated.status == "FAIL" and truncated.findings_lost
    assert [call["route_id"] for call in executor.calls] == [route, route, alternate]


def test_publish_runner_uses_extended_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def _run(argv: list[str], **kwargs: Any) -> Any:
        seen.append({"argv": argv, **kwargs})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    deps = _deps(tmp_path, _FakeExecutor([]))
    deps["publish_runner"](["custom-tool", "push"], tmp_path)
    assert seen[0]["argv"] == ["custom-tool", "push"]
    assert seen[0]["timeout"] == 900
    assert seen[0]["cwd"] == str(tmp_path)


def test_approval_poll_port_fails_closed_and_approves_only_verified(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    approval = SimpleNamespace(merge_sha="a" * 40, pr_url="https://github.com/o/r/pull/1")
    outcome: list[Any] = [approval, None, None]

    def _checker(**kwargs: Any) -> tuple[Any, Any]:
        calls.append(kwargs)
        item = outcome.pop(0)
        if isinstance(item, RuntimeError):
            raise item
        return item, None

    port = sd._make_approval_poll_port(
        root=tmp_path,
        home=tmp_path / "home",
        issue=9,
        change_id_resolver=lambda: "issue-9-demo",
        design_checker=_checker,
    )
    ctx = cast(Any, SimpleNamespace())
    result = port(ctx)
    assert result is not None
    assert result.event is StoryEvent.DESIGN_APPROVED
    assert result.evidence["merge_sha"] == "a" * 40
    assert calls[0] == {
        "repo_root": tmp_path,
        "issue": 9,
        "change_id": "issue-9-demo",
        "home": tmp_path / "home",
    }

    assert port(ctx) is None
    outcome.append(RuntimeError("checker failed"))
    assert port(ctx) is None

    no_change = sd._make_approval_poll_port(
        root=tmp_path,
        home=tmp_path / "home",
        issue=9,
        change_id_resolver=lambda: None,
        design_checker=lambda **kw: (approval, None),
    )
    assert no_change(ctx) is None


def test_approval_poll_port_default_change_id_from_intake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    monkeypatch.setattr(sd, "_load_verified_intake", lambda *a, **k: (object(), None))
    monkeypatch.setattr(
        sd, "_extract_draft_input", lambda entry: (SimpleNamespace(title="Add Live Wire"), None)
    )
    approval = SimpleNamespace(merge_sha="b" * 40, pr_url="https://example.invalid/pr/1")

    def _checker(**kwargs: Any) -> tuple[Any, Any]:
        seen.append(kwargs["change_id"])
        return approval, None

    port = sd._make_approval_poll_port(
        root=tmp_path, home=tmp_path, issue=12, design_checker=_checker
    )
    assert port(cast(Any, SimpleNamespace())) is not None
    assert seen == ["issue-12-add-live-wire"]


def test_build_ports_live_specify_wires_stage_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "verdict.story_run.resolve_repository",
        lambda path: RepositoryIdentity(Path(path), "acme", "widgets"),
    )
    ports = build_ports(
        5,
        home=tmp_path / "home",
        root=tmp_path,
        live_specify=True,
        live_deps_override={
            "executor": _FakeExecutor([]),
            "selection": "pa/claude-alpha:free",
            "builder_call": lambda bundle: '{"blocking":[]}',
            "reviewer_call": lambda route, bundle: SimpleNamespace(status="PASS"),
        },
    )
    assert callable(ports.stage(StoryState.SPECIFY))
    assert callable(ports.stage(StoryState.WAIT_APPROVAL))
    assert ports.budget_ceilings["wait_approval"] >= 200
    default_ports = build_ports(5, home=tmp_path / "home", root=tmp_path)
    assert default_ports.budget_ceilings["wait_approval"] == 3


def test_action_story_run_uses_live_wiring_and_handles_wait_and_dep_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.actions.registry as registry

    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(registry, "verdict_home", lambda: tmp_path)
    monkeypatch.setattr("pathlib.Path.cwd", lambda: tmp_path)

    def _ports(issue: int, **kwargs: Any) -> Any:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr("verdict.story_run.build_ports", _ports)
    monkeypatch.setattr(
        "verdict.story_lifecycle.controller.advance",
        lambda *a, **k: StoryResult(StoryState.WAIT_APPROVAL, "story-1-abc"),
    )
    res = _action_story_run(number=7)
    assert not res.ok and res.exit_code == 2
    assert res.data == {"state": "wait_approval", "story_id": "story-1-abc"}
    assert captured[0]["live_specify"] is True

    def _broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("route_unavailable:no_non_metered_frontier")

    monkeypatch.setattr("verdict.story_run.build_ports", _broken)
    refused = _action_story_run(number=7)
    assert not refused.ok and refused.exit_code == 2
    assert refused.data["state"] == "blocked"
    assert "route_unavailable" in str(refused.data["reason"])


@pytest.mark.parametrize("capacity", [CapacityClass.METERED, CapacityClass.UNKNOWN, None])
def test_builder_requires_eligible_non_metered_worker(
    tmp_path: Path, capacity: CapacityClass | None
) -> None:
    frontier, _ = _routes()
    workers = [] if capacity is None else [_verdict("pw/gpt-worker", capacity)]
    with pytest.raises(RuntimeError, match="route_unavailable:no_non_metered_builder"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home",
            issue=1,
            selector_factory=lambda *a, **k: _FakeSelector(frontier, workers),
            executor=_FakeExecutor([]),
        )


def test_cross_family_review_excludes_unapproved_capacity(tmp_path: Path) -> None:
    frontier = [_verdict("pa/claude-alpha", CapacityClass.FREE)]
    workers = [
        _verdict("pb/gpt-beta", CapacityClass.SUBSCRIPTION),
        _verdict("pc/gemini-paid", CapacityClass.METERED),
        _verdict("pd/qwen-unknown", CapacityClass.UNKNOWN),
    ]
    with pytest.raises(RuntimeError, match="no_cross_family_reviewer"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home",
            issue=1,
            selector_factory=lambda *a, **k: _FakeSelector(frontier, workers),
            executor=_FakeExecutor([]),
        )


def test_poll_does_not_select_drafter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "verdict.story_run.resolve_repository",
        lambda path: RepositoryIdentity(Path(path), "acme", "widgets"),
    )
    monkeypatch.setattr(
        "verdict.story_run._build_live_specify_draft_deps",
        lambda **kw: pytest.fail("selection outside SPECIFY"),
    )
    ports = build_ports(5, home=tmp_path / "home", root=tmp_path, live_specify=True)
    assert callable(ports.stage(StoryState.WAIT_APPROVAL))


def test_missing_band_is_bounded_after_reservation(tmp_path: Path) -> None:
    from tests.test_spec_draft_orchestration import ISSUE, _base_kwargs, _entry, _repo
    from verdict.planner_band import PlannerBandError

    root = _repo(tmp_path)
    goals = []

    def unavailable(goal: str) -> Any:
        goals.append(goal)
        raise PlannerBandError("private metadata path")

    result = sd._draft_spec(
        root=root,
        home=tmp_path / "home",
        issue=ISSUE,
        live_factory=unavailable,
        **_base_kwargs(_entry()),
    )
    assert result.status is sd._DraftStatus.ROUTE_UNAVAILABLE
    assert result.detail == "planner_band_unavailable"
    assert goals == ["Make widgets reusable."]


def test_live_factory_runs_only_after_verified_reservation(tmp_path: Path) -> None:
    import json

    from tests.test_spec_draft_orchestration import ISSUE, _base_kwargs, _entry, _repo

    home = tmp_path / "home"
    root = _repo(tmp_path)
    executor = _FakeExecutor([SimpleNamespace(ok=False, error="timeout")])

    def assemble(goal: str) -> dict[str, Any]:
        (record,) = home.rglob("spec-draft.json")
        assert json.loads(record.read_text())["attempts"][-1]["status"] == "started"
        assert goal == "Make widgets reusable."
        return _deps(tmp_path, executor)

    for entry, expected in [
        (_entry(status="intake_not_accepted"), sd._DraftStatus.INTAKE_UNVERIFIED),
        (_entry(), sd._DraftStatus.BUDGET_EXHAUSTED),
    ]:
        result = sd._draft_spec(
            root=root, home=home, issue=ISSUE, live_factory=assemble, **_base_kwargs(entry)
        )
        if expected is sd._DraftStatus.INTAKE_UNVERIFIED:
            assert result.status is expected
            assert not executor.calls
        else:
            assert result.status is expected
            assert len(executor.calls) == 1
            assert executor.calls[0]["route_id"] == "pa/claude-alpha:free"


def test_live_deps_threads_and_enforces_capacity_filter(tmp_path: Path) -> None:
    frontier, worker = _routes()
    seen_capacities: list[tuple[str, ...] | None] = []

    def capture_factory(*_args: Any, **kwargs: Any) -> _FakeSelector:
        seen_capacities.append(kwargs.get("capacity"))
        return _FakeSelector(frontier, worker)

    # Default omits capacity -> keeps ("free", "subscription", "unknown")
    sd._build_live_specify_draft_deps(
        root=tmp_path,
        home=tmp_path / "home-default",
        issue=1,
        selector_factory=capture_factory,
        executor=_FakeExecutor([]),
    )
    assert seen_capacities[-1] == ("free", "subscription", "unknown")

    # Narrowing to ("subscription",) passes it through AND excludes free routes
    # even when the selector returns mixed capacities.
    mixed = [
        _verdict("pa/claude-alpha:free", CapacityClass.FREE),
        _verdict("pb/gpt-beta:free", CapacityClass.FREE),
        _verdict("pc/gemini-gamma:free", CapacityClass.FREE),
    ]
    with pytest.raises(RuntimeError, match="route_unavailable"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home-sub-only",
            issue=2,
            capacity=("subscription",),
            selector_factory=lambda *_a, **kw: (
                seen_capacities.append(kw.get("capacity")) or _FakeSelector(mixed, mixed)
            ),
            executor=_FakeExecutor([]),
        )
    assert seen_capacities[-1] == ("subscription",)

    # Requesting metered fails closed at SPECIFY (non-metered invariant) while
    # still passing ("metered",) to selector_factory.
    with pytest.raises(RuntimeError, match="route_unavailable"):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "home-metered",
            issue=3,
            capacity=("metered",),
            selector_factory=lambda *_a, **kw: (
                seen_capacities.append(kw.get("capacity")) or _FakeSelector(frontier, worker)
            ),
            executor=_FakeExecutor([]),
        )
    assert seen_capacities[-1] == ("metered",)
