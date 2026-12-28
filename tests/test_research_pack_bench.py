"""RS1 research-stage bench on labelled fixtures. No live calls."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from verdict.bench_harness import BenchHarnessError, load_task_set, run_arm
from verdict.research_pack_bench import (
    Finding,
    ResearchBenchError,
    citation_holds,
    default_read_source,
    drop_uncited,
    evaluate_condition,
    grant_researcher_tool,
    load_stop_rule,
    pad_arm_c,
    retrieval_items,
    run_research_pack_bench,
    synthesize_pack,
)

ROOT = Path(__file__).resolve().parents[1]
STOP = ROOT / "benchmarks/fixtures/research-pack-stop-rule.yaml"
TASKS = ROOT / "benchmarks/fixtures/research-pack-tasks.json"
LABELLED_TASKS = ROOT / "benchmarks/fixtures/research-pack-labelled-tasks.json"
LABELLED_REPO = ROOT / "benchmarks/fixtures/research-pack-labelled"


def test_task_set_records_closed_story_criteria() -> None:
    data = json.loads(TASKS.read_text(encoding="utf-8"))
    assert data["selection_criteria"]
    tasks = load_task_set(TASKS)
    assert len(tasks) == 6
    assert all(task.plan_nodes >= 2 for task in tasks)
    assert all(task.pre_fix_commit and task.verification_command for task in tasks)


def test_stop_rule_required_and_hashed(tmp_path: Path) -> None:
    with pytest.raises(ResearchBenchError, match="stop rule"):
        load_stop_rule(None)
    rule = load_stop_rule(STOP)
    assert len(rule.digest) == 64
    bad = tmp_path / "bad.yaml"
    bad.write_text("options: [a]\n", encoding="utf-8")
    with pytest.raises(ResearchBenchError):
        load_stop_rule(bad)
    unparsed = tmp_path / "unparsed.yaml"
    unparsed.write_text(
        "options: [adopt]\nexpected_result: x\ndecided_by: operator\n"
        "checkpoints:\n  - after_tasks: 6\n    continue_if: not a condition\n    else: stop\n",
        encoding="utf-8",
    )
    with pytest.raises(ResearchBenchError, match="cannot be parsed"):
        load_stop_rule(unparsed)


def test_bench_refuses_without_stop_rule_and_makes_no_call() -> None:
    calls = {"n": 0}

    def worker(task, pack, route, budget):
        calls["n"] += 1
        return {"passed": True, "frontier_tokens": 1, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="stop rule"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=None,
            repo=LABELLED_REPO,
            worker_route="fixture/worker",
            worker_budget=512,
            worker=worker,
            fixture_mode=True,
        )
    assert calls["n"] == 0


def test_researcher_write_tool_refused() -> None:
    with pytest.raises(ResearchBenchError, match="refused"):
        grant_researcher_tool("write_file")
    assert grant_researcher_tool("read_file") == "read_file"


def test_uncited_findings_dropped_and_bad_citation_counted() -> None:
    kept = drop_uncited(
        [
            {"claim": "return value + 1", "source": "widget.py"},
            {"claim": "no source"},
            {"claim": "", "source": "widget.py"},
        ]
    )
    assert len(kept) == 1
    assert citation_holds(kept[0], LABELLED_REPO)
    bad = Finding("the moon is cheese", "widget.py")
    assert not citation_holds(bad, LABELLED_REPO)
    pack, errors, kept_findings = synthesize_pack(
        load_task_set(LABELLED_TASKS)[0], (kept[0], bad), LABELLED_REPO, 512
    )
    assert errors == 1
    assert kept_findings == (kept[0],)
    assert "widget.py" in pack


def test_arm_c_extends_arm_a_and_accepts_exhausted_retrieval() -> None:
    arm_a = "ARM A retrieval context"
    padded, valid = pad_arm_c(arm_a, ("ARM A retrieval context", "next ranked fact"), 100)

    assert padded.startswith(arm_a)
    assert "next ranked fact" in padded
    assert valid is True


def test_arm_c_reports_unexhausted_retrieval_below_size_threshold() -> None:
    arm_a = "base"
    padded, valid = pad_arm_c(arm_a, ("z" * 800,), 100)

    assert padded == arm_a
    assert valid is False


def test_arm_c_fetches_items_beyond_arm_a_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "unknown"),
    )
    task = load_task_set(LABELLED_TASKS)[0]
    expanded = retrieval_items(task, LABELLED_REPO, expand=True)
    arm_a = retrieval_items(task, LABELLED_REPO, expand=False)
    assert expanded
    assert len(expanded) >= len(arm_a)


def test_invalid_size_control_excludes_task_from_all_arms_and_comparison(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = load_task_set(LABELLED_TASKS)[0]
    monkeypatch.setattr("verdict.research_pack_bench.load_task_set", lambda _path: (task,))
    monkeypatch.setattr("verdict.research_pack_bench.arm_a_pack", lambda *_args, **_kwargs: "base")
    monkeypatch.setattr(
        "verdict.research_pack_bench.retrieval_items", lambda *_args, **_kwargs: ("z" * 800,)
    )

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=lambda *_args: {"passed": True, "frontier_tokens": 0, "free_tokens": 0},
        researchers=lambda *_args: [],
        fixture_mode=True,
    )

    for arm in ("A", "B", "C"):
        assert report["arms"][arm]["tasks"] == 0
        assert report["arms"][arm]["excluded_size_control"] == 1
    assert report["comparison"]["task_count"] == 0


def test_custom_synthesizer_empty_kept_list_drops_all_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = load_task_set(LABELLED_TASKS)[0]
    monkeypatch.setattr("verdict.research_pack_bench.load_task_set", lambda _path: (task,))
    monkeypatch.setattr(
        "verdict.research_pack_bench.arm_a_pack", lambda *_args, **_kwargs: "A pack"
    )
    monkeypatch.setattr("verdict.research_pack_bench.retrieval_items", lambda *_args, **_kwargs: ())
    seen: list[str] = []

    def worker(_task, pack: str, _route: str, _budget: int) -> dict[str, object]:
        seen.append(pack)
        return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=worker,
        researchers=lambda *_args: [{"claim": "return value + 1", "source": "widget.py"}],
        synthesizer=lambda *_args: {"kept": [], "frontier_tokens": 0},
        fixture_mode=True,
    )

    assert len(seen) == 3
    assert "return value + 1" not in seen[1]
    assert report["arms"]["B"]["tasks"] == 1


def test_three_arms_same_worker_and_report_metrics(tmp_path: Path) -> None:
    seen: list[tuple[str, int, tuple[str, ...]]] = []

    def worker(task, pack, route, budget):
        seen.append((route, budget, task.verification_command))
        return {
            "passed": "widget" in pack or "WIDGET" in pack or bool(pack),
            "frontier_tokens": 3,
            "free_tokens": 1,
        }

    def researchers(task, call_cap, token_cap):
        return [
            {"claim": "return value + 1", "source": "widget.py", "tool": "read_file"},
            {"claim": "uncited claim"},
        ]

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=worker,
        researchers=researchers,
        fixture_mode=True,
    )
    assert report["stop_rule_sha256"] == load_stop_rule(STOP).digest
    for arm in ("A", "B", "C"):
        metrics = report["arms"][arm]
        for key in (
            "first_attempt_pass",
            "frontier_tokens_per_accepted",
            "free_tokens",
            "citation_errors",
            "repeated_research_share",
        ):
            assert key in metrics
    routes = {row[0] for row in seen}
    budgets = {row[1] for row in seen}
    assert routes == {"fixture/worker"}
    assert budgets == {512}
    assert report["per_task"]
    assert "markdown" in report
    assert report["stopped_early"] in {True, False}
    assert "checkpoint_triggered" in report
    assert "stop_action" in report
    assert report["arms"]["B"]["free_tokens"] < 24_000
    assert evaluate_condition(
        "B.first_attempt_pass > max(A.first_attempt_pass, C.first_attempt_pass)", report
    ) in {True, False}


def test_live_run_requires_consent_and_budget() -> None:
    def worker(task, pack, route, budget):
        return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="consent"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="fixture/worker",
            worker_budget=512,
            worker=worker,
            fixture_mode=False,
            allow_live=False,
        )


def test_single_node_plan_rejected_by_arm_runner() -> None:
    task = load_task_set(LABELLED_TASKS)[0]
    object.__setattr__(task, "plan_nodes", 1)
    with pytest.raises(BenchHarnessError, match="single-node"):
        run_arm(
            task,
            arm="A",
            pack_text="pack",
            worker_route="r",
            worker_budget=10,
            worker=lambda *args: {"passed": True, "frontier_tokens": 0, "free_tokens": 0},
        )


def test_orchestrate_pack_builder_unchanged() -> None:
    source = (ROOT / "verdict/orchestration/worker_context.py").read_text(encoding="utf-8")
    assert "def build_worker_context(" in source
    bench = (ROOT / "verdict/research_pack_bench.py").read_text(encoding="utf-8")
    assert "orchestrate" in bench
    assert "build_worker_context" in bench


def test_researcher_called_once_and_write_tool_refused_during_run() -> None:
    calls = {"n": 0}

    def researchers(task, call_cap, token_cap):
        calls["n"] += 1
        return [{"claim": "return value + 1", "source": "widget.py", "tool": "write_file"}]

    def worker(task, pack, route, budget):
        return {"passed": True, "frontier_tokens": 1, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="refused"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="fixture/worker",
            worker_budget=512,
            worker=worker,
            researchers=researchers,
            fixture_mode=True,
        )
    assert calls["n"] == 1


def test_research_tokens_count_against_budget() -> None:
    def researchers(task, call_cap, token_cap):
        return {
            "findings": [{"claim": "return value + 1", "source": "widget.py"}],
            "free_tokens": 50,
            "calls": 1,
        }

    def worker(task, pack, route, budget):
        return {"passed": True, "frontier_tokens": 1, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="token budget"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="fixture/worker",
            worker_budget=512,
            worker=worker,
            researchers=researchers,
            fixture_mode=True,
            max_tokens=10,
        )


def test_custom_synthesizer_citations_are_rechecked() -> None:
    def researchers(task, call_cap, token_cap):
        return [{"claim": "return value + 1", "source": "widget.py"}]

    def synthesizer(task, findings, repo, budget):
        bad = Finding("the moon is cheese", "widget.py")
        return {"pack": "unchecked", "kept": [bad], "citation_errors": 0, "frontier_tokens": 4}

    def worker(task, pack, route, budget):
        return {"passed": True, "frontier_tokens": 1, "free_tokens": 0}

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=worker,
        researchers=researchers,
        synthesizer=synthesizer,
        fixture_mode=True,
    )
    assert sum(row["citation_errors"] for row in report["per_task"]) >= 1


def test_citation_holds_requires_claim_tokens_and_numbers() -> None:
    assert citation_holds(Finding("return value + 1", "widget.py"), LABELLED_REPO)
    assert not citation_holds(Finding("return value + 99", "widget.py"), LABELLED_REPO)
    assert not citation_holds(Finding("widget moon cheese", "widget.py"), LABELLED_REPO)


def test_default_read_source_caps_file_size(tmp_path: Path) -> None:
    huge = tmp_path / "huge.py"
    huge.write_bytes(b"x" * 262_145)
    assert default_read_source("huge.py", tmp_path) is None
    small = tmp_path / "small.py"
    small.write_text("ok", encoding="utf-8")
    assert default_read_source("small.py", tmp_path) == "ok"


def test_malformed_condition_parens_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "parens.yaml"
    bad.write_text(
        "options: [adopt]\nexpected_result: x\ndecided_by: operator\n"
        "checkpoints:\n  - after_tasks: 1\n"
        "    continue_if: B.first_attempt_pass > max(A.first_attempt_pass, C.first_attempt_pass\n"
        "    else: stop\n",
        encoding="utf-8",
    )
    with pytest.raises(ResearchBenchError, match="cannot be parsed"):
        load_stop_rule(bad)


def test_zero_pass_frontier_metric_is_undefined(tmp_path: Path) -> None:
    def worker(task, pack, route, budget):
        return {"passed": False, "frontier_tokens": 5, "free_tokens": 0}

    def researchers(task, call_cap, token_cap):
        return [{"claim": "return value + 1", "source": "widget.py"}]

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=worker,
        researchers=researchers,
        fixture_mode=True,
    )
    assert report["arms"]["A"]["frontier_tokens_per_accepted"] is None


def test_stop_rule_records_early_break(tmp_path: Path) -> None:
    rule = tmp_path / "stop.yaml"
    rule.write_text(
        "options: [drop]\nexpected_result: x\ndecided_by: operator\n"
        "checkpoints:\n  - after_tasks: 1\n"
        "    continue_if: B.first_attempt_pass > 1\n"
        "    else: stop now\n",
        encoding="utf-8",
    )

    def worker(task, pack, route, budget):
        return {"passed": True, "frontier_tokens": 1, "free_tokens": 0}

    def researchers(task, call_cap, token_cap):
        return [{"claim": "return value + 1", "source": "widget.py"}]

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=rule,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=worker,
        researchers=researchers,
        fixture_mode=True,
    )
    assert report["stopped_early"] is True
    assert report["checkpoint_triggered"] == 1
    assert report["stop_action"] == "stop now"
    assert len(report["per_task"]) == 1


def _stop_after_one(tmp_path: Path) -> Path:
    rule = tmp_path / "stop-after-one.yaml"
    rule.write_text(
        "options: [drop]\nexpected_result: x\ndecided_by: operator\n"
        "checkpoints:\n  - after_tasks: 1\n"
        "    continue_if: B.first_attempt_pass > 1\n"
        "    else: stop now\n",
        encoding="utf-8",
    )
    return rule


def _quiet_worker(task, pack, route, budget):
    return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}


def test_researcher_caps_are_bounded_by_remaining_tokens() -> None:
    seen: list[tuple[int, int]] = []

    def researchers(task, call_cap, token_cap):
        seen.append((call_cap, token_cap))
        return [{"claim": "return value + 1", "source": "widget.py"}]

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=_quiet_worker,
        researchers=researchers,
        researcher_call_cap=4,
        researcher_token_cap=8_000,
        max_tokens=100,
        fixture_mode=True,
    )
    assert report["per_task"]
    assert seen == [(4, 100), (4, 100)]


def test_researcher_caps_are_bounded_by_remaining_calls() -> None:
    seen: list[tuple[int, int]] = []

    def researchers(task, call_cap, token_cap):
        seen.append((call_cap, token_cap))
        return [{"claim": "return value + 1", "source": "widget.py"}]

    with pytest.raises(ResearchBenchError, match="call budget exhausted"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="fixture/worker",
            worker_budget=512,
            worker=_quiet_worker,
            researchers=researchers,
            researcher_call_cap=4,
            researcher_token_cap=8_000,
            max_calls=2,
            fixture_mode=True,
        )
    assert seen == [(2, 8_000)]


def test_exhausted_budget_refuses_before_the_next_invocation() -> None:
    def run_once() -> tuple[str, int, int]:
        research_calls = {"n": 0}
        worker_calls = {"n": 0}

        def researchers(task, call_cap, token_cap):
            research_calls["n"] += 1
            return [{"claim": "return value + 1", "source": "widget.py"}]

        def worker(task, pack, route, budget):
            worker_calls["n"] += 1
            return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}

        with pytest.raises(ResearchBenchError) as excinfo:
            run_research_pack_bench(
                task_set=LABELLED_TASKS,
                stop_rule=STOP,
                repo=LABELLED_REPO,
                worker_route="fixture/worker",
                worker_budget=512,
                worker=worker,
                researchers=researchers,
                max_calls=5,
                fixture_mode=True,
            )
        return str(excinfo.value), research_calls["n"], worker_calls["n"]

    first = run_once()
    second = run_once()
    assert first == second
    assert first == ("call budget exhausted", 1, 3)


def test_exhausted_token_budget_refusal_is_deterministic() -> None:
    def run_once() -> tuple[str, int]:
        research_calls = {"n": 0}

        def researchers(task, call_cap, token_cap):
            research_calls["n"] += 1
            return {
                "findings": [{"claim": "return value + 1", "source": "widget.py"}],
                "free_tokens": 50,
                "calls": 1,
            }

        with pytest.raises(ResearchBenchError) as excinfo:
            run_research_pack_bench(
                task_set=LABELLED_TASKS,
                stop_rule=STOP,
                repo=LABELLED_REPO,
                worker_route="fixture/worker",
                worker_budget=512,
                worker=_quiet_worker,
                researchers=researchers,
                max_tokens=10,
                fixture_mode=True,
            )
        return str(excinfo.value), research_calls["n"]

    first = run_once()
    second = run_once()
    assert first == second
    assert first == ("token budget exhausted", 1)


def test_live_run_without_a_reservation_refuses_before_any_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "unknown"),
    )
    invoked = {"n": 0}

    def researchers(task, call_cap, token_cap):
        invoked["n"] += 1
        return []

    def worker(task, pack, route, budget):
        invoked["n"] += 1
        return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="no provable reservation"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="live/worker",
            worker_budget=512,
            worker=worker,
            researchers=researchers,
            allow_live=True,
            max_calls=10,
            max_tokens=10_000,
            fixture_mode=False,
        )
    assert invoked["n"] == 0


def test_live_reservation_must_cover_every_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.research_pack_bench import LiveReservation

    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "unknown"),
    )
    invoked = {"n": 0}

    def researchers(task, call_cap, token_cap):
        invoked["n"] += 1
        return []

    def worker(task, pack, route, budget):
        invoked["n"] += 1
        return {"passed": True, "frontier_tokens": 0, "free_tokens": 0}

    with pytest.raises(ResearchBenchError, match="reservation cannot cover"):
        run_research_pack_bench(
            task_set=LABELLED_TASKS,
            stop_rule=STOP,
            repo=LABELLED_REPO,
            worker_route="live/worker",
            worker_budget=512,
            worker=worker,
            researchers=researchers,
            allow_live=True,
            max_calls=10,
            max_tokens=10_000,
            reservation=LiveReservation("res-small", calls=1, tokens=20_000),
            fixture_mode=False,
        )
    assert invoked["n"] == 0


def test_live_run_with_a_provable_reservation_bounds_caps_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.research_pack_bench import LiveReservation

    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "unknown"),
    )
    seen: list[tuple[int, int]] = []

    def researchers(task, call_cap, token_cap):
        seen.append((call_cap, token_cap))
        return [{"claim": "return value + 1", "source": "widget.py"}]

    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=_stop_after_one(tmp_path),
        repo=LABELLED_REPO,
        worker_route="live/worker",
        worker_budget=512,
        worker=_quiet_worker,
        researchers=researchers,
        researcher_call_cap=4,
        researcher_token_cap=8_000,
        allow_live=True,
        max_calls=10,
        max_tokens=5_000,
        reservation=LiveReservation("res-1", calls=10, tokens=20_000),
        fixture_mode=False,
    )
    assert report["fixture_mode"] is False
    assert seen == [(4, 5_000)]


def test_live_run_never_accounts_a_synthesis_call_it_did_not_make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.research_pack_bench import LiveReservation

    monkeypatch.setattr(
        "verdict.orchestration.worker_context.collect_provider_units",
        lambda **kwargs: ((), (), "unknown"),
    )
    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=_stop_after_one(tmp_path),
        repo=LABELLED_REPO,
        worker_route="live/worker",
        worker_budget=512,
        worker=_quiet_worker,
        researchers=lambda task, call_cap, token_cap: [
            {"claim": "return value + 1", "source": "widget.py"}
        ],
        researcher_call_cap=1,
        researcher_token_cap=1_000,
        allow_live=True,
        max_calls=6,
        max_tokens=10_000,
        reservation=LiveReservation("res-exact", calls=6, tokens=20_000),
        fixture_mode=False,
    )
    assert report["per_task"]


def test_local_only_providers_exclude_network_backed_providers() -> None:
    from verdict.orchestration.worker_context import local_only_providers
    from verdict.providers.collect import default_providers

    providers = local_only_providers()
    ids = tuple(str(getattr(p, "provider_id", "")) for p in providers)
    assert ids
    assert "hindsight" not in ids
    assert all(pid for pid in ids)
    assert len(providers) < len(default_providers())


def test_local_only_context_build_makes_no_network_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration.contracts import WorkNode
    from verdict.orchestration.worker_context import build_worker_context

    def explode(*args, **kwargs):
        raise AssertionError("network egress during local-only retrieval")

    monkeypatch.setattr("verdict.providers.hindsight._default_transport", explode)
    monkeypatch.setattr("verdict.providers.hindsight.open_no_redirect", explode)
    captured: dict[str, object] = {}

    def fake_collect(**kwargs):
        captured.update(kwargs)
        return ((), (), "unknown")

    monkeypatch.setattr("verdict.orchestration.worker_context.collect_provider_units", fake_collect)
    task = load_task_set(LABELLED_TASKS)[0]
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    context = build_worker_context(node, repo=LABELLED_REPO, local_only=True)
    assert context.text is not None
    providers = captured["providers"]
    assert providers is not None
    assert "hindsight" not in {str(getattr(p, "provider_id", "")) for p in providers}


def test_default_context_still_uses_the_full_provider_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from verdict.orchestration.contracts import WorkNode
    from verdict.orchestration.worker_context import build_worker_context

    captured: dict[str, object] = {}

    def fake_collect(**kwargs):
        captured.update(kwargs)
        return ((), (), "unknown")

    monkeypatch.setattr("verdict.orchestration.worker_context.collect_provider_units", fake_collect)
    task = load_task_set(LABELLED_TASKS)[0]
    node = WorkNode(
        task.task_id,
        task.objective,
        owned_files=task.owned_files,
        required_context=task.required_context,
        verification_command=task.verification_command,
    )
    build_worker_context(node, repo=LABELLED_REPO)
    assert captured["providers"] is None


def test_fixture_bench_run_makes_no_network_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise AssertionError("network egress during fixture bench")

    monkeypatch.setattr("verdict.providers.hindsight._default_transport", explode)
    monkeypatch.setattr("verdict.providers.hindsight.open_no_redirect", explode)
    report = run_research_pack_bench(
        task_set=LABELLED_TASKS,
        stop_rule=STOP,
        repo=LABELLED_REPO,
        worker_route="fixture/worker",
        worker_budget=512,
        worker=_quiet_worker,
        researchers=lambda task, call_cap, token_cap: [
            {"claim": "return value + 1", "source": "widget.py"}
        ],
        fixture_mode=True,
    )
    assert report["fixture_mode"] is True
