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


def test_arm_c_padding_and_size_control() -> None:
    text, ok = pad_arm_c(("aaaa", "bbbbbbbb", "cccccccccccc"), 4)
    assert ok or text
    too_small, valid = pad_arm_c(("short",), 100)
    assert valid is False
    assert too_small == "short"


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
    assert report["arms"]["B"]["citation_errors"] >= 1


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
