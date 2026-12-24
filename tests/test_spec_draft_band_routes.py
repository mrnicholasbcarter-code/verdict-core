"""Drafter/builder/reviewer route quality filters (#1271 follow-up)."""

from pathlib import Path

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import CapacityClass, EligibilityStage, RouteVerdict


def _v(route_id: str, rank: int, cap: CapacityClass = CapacityClass.FREE) -> RouteVerdict:
    return RouteVerdict(
        route_id=route_id,
        provider=route_id.split("/", 1)[0],
        reached=EligibilityStage.TASK_ELIGIBLE,
        failed_stage=None,
        reason="eligible",
        capacity_class=cap,
        rank=rank,
    )


class _Sel:
    def __init__(self, rows: list[RouteVerdict]) -> None:
        self.rows = rows

    def evaluate(self, requirements, *, now):
        return tuple(self.rows)


class _Ex:
    answer_only_supported = True


def _deps(tmp_path: Path, rows: list[RouteVerdict]) -> dict:
    sel = _Sel(rows)
    return sd._build_live_specify_draft_deps(
        root=tmp_path,
        home=tmp_path / "h",
        issue=5,
        gateway="http://g.invalid",
        selector_factory=lambda *a, **kw: sel,
        executor=_Ex(),
        publish=False,
    )


def test_tiny_param_and_alias_models_excluded_over_strong(tmp_path: Path) -> None:
    rows = [
        _v("kilocode/liquid/lfm-3-1.7b:free", 10),
        _v("aihorde/Llama-3.2-3B-Instruct", 11),
        _v("codex/codex-auto-review", 12),
        _v("strong/strong-32b-thinking:free", 50),
        _v("reviewerfam/other-32b:free", 60),
    ]
    deps = _deps(tmp_path, rows)
    assert deps["selection"] == "strong/strong-32b-thinking:free"
    assert deps["builder_route"] == "strong/strong-32b-thinking:free"


def test_selector_rank_orders_non_metered_candidates(tmp_path: Path) -> None:
    rows = [
        _v("p/alpha-30b:free", 90),
        _v("p/beta-30b:free", 10),
        _v("p/gamma-30b", 1, CapacityClass.METERED),
    ]
    deps = _deps(tmp_path, rows)
    assert deps["selection"] == "p/beta-30b:free"


def test_only_tiny_routes_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no_non_metered_frontier"):
        _deps(tmp_path, [_v("kilocode/liquid/lfm-3-1.7b:free", 5)])
