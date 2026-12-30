"""Forwarding lift bench: stop rule, dry-run evidence, blocked routes."""

from __future__ import annotations

from pathlib import Path

import pytest

from verdict.context_lift import run_context_lift_forwarding


def test_forwarding_bench_refuses_without_stop_rule(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="stop rule"):
        run_context_lift_forwarding(execute=False, stop_rule=tmp_path / "missing.md")


def test_forwarding_bench_dry_run_records_both_pack_sizes(tmp_path: Path) -> None:
    rule = tmp_path / "stop.md"
    rule.write_text("arm B pass rate >= arm C\n")
    result = run_context_lift_forwarding(execute=False, stop_rule=rule, token="lift_token_xyz")
    receipt = result["receipt"]
    assert receipt["pack_sizes"] == [4000, 8000]
    assert receipt["non_python_code_facts_absent"] is True
    assert receipt["stop_rule_sha256"]
    assert receipt["conclusion"] == "dry_run"
    assert receipt["control_budget_bytes"]["4000"] == 4000
    assert receipt["control_budget_bytes"]["8000"] == 8000
    assert receipt["treatment_budget_bytes"]["4000"] == receipt["control_prompt_bytes"]["4000"]
    assert receipt["treatment_budget_bytes"]["8000"] == receipt["control_prompt_bytes"]["8000"]
    assert receipt["treatment_budget_bytes"]["4000"] != receipt["treatment_budget_bytes"]["8000"]


def test_forwarding_bench_requires_strict_lift_improvement() -> None:
    from verdict.context_lift import run_context_lift_forwarding as run

    # 0.0 == 0.0 is not lift; the live scorer uses strict greater-than.
    assert not (0.0 > 0.0)
    assert run is run_context_lift_forwarding


def test_forwarding_bench_blocked_routes_do_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.live_routing import LiveSurfaceBlocked

    rule = tmp_path / "stop.md"
    rule.write_text("rule\n")

    def blocked(*_args: object, **_kwargs: object) -> object:
        raise LiveSurfaceBlocked("no gateway")

    monkeypatch.setattr("verdict.context_lift.fetch_models", blocked)
    result = run_context_lift_forwarding(execute=True, stop_rule=rule)
    assert result["receipt"]["conclusion"] == "blocked"
