"""Drafter/builder/reviewer route quality filters (#1271 follow-up)."""

from pathlib import Path

import pytest

from tests.test_spec_draft_live_wire import _FakeSelector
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


class _Sel(_FakeSelector):
    def __init__(self, rows: list[RouteVerdict]) -> None:
        super().__init__(rows, rows)


class _Ex:
    answer_only_supported = True


def _deps(tmp_path: Path, rows: list[RouteVerdict]) -> dict:
    from unittest.mock import patch

    from tests.test_planner_band import _record, _score, _snapshot
    from verdict.planner_band import _strip_suffix

    sel = _Sel(rows)
    keys = [_strip_suffix(r.route_id) for r in rows]
    snap = _snapshot(*[_record(k, (k,), aa_intelligence=_score(85)) for k in keys])
    with patch("verdict.metadata.store.load_store", return_value=snap):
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


def test_unknown_capacity_healthy_frontier_route_eligible(tmp_path: Path) -> None:
    rows = [
        _v("pfam/unknown-32b", 10, CapacityClass.UNKNOWN),
        _v("workerfam/worker-32b:free", 20),
        _v("revfam/gemini-review-32b:free", 30),
    ]
    deps = _deps(tmp_path, rows)
    assert deps["selection"] == "pfam/unknown-32b"


def test_unknown_capacity_stale_rating_still_excluded(tmp_path: Path) -> None:
    from unittest.mock import patch

    from tests.test_planner_band import FETCHED_NEW, FETCHED_OLD, _record, _score, _snapshot
    from verdict.planner_band import _strip_suffix

    rows = [
        _v("pfam/unknown-32b", 0, CapacityClass.UNKNOWN),
        _v("freefam/free-32b:free", 10),
        _v("revfam/gemini-review-32b:free", 20),
    ]
    snap = _snapshot(
        _record("pfam/unknown-32b", ("pfam/unknown-32b",), aa_intelligence=_score(85, FETCHED_OLD)),
        _record(
            _strip_suffix("freefam/free-32b:free"),
            ("freefam/free-32b:free",),
            aa_intelligence=_score(85, FETCHED_NEW),
        ),
        _record(
            _strip_suffix("revfam/gemini-review-32b:free"),
            ("revfam/gemini-review-32b:free",),
            aa_intelligence=_score(85, FETCHED_NEW),
        ),
    )
    with patch("verdict.metadata.store.load_store", return_value=snap):
        deps = sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "h",
            issue=5,
            gateway="http://g.invalid",
            selector_factory=lambda *a, **kw: _Sel(rows),
            executor=_Ex(),
            publish=False,
        )
    assert deps["selection"] == "freefam/free-32b:free"


def test_unknown_capacity_unhealthy_still_excluded(tmp_path: Path) -> None:
    from dataclasses import replace

    rows = [
        replace(
            _v("pfam/unknown-32b", 0, CapacityClass.UNKNOWN), failed_stage=EligibilityStage.HEALTHY
        ),
        _v("freefam/free-32b:free", 10),
        _v("revfam/gemini-review-32b:free", 20),
    ]
    with pytest.raises(RuntimeError, match="route_unavailable:no_non_metered_frontier"):
        _deps(tmp_path, rows)


def test_metered_only_frontier_raises_typed_reason(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="route_unavailable:no_non_metered_frontier"):
        _deps(tmp_path, [_v("paid/claude-32b", 1, CapacityClass.METERED)])


def test_only_tiny_routes_fail_closed(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="no_non_metered_frontier"):
        _deps(tmp_path, [_v("kilocode/liquid/lfm-3-1.7b:free", 5)])


def test_draft_uses_confirmed_planner_not_rank_zero(tmp_path, monkeypatch):
    from tests.test_planner_band import _record, _score, _snapshot

    snap = _snapshot(
        _record("p/a", ("p/alpha",), aa_intelligence=_score(5)),
        _record("p/b", ("p/beta",), aa_intelligence=_score(90)),
    )
    monkeypatch.setattr("verdict.metadata.store.load_store", lambda: snap)
    selector = _Sel([_v("p/alpha", 0), _v("p/beta", 1), _v("p/gamma", 2)])

    def factory(*args, **kwargs):
        assert kwargs["capacity"] == ("free", "subscription", "unknown")
        return selector

    deps = sd._build_live_specify_draft_deps(
        root=tmp_path, home=tmp_path / "h", issue=5, selector_factory=factory, executor=_Ex()
    )
    assert deps["selection"] == "p/beta"
    assert deps["builder_route"] == "p/alpha"
    assert deps["reviewer_candidates"] == ["p/gamma"]


@pytest.mark.parametrize(
    "failure", ["refused", "metered", "outsider", "unconfirmed", "missing", "stale"]
)
def test_unqualified_draft_never_publishes(tmp_path, monkeypatch, failure):
    from dataclasses import replace

    from tests.test_planner_band import FETCHED_NEW, FETCHED_OLD, _record, _score, _snapshot

    score = _score(90, FETCHED_OLD if failure == "stale" else FETCHED_NEW)
    snap = _snapshot(
        _record("p/a", ("p/alpha",), aa_intelligence=score if failure != "missing" else None)
    )
    monkeypatch.setattr("verdict.metadata.store.load_store", lambda: snap)
    selector = _Sel([_v("p/alpha", 0), _v("p/beta", 1), _v("p/gamma", 2)])

    def choose(req, *, now):
        assert failure not in ("missing", "stale")
        cap = CapacityClass.METERED if failure == "metered" else CapacityClass.FREE
        chosen = replace(
            _v("p/beta" if failure == "outsider" else "p/alpha", 0, cap),
            reached=EligibilityStage.TASK_ELIGIBLE
            if failure == "unconfirmed"
            else EligibilityStage.SELECTED,
        )
        return (None if failure == "refused" else chosen), ()

    monkeypatch.setattr(selector, "select", choose, raising=False)
    with pytest.raises(
        (RuntimeError, ValueError), match=r"no_frontier_or_fallback_planner|route_unavailable"
    ):
        sd._build_live_specify_draft_deps(
            root=tmp_path,
            home=tmp_path / "h",
            issue=5,
            selector_factory=lambda *a, **kw: selector,
            executor=_Ex(),
        )
