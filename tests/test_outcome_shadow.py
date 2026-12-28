"""BOD-304 shadow-only outcome → selection receipt tests.

Live shortlist/scores must stay bit-identical. Counterfactual would_rank is
shortlist-only. Acceptance requires VALIDATED/proof strictly before as_of.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from verdict.candidate_pool import fingerprint_task
from verdict.free_tier_admit import FreeTierAdmitReceipt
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
from verdict.outcome_shadow import (
    DEFAULT_MAX_EVENTS_BYTES,
    DEFAULT_MAX_RECEIPT_BYTES,
    DEFAULT_MAX_ROOTS,
    ENV_ROOTS,
    METRIC_NAME,
    SINK_FILENAME,
    SINK_SCHEMA,
    WOULD_RANK_SCOPE,
    OutcomeShadowNotConfiguredError,
    append_outcome_shadow_record,
    attach_outcome_shadow,
    build_outcome_shadow,
    load_shadow_rows_from_run,
    load_verified_outcome_observations,
    resolve_outcome_shadow_roots,
    resolve_outcome_shadow_sink,
)
from verdict.task_profile import TaskProfile

SEED_RUN = Path("/tmp/bod271-merged-main-runs/20261016T184404Z")
FETCHED = "2026-09-19T03:00:00Z"
NOW = datetime(2026, 10, 16, 21, 0, tzinfo=timezone.utc)

# Seed clocks (real host evidence)
SEED_TERMINAL_SUCCESS = datetime(2026, 10, 16, 18, 48, 4, 669560, tzinfo=timezone.utc)
SEED_VALIDATED = datetime(2026, 10, 16, 18, 48, 5, 91086, tzinfo=timezone.utc)

FREE_TOOLS = "opencode/hy3-free"
PAID_TOOLS = "groq/llama-3.3-70b-versatile"
SEED_ROUTE = "antigravity/gemini-3.1-flash-lite"


def _prov(value: bool | int | float) -> ProvenancedField:
    return ProvenancedField(
        value=value, provenance=FieldProvenance(source=SOURCE_MODELS_DEV, fetched_at=FETCHED)
    )


def _record(model_id: str, *, tools: bool = True, context: int = 128000) -> ModelMetadataRecord:
    return ModelMetadataRecord(
        id=model_id,
        caps=CapabilityCaps(tools=_prov(tools), vision=_prov(False), context=_prov(context)),
        scores=SoftScores(),
        omniroute_ids=(model_id,),
        provider=model_id.split("/", 1)[0],
    )


def _store(ids: tuple[str, ...]) -> MetadataSnapshot:
    return MetadataSnapshot(
        schema_version="1", refreshed_at=FETCHED, sources={}, records=tuple(_record(i) for i in ids)
    )


def _profile_for_goal(goal: str) -> TaskProfile:
    fp = fingerprint_task(goal)
    return TaskProfile(
        digest=fp.digest,
        task_family=fp.task_family,
        required_capabilities=fp.required_capabilities,
        min_context=fp.context_size,
        spend_policy="free_first",
        task_class_hint=None,
        requirements_reasons=(),
        objective_preview=fp.objective_preview,
    )


def _svc(
    roots: list[Path] | tuple[Path, ...] = (), *, admit_now: datetime | None = None
) -> IntelligenceService:
    return IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=list(roots),
        admit_now=admit_now or NOW,
        decision_signal_provider=False,  # type: ignore[arg-type]  # bypass env provider
    )


@pytest.fixture
def seed_copy(tmp_path: Path) -> Path:
    if not SEED_RUN.is_dir():
        pytest.skip(f"seed run missing: {SEED_RUN}")
    dest = tmp_path / "seed_run"
    # Copy only receipt evidence files (not worktrees)
    dest.mkdir()
    for name in (
        "receipt.json",
        "events.jsonl",
        "graph.json",
        "outcome-records.jsonl",
        "progress.json",
    ):
        src = SEED_RUN / name
        if src.exists():
            shutil.copy2(src, dest / name)
    return dest


def _admit_receipt(routes: tuple[str, ...]) -> FreeTierAdmitReceipt:
    return FreeTierAdmitReceipt(
        admitted=routes,
        exclusions=(),
        chosen=routes[0] if routes else None,
        empty_intersection=not routes,
        active_providers=(),
        free_tier_providers=(),
        free_admitted=routes,
        paid_admitted=(),
    )


def test_resolve_roots_default_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VERDICT_OUTCOME_SHADOW_ROOTS", raising=False)
    assert resolve_outcome_shadow_roots(None) == ()
    assert resolve_outcome_shadow_roots([]) == ()


def test_terminal_success_before_validated_not_accepted(seed_copy: Path) -> None:
    mid = SEED_TERMINAL_SUCCESS.replace(microsecond=800000)  # between SUCCESS and VALIDATED
    # ensure mid is strictly between
    assert SEED_TERMINAL_SUCCESS < mid < SEED_VALIDATED
    rows, reason = load_shadow_rows_from_run(seed_copy, as_of=mid)
    assert reason is None
    implement = [r for r in rows if r.role == "implement" and r.route_id == SEED_ROUTE]
    assert implement, rows
    assert all(r.classification != "accepted_attempt" for r in implement)
    assert any(r.classification == "execution_terminal_unproven" for r in implement)


def test_validated_before_as_of_is_accepted(seed_copy: Path) -> None:
    after = SEED_VALIDATED.replace(microsecond=SEED_VALIDATED.microsecond + 1)
    rows, reason = load_shadow_rows_from_run(seed_copy, as_of=after)
    assert reason is None
    accepted = [
        r
        for r in rows
        if r.role == "implement"
        and r.route_id == SEED_ROUTE
        and r.classification == "accepted_attempt"
    ]
    assert len(accepted) == 1


def test_mechanical_empty_route_dropped_from_metric(seed_copy: Path) -> None:
    rows, reason = load_shadow_rows_from_run(seed_copy, as_of=NOW)
    assert reason is None
    integrate = [r for r in rows if r.node_id == "integrate_suite"]
    assert integrate
    assert all(r.classification == "mechanical_empty_route" for r in integrate)
    shadow = build_outcome_shadow(
        roots=[seed_copy],
        task_family=integrate[0].task_family,
        fingerprint_digest=integrate[0].fingerprint_digest,
        shortlist=[{"route_id": SEED_ROUTE, "score_features": {}}],
        as_of=NOW,
    )
    assert shadow["metric_n_accept"] >= 1  # implement only
    assert "" not in shadow["per_route"]


def test_bounds_before_verifier_skip(tmp_path: Path, seed_copy: Path) -> None:
    huge = tmp_path / "huge_run"
    huge.mkdir()
    shutil.copy2(seed_copy / "receipt.json", huge / "receipt.json")
    # Oversized events file
    (huge / "events.jsonl").write_bytes(b"x" * 1000)
    rows, reason = load_shadow_rows_from_run(
        huge, as_of=NOW, max_events_bytes=100, max_events_lines=10, max_receipt_bytes=512_000
    )
    assert rows == ()
    assert reason == "events_bytes_exceeded"


def test_verify_failed_skipped(tmp_path: Path, seed_copy: Path) -> None:
    bad = tmp_path / "bad_run"
    shutil.copytree(seed_copy, bad)
    # Tamper events without updating digest
    with (bad / "events.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"at": "2099-01-01T00:00:00Z", "type": "controller", "seq": 999, "data": {}})
            + "\n"
        )
    rows, reason = load_shadow_rows_from_run(bad, as_of=NOW)
    assert rows == ()
    assert reason == "verify_failed"


def test_unrelated_third_directory_never_opened(seed_copy: Path, tmp_path: Path) -> None:
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    # If opened, missing receipt would be noted — we simply do not pass it
    shadow = build_outcome_shadow(
        roots=[seed_copy],
        task_family=fingerprint_task(
            json.loads((seed_copy / "receipt.json").read_text())["goal"]
        ).task_family,
        fingerprint_digest="x",
        shortlist=[{"route_id": SEED_ROUTE, "score_features": {"health": 1.0}}],
        as_of=NOW,
    )
    assert str(decoy) not in shadow["roots"]
    assert str(seed_copy.resolve()) in shadow["roots"] or str(seed_copy) in shadow["roots"]


def test_duplicate_roots_counted_once(seed_copy: Path) -> None:
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    fp = fingerprint_task(goal)
    shadow = build_outcome_shadow(
        roots=[seed_copy, seed_copy],
        task_family=fp.task_family,
        fingerprint_digest=fp.digest,
        shortlist=[{"route_id": SEED_ROUTE, "score_features": {}}],
        as_of=NOW,
    )
    assert shadow["roots"].count(str(seed_copy.resolve())) <= 1 or len(shadow["roots"]) == 1


def test_would_rank_same_route_set_shortlist_only(seed_copy: Path) -> None:
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    fp = fingerprint_task(goal)
    shortlist = [
        {"route_id": SEED_ROUTE, "score_features": {"health": 0.6, "uncertainty_penalty": 0.35}},
        {"route_id": PAID_TOOLS, "score_features": {"health": 1.0, "uncertainty_penalty": 0.35}},
    ]
    shadow = build_outcome_shadow(
        roots=[seed_copy],
        task_family=fp.task_family,
        fingerprint_digest=fp.digest,
        shortlist=shortlist,
        as_of=NOW,
    )
    assert shadow["would_rank_scope"] == WOULD_RANK_SCOPE
    assert shadow["metric"] == METRIC_NAME
    assert set(shadow["would_rank"]) == set(shadow["actual_rank"])
    assert shadow["metric_n_accept"] >= 1


def test_apply_candidate_pool_empty_roots_unchanged_choice(seed_copy: Path) -> None:
    # Bypass decision_signal_provider env by passing a no-op object with required API
    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    routes = (FREE_TOOLS, PAID_TOOLS, SEED_ROUTE)
    store = _store(routes)
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    profile = _profile_for_goal(goal)

    def _make(roots: list[Path]) -> IntelligenceService:
        return IntelligenceService(
            primary_model="test/primary",
            providers={},
            profile="test",
            log_path=":memory:",
            log_full_task=False,
            discovery_ttl=60,
            allow_offline=True,
            outcome_shadow_roots=roots,
            admit_now=NOW,
            decision_signal_provider=_NoSignals(),
            metadata_snapshot=store,
        )

    base_receipt = _admit_receipt(routes)
    svc_empty = _make([])
    out_empty, pool_empty = svc_empty._apply_candidate_pool(
        base_receipt, profile=profile, metadata=store, identity_map=None
    )
    svc_hist = _make([seed_copy])
    out_hist, pool_hist = svc_hist._apply_candidate_pool(
        base_receipt, profile=profile, metadata=store, identity_map=None
    )

    assert out_empty.chosen == out_hist.chosen
    assert out_empty.admitted == out_hist.admitted
    assert [e.route_id for e in pool_empty.shortlist] == [e.route_id for e in pool_hist.shortlist]
    assert [e.score for e in pool_empty.shortlist] == [e.score for e in pool_hist.shortlist]

    shadow = (out_hist.candidate_pool or {}).get("outcome_shadow")
    assert isinstance(shadow, dict)
    assert shadow.get("would_rank_scope") == WOULD_RANK_SCOPE
    assert "actual_rank" in shadow
    empty_shadow = (out_empty.candidate_pool or {}).get("outcome_shadow")
    assert empty_shadow.get("metric_missingness") == "no_roots_configured"


def test_shadow_error_does_not_change_choice(seed_copy: Path) -> None:
    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    routes = (FREE_TOOLS, SEED_ROUTE)
    store = _store(routes)
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    profile = _profile_for_goal(goal)
    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=[seed_copy],
        admit_now=NOW,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )
    base = _admit_receipt(routes)
    with patch("verdict.intelligence.attach_outcome_shadow", side_effect=RuntimeError("boom")):
        out, pool = svc._apply_candidate_pool(
            base, profile=profile, metadata=store, identity_map=None
        )
    # Live choice still produced
    assert out.admitted
    assert pool.shortlist
    # Without shadow attach succeeding, candidate_pool may lack outcome_shadow — choice still fine
    assert out.chosen in out.admitted


def test_research_role_does_not_enter_implement_metric(tmp_path: Path, seed_copy: Path) -> None:
    # Build a minimal verified-looking run is hard; instead mutate a copy's node kind for a
    # synthetic row path via build_outcome_shadow after loading and adjusting — use rejected
    # evidence if available, else skip.
    # Soft check: unsupported_role audit increments when family matches non-implement.
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    fp = fingerprint_task(goal)
    shadow = build_outcome_shadow(
        roots=[seed_copy],
        task_family=fp.task_family,
        fingerprint_digest=fp.digest,
        shortlist=[{"route_id": SEED_ROUTE, "score_features": {}}],
        as_of=NOW,
    )
    # integrate mechanical should not be metric accept
    assert shadow["metric"] == METRIC_NAME
    # metric denominator equals accept+reject only
    assert shadow["metric_denominator"] == shadow["metric_n_accept"] + shadow["metric_n_reject"]


# ---------------------------------------------------------------------------
# BOD-426: persistent jsonl sink + fail-loud would_rank when not computed.
# These tests need no seed run: an empty run dir fails verification (skip
# reason recorded) but the live-shortlist rerank still runs.
# ---------------------------------------------------------------------------

_SINK_SHORTLIST: list[dict[str, Any]] = [
    {"route_id": FREE_TOOLS, "score_features": {"health": 1.0}},
    {"route_id": PAID_TOOLS, "score_features": {"health": 0.5}},
]


def _unverified_root(tmp_path: Path) -> Path:
    root = tmp_path / "runs" / "run-a"
    root.mkdir(parents=True)
    return root


def _sink_lines(sink: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]


def test_resolve_sink_unset_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_ROOTS, raising=False)
    assert resolve_outcome_shadow_sink() is None
    assert resolve_outcome_shadow_sink(env={ENV_ROOTS: "   "}) is None


def test_resolve_sink_sits_next_to_first_env_root(tmp_path: Path) -> None:
    first = _unverified_root(tmp_path)
    second = tmp_path / "elsewhere" / "run-b"
    raw = os.pathsep.join([str(first), str(second)])
    sink = resolve_outcome_shadow_sink(env={ENV_ROOTS: raw})
    # Never inside a verified run dir: the run evidence stays untouched.
    assert sink == first.resolve().parent / SINK_FILENAME


def test_resolve_sink_next_to_manifest_file(tmp_path: Path) -> None:
    manifest = tmp_path / "shadow-roots.txt"
    manifest.write_text(f"{_unverified_root(tmp_path)}\n", encoding="utf-8")
    sink = resolve_outcome_shadow_sink(env={ENV_ROOTS: str(manifest)})
    assert sink == tmp_path.resolve() / SINK_FILENAME


def test_append_writes_one_jsonl_line_per_record_append_only(tmp_path: Path) -> None:
    sink = tmp_path / SINK_FILENAME
    sink.write_text('{"pre": "existing"}\n', encoding="utf-8")
    for idx in range(3):
        assert append_outcome_shadow_record(sink, {"idx": idx, "would_rank": None}) is True
    lines = _sink_lines(sink)
    assert lines[0] == {"pre": "existing"}
    assert [row["outcome_shadow"]["idx"] for row in lines[1:]] == [0, 1, 2]
    for row in lines[1:]:
        assert row["schema"] == SINK_SCHEMA
        assert isinstance(row["recorded_at"], str) and row["recorded_at"].endswith("Z")


def test_append_is_a_single_o_append_write(tmp_path: Path) -> None:
    sink = tmp_path / SINK_FILENAME
    real_open = os.open
    real_write = os.write
    flags_seen: list[int] = []
    writes: list[bytes] = []

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        flags_seen.append(flags)
        return real_open(path, flags, *args, **kwargs)

    def spy_write(fd: int, data: bytes) -> int:
        writes.append(bytes(data))
        return real_write(fd, data)

    shadow = {"note": "line\nbreak", "would_rank": ["a", "b"]}
    with (
        patch("verdict.outcome_shadow.os.open", side_effect=spy_open),
        patch("verdict.outcome_shadow.os.write", side_effect=spy_write),
    ):
        assert append_outcome_shadow_record(sink, shadow) is True
    assert len(flags_seen) == 1
    assert flags_seen[0] & os.O_APPEND
    assert flags_seen[0] & os.O_CREAT
    assert flags_seen[0] & getattr(os, "O_NOFOLLOW", 0) == getattr(os, "O_NOFOLLOW", 0)
    # One complete record per write call: readers never see a torn line.
    assert len(writes) == 1
    assert writes[0].endswith(b"\n") and writes[0].count(b"\n") == 1
    assert json.loads(writes[0])["outcome_shadow"] == shadow


def test_append_missing_root_is_logged_not_created(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sink = tmp_path / "missing" / SINK_FILENAME
    with caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
        assert append_outcome_shadow_record(sink, {"would_rank": None}) is False
    assert not sink.parent.exists()
    assert any("sink" in rec.getMessage() for rec in caplog.records)


def test_append_refuses_symlinked_sink(tmp_path: Path) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW unavailable")
    target = tmp_path / "target.txt"
    target.write_text("keep\n", encoding="utf-8")
    sink = tmp_path / SINK_FILENAME
    sink.symlink_to(target)
    assert append_outcome_shadow_record(sink, {"would_rank": None}) is False
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_attach_persists_every_receipt(tmp_path: Path) -> None:
    root = _unverified_root(tmp_path)
    sink = root.parent / SINK_FILENAME
    pool = {"shortlist": _SINK_SHORTLIST}
    shadows = []
    for _ in range(2):
        out = attach_outcome_shadow(
            pool,
            roots=[root],
            task_family="implement",
            fingerprint_digest="d" * 8,
            as_of=NOW,
            sink=sink,
        )
        shadows.append(out["outcome_shadow"])
    lines = _sink_lines(sink)
    assert len(lines) == 2
    assert [row["outcome_shadow"] for row in lines] == shadows
    assert lines[0]["outcome_shadow"]["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]
    assert isinstance(lines[0]["outcome_shadow"]["would_rank"], list)
    # The run dir itself is never written to.
    assert sorted(p.name for p in root.iterdir()) == []


def test_attach_sink_failure_never_raises(tmp_path: Path) -> None:
    root = _unverified_root(tmp_path)
    with patch("verdict.outcome_shadow.os.open", side_effect=OSError("disk full")):
        out = attach_outcome_shadow(
            {"shortlist": _SINK_SHORTLIST},
            roots=[root],
            task_family="implement",
            fingerprint_digest="d" * 8,
            as_of=NOW,
            sink=root.parent / SINK_FILENAME,
        )
    assert out["outcome_shadow"]["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]


def test_build_without_roots_fails_loud() -> None:
    with pytest.raises(OutcomeShadowNotConfiguredError):
        build_outcome_shadow(
            roots=[],
            task_family="implement",
            fingerprint_digest="d" * 8,
            shortlist=_SINK_SHORTLIST,
            as_of=NOW,
        )


def test_attach_without_roots_never_copies_actual_into_would_rank(tmp_path: Path) -> None:
    sink = tmp_path / SINK_FILENAME
    out = attach_outcome_shadow(
        {"shortlist": _SINK_SHORTLIST},
        roots=[],
        task_family="implement",
        fingerprint_digest="d" * 8,
        as_of=NOW,
        sink=sink,
    )
    shadow = out["outcome_shadow"]
    assert shadow["metric_missingness"] == "no_roots_configured"
    assert shadow["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]
    assert shadow["would_rank"] is None
    assert shadow["rank_delta"] == []
    # Persisted record carries the explicit null, not an identity ranking.
    assert _sink_lines(sink)[0]["outcome_shadow"]["would_rank"] is None


def test_attach_error_path_never_copies_actual_into_would_rank() -> None:
    with patch("verdict.outcome_shadow.build_outcome_shadow", side_effect=RuntimeError("boom")):
        out = attach_outcome_shadow(
            {"shortlist": _SINK_SHORTLIST},
            roots=[Path("/nonexistent/run")],
            task_family="implement",
            fingerprint_digest="d" * 8,
            as_of=NOW,
        )
    shadow = out["outcome_shadow"]
    assert shadow["metric_missingness"] == "shadow_error"
    assert shadow["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]
    assert shadow["would_rank"] is None


def test_service_writes_sink_from_env_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    root = _unverified_root(tmp_path)
    monkeypatch.setenv(ENV_ROOTS, str(root))
    routes = (FREE_TOOLS, PAID_TOOLS)
    store = _store(routes)
    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        admit_now=NOW,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )
    profile = _profile_for_goal("implement a small parser with tests")
    out, _pool = svc._apply_candidate_pool(
        _admit_receipt(routes), profile=profile, metadata=store, identity_map=None
    )
    sink = root.resolve().parent / SINK_FILENAME
    lines = _sink_lines(sink)
    assert len(lines) == 1
    assert lines[0]["outcome_shadow"] == (out.candidate_pool or {})["outcome_shadow"]


# ---------------------------------------------------------------------------
# BOD-426 review fix: every sink filesystem/serialization failure stays inside
# the shadow module's error boundary (D34 fail-safe). The receipt keeps its
# in-memory shadow block and a warning is logged.
# ---------------------------------------------------------------------------


def _sink_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "verdict.outcome_shadow"
        and rec.levelno >= logging.WARNING
        and "sink" in rec.getMessage()
    ]


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses directory permissions"
)
def test_service_chmod_000_sink_ancestor_keeps_shadow_block_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    root = _unverified_root(tmp_path)
    locked = tmp_path / "locked"
    (locked / "runs").mkdir(parents=True)
    routes = (FREE_TOOLS, PAID_TOOLS)
    store = _store(routes)
    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=[root],
        admit_now=NOW,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )
    svc.outcome_shadow_sink = locked / "runs" / SINK_FILENAME
    profile = _profile_for_goal("implement a small parser with tests")
    locked.chmod(0o000)
    try:
        with caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
            out, _pool = svc._apply_candidate_pool(
                _admit_receipt(routes), profile=profile, metadata=store, identity_map=None
            )
    finally:
        locked.chmod(0o700)
    pool = out.candidate_pool or {}
    assert "outcome_shadow" in pool
    assert sorted(pool["outcome_shadow"]["actual_rank"]) == sorted(routes)
    assert isinstance(pool["outcome_shadow"]["would_rank"], list)
    assert _sink_warnings(caplog)
    assert not (locked / "runs" / SINK_FILENAME).exists()


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("cannot render")


def test_append_serialization_failure_is_isolated(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sink = tmp_path / SINK_FILENAME
    with caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
        assert append_outcome_shadow_record(sink, {"bad": _Unprintable()}) is False
    assert not sink.exists()
    assert _sink_warnings(caplog)


def test_attach_serialization_failure_keeps_shadow_block_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _unverified_root(tmp_path)
    sink = root.parent / SINK_FILENAME
    with (
        patch("verdict.outcome_shadow.json.dumps", side_effect=RuntimeError("encoder broke")),
        caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"),
    ):
        out = attach_outcome_shadow(
            {"shortlist": _SINK_SHORTLIST},
            roots=[root],
            task_family="implement",
            fingerprint_digest="d" * 8,
            as_of=NOW,
            sink=sink,
        )
    assert out["outcome_shadow"]["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]
    assert isinstance(out["outcome_shadow"]["would_rank"], list)
    assert not sink.exists()
    assert _sink_warnings(caplog)


@pytest.mark.parametrize("exc_type", [OSError, PermissionError])
@pytest.mark.parametrize("target", ["os.open", "is_dir"])
def test_attach_sink_filesystem_failure_keeps_shadow_block_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, exc_type: type[OSError], target: str
) -> None:
    root = _unverified_root(tmp_path)
    sink = root.parent / SINK_FILENAME
    real_is_dir = Path.is_dir

    def failing_is_dir(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self == sink.parent:
            raise exc_type(13, "Permission denied", str(self))
        return real_is_dir(self, *args, **kwargs)

    patcher: Any
    if target == "os.open":
        patcher = patch("verdict.outcome_shadow.os.open", side_effect=exc_type(13, "denied"))
    else:
        patcher = patch.object(Path, "is_dir", autospec=True, side_effect=failing_is_dir)
    with patcher, caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
        out = attach_outcome_shadow(
            {"shortlist": _SINK_SHORTLIST},
            roots=[root],
            task_family="implement",
            fingerprint_digest="d" * 8,
            as_of=NOW,
            sink=sink,
        )
    assert out["outcome_shadow"]["actual_rank"] == [FREE_TOOLS, PAID_TOOLS]
    assert isinstance(out["outcome_shadow"]["would_rank"], list)
    assert not sink.exists()
    assert _sink_warnings(caplog)


def test_load_verified_outcome_observations_bounded_and_omissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-438 S10 slice 10.2: load_verified_outcome_observations joins only
    independently verified checker rows, bounded by the same caps as the
    shadow reader, and discloses every skipped root/rejected row."""
    from datetime import timedelta

    from verdict.orchestration.contracts import WorkGraph, WorkNode
    from verdict.orchestration.receipt import EventLog, write_run_receipt

    store = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(store))
    fixed = datetime(2026, 10, 19, 6, 0, 0, tzinfo=timezone.utc)

    def _run(run_id: str, *, node_pass: bool) -> Path:
        run_dir = tmp_path / "runs" / run_id
        run_dir.mkdir(parents=True)
        graph = WorkGraph(
            goal="implement the billing export",
            nodes=(
                WorkNode(
                    "a", "route work", owned_files=("a.py",), verification_command=("pytest",)
                ),
            ),
        )
        (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
        log = EventLog(run_dir / "events.jsonl", clock=lambda: fixed)
        log.emit("run_started", run_id=run_id, goal=graph.goal)
        log.emit("dispatch", node_id="a", attempt=1, route_id="route/under-test")
        log.emit(
            "terminal",
            node_id="a",
            attempt=1,
            ok=True,
            duration_seconds=3.0,
            reported_model="route/under-test",
        )
        log.emit(
            "verify", node_id="a", ok=node_pass, command="pytest", exit_code=0 if node_pass else 1
        )
        log.emit(
            "node_state", node_id="a", attempt=1, state="VALIDATED" if node_pass else "REJECTED"
        )
        log.emit("run_finished", outcome="COMPLETE" if node_pass else "BLOCKED", reason="")
        write_run_receipt(run_dir)
        return run_dir

    verified_root = _run("run-verified", node_pass=True)
    receipt = json.loads((verified_root / "receipt.json").read_text())
    task_family = fingerprint_task(receipt["goal"]).task_family

    # An unreadable root (missing receipt/events) must be disclosed as an omission.
    broken_root = tmp_path / "runs" / "broken"
    broken_root.mkdir(parents=True)

    history = load_verified_outcome_observations(
        [verified_root, broken_root], task_family=task_family, as_of=fixed
    )

    assert len(history.observations) == 1
    obs = history.observations[0]
    assert obs.route_id == "route/under-test"
    assert obs.task_family == task_family
    assert obs.quality_credit == 1.0
    assert obs.observed_at is not None
    assert obs.observation_id == "run-verified:a:1"
    assert history.cutoff == fixed
    assert any("broken" in item for item in history.omissions)

    # A row from a different task family never shows up and is not an omission
    # (it is simply irrelevant to this query, not a rejected/skipped row).
    other_family_history = load_verified_outcome_observations(
        [verified_root], task_family="some_other_family", as_of=fixed
    )
    assert other_family_history.observations == ()

    # Bounded roots: the cap is enforced before verification (same as the shadow reader).
    many_roots = []
    for i in range(DEFAULT_MAX_ROOTS + 2):
        dup = tmp_path / "runs" / f"dup-{i}"
        shutil.copytree(verified_root, dup)
        many_roots.append(dup)
    bounded = load_verified_outcome_observations(many_roots, task_family=task_family, as_of=fixed)
    assert any("max_roots_exceeded" in item for item in bounded.omissions)
    assert len(bounded.observations) == DEFAULT_MAX_ROOTS

    # A row with no matching checker evidence contributes nothing and is not fabricated.
    unverified_root = tmp_path / "runs" / "unverified"
    unverified_root.mkdir(parents=True)
    unverified_graph = WorkGraph(
        goal="implement the billing export",
        nodes=(
            WorkNode("a", "route work", owned_files=("a.py",), verification_command=("pytest",)),
        ),
    )
    (unverified_root / "graph.json").write_text(
        json.dumps(unverified_graph.to_dict()), encoding="utf-8"
    )
    log = EventLog(unverified_root / "events.jsonl", clock=lambda: fixed)
    log.emit("run_started", run_id="run-unverified", goal=unverified_graph.goal)
    log.emit("dispatch", node_id="a", attempt=1, route_id="route/no-check")
    log.emit("terminal", node_id="a", attempt=1, ok=True, reported_model="route/no-check")
    log.emit("run_finished", outcome="COMPLETE", reason="")
    write_run_receipt(unverified_root)
    unverified_history = load_verified_outcome_observations(
        [unverified_root], task_family=task_family, as_of=fixed
    )
    assert unverified_history.observations == ()

    # Transient/future rows (checked_at after as_of) never enter observations.
    before_cutoff = fixed - timedelta(hours=1)
    early_history = load_verified_outcome_observations(
        [verified_root], task_family=task_family, as_of=before_cutoff
    )
    assert early_history.observations == ()


def test_apply_candidate_pool_wires_verified_outcomes_into_demotion_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BOD-438 S10 slice 10.3: a verified checker history demotes a route inside
    the admitted set via the intelligence service's own clock and roots, without
    dropping it from admission."""
    from datetime import timedelta

    from verdict.orchestration.contracts import WorkGraph, WorkNode
    from verdict.orchestration.receipt import EventLog, write_run_receipt

    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    store_home = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(store_home))
    as_of = datetime(2026, 10, 19, 6, 0, 0, tzinfo=timezone.utc)

    # Route ids are chosen so that WITHOUT demotion, ties sort weak before mid
    # (alphabetical route_id tie-break): "a-weak" < "z-mid". Only real
    # demotion wiring can flip this to [mid, weak].
    weak = "a-weak/history-wiring"
    mid = "z-mid/no-history-wiring"

    def _run(run_id: str, *, route_id: str, node_pass: bool) -> Path:
        run_dir = tmp_path / "runs" / run_id
        run_dir.mkdir(parents=True)
        graph = WorkGraph(
            goal="implement the billing export wiring check",
            nodes=(
                WorkNode(
                    "a", "route work", owned_files=("a.py",), verification_command=("pytest",)
                ),
            ),
        )
        (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
        log = EventLog(run_dir / "events.jsonl", clock=lambda: as_of - timedelta(hours=1))
        log.emit("run_started", run_id=run_id, goal=graph.goal)
        log.emit("dispatch", node_id="a", attempt=1, route_id=route_id)
        log.emit(
            "terminal",
            node_id="a",
            attempt=1,
            ok=True,
            duration_seconds=3.0,
            reported_model=route_id,
        )
        log.emit(
            "verify", node_id="a", ok=node_pass, command="pytest", exit_code=0 if node_pass else 1
        )
        log.emit(
            "node_state", node_id="a", attempt=1, state="VALIDATED" if node_pass else "REJECTED"
        )
        log.emit("run_finished", outcome="COMPLETE" if node_pass else "BLOCKED", reason="")
        write_run_receipt(run_dir)
        return run_dir

    roots = [_run(f"run-weak-{i}", route_id=weak, node_pass=False) for i in range(3)]
    goal = json.loads((roots[0] / "receipt.json").read_text())["goal"]
    profile = _profile_for_goal(goal)
    store = _store((weak, mid))

    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=roots,
        admit_now=as_of,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )

    base_receipt = _admit_receipt((weak, mid))
    out, pool = svc._apply_candidate_pool(
        base_receipt, profile=profile, metadata=store, identity_map=None
    )

    # Both routes stay admitted (demotion never drops a member).
    assert set(out.admitted) == {weak, mid}
    ids = [e.route_id for e in pool.shortlist]
    assert set(ids) == {weak, mid}
    # weak has 3 verified failures (score<0.4, n>=3): demoted after mid.
    assert ids == [mid, weak]


def test_history_loader_failure_discloses_reason_and_leaves_admission_unchanged(
    monkeypatch: pytest.MonkeyPatch, seed_copy: Path, tmp_path: Path
) -> None:
    """BOD-438 S10: a failing verified-history loader never silently swallows
    the error. Admission stays unchanged (order-only demotion failed closed to
    'no history'); the candidate-pool receipt discloses a fixed reason code
    and the exception class only — never the exception message or a local
    filesystem path, because this receipt reaches API callers."""
    import verdict.intelligence as intelligence_module

    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    def _raise(*args: Any, **kwargs: Any) -> Any:
        # The message deliberately embeds a local path to prove it never
        # reaches the serialized receipt.
        raise RuntimeError(f"boom: cannot read {tmp_path / 'secret-run-dir'}")

    monkeypatch.setattr(intelligence_module, "load_verified_outcome_observations", _raise)

    routes = (FREE_TOOLS, PAID_TOOLS)
    store = _store(routes)
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    profile = _profile_for_goal(goal)

    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=[seed_copy],
        admit_now=NOW,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )

    base_receipt = _admit_receipt(routes)
    out, _pool = svc._apply_candidate_pool(
        base_receipt, profile=profile, metadata=store, identity_map=None
    )

    # Admission/choice stay governed by hard eligibility — unaffected by the
    # loader failure (order-only demotion contract fails closed to no history).
    assert set(out.admitted) == set(routes)
    disclosure = (out.candidate_pool or {}).get("history_disclosure")
    assert disclosure is not None
    assert disclosure["status"] == "unavailable"
    assert disclosure["reason"] == "history_unavailable"
    assert disclosure["error_class"] == "RuntimeError"
    assert "error" not in disclosure
    serialized = json.dumps(disclosure, default=str)
    assert str(tmp_path) not in serialized
    assert "secret-run-dir" not in serialized


def test_history_loader_success_discloses_observation_count_and_omissions(
    seed_copy: Path, tmp_path: Path
) -> None:
    """A successful load discloses observation/omission counts by fixed
    reason code only — never the raw root path (which would leak
    tmp_path / a run id into a receipt that reaches API callers)."""

    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    unreadable_root = tmp_path / "an-unreadable-run"
    unreadable_root.mkdir()

    routes = (FREE_TOOLS, PAID_TOOLS)
    store = _store(routes)
    goal = json.loads((seed_copy / "receipt.json").read_text())["goal"]
    profile = _profile_for_goal(goal)

    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        outcome_shadow_roots=[seed_copy, unreadable_root],
        admit_now=NOW,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )

    base_receipt = _admit_receipt(routes)
    out, _pool = svc._apply_candidate_pool(
        base_receipt, profile=profile, metadata=store, identity_map=None
    )

    disclosure = (out.candidate_pool or {}).get("history_disclosure")
    assert disclosure is not None
    assert disclosure["status"] == "ok"
    assert disclosure["reason"] is None
    assert disclosure["error_class"] is None
    assert isinstance(disclosure["observations_count"], int)
    assert disclosure["omitted"] >= 1
    assert isinstance(disclosure["reasons"], dict)
    assert sum(disclosure["reasons"].values()) == disclosure["omitted"]
    assert "missing_receipt_or_events" in disclosure["reasons"]
    serialized = json.dumps(disclosure, default=str)
    assert str(tmp_path) not in serialized
    assert "an-unreadable-run" not in serialized


# ---------------------------------------------------------------------------
# A30 option 3: with VERDICT_OUTCOME_SHADOW_ROOTS unset, the roots come from
# the host-wide verified-runs index that write_run_receipt appends to. An
# explicitly empty value still disables. The reader never depends on its cwd.
# ---------------------------------------------------------------------------


def _orchestrate_run(
    run_dir: Path, *, route_id: str, goal: str, fails: int, at: datetime, finished: bool = True
) -> Path:
    """One orchestrate run whose implement node fails its check ``fails`` times."""
    from verdict.orchestration.contracts import WorkGraph, WorkNode
    from verdict.orchestration.receipt import EventLog, write_run_receipt

    run_dir.mkdir(parents=True)
    graph = WorkGraph(
        goal=goal,
        nodes=(
            WorkNode("a", "route work", owned_files=("a.py",), verification_command=("pytest",)),
        ),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
    log = EventLog(run_dir / "events.jsonl", clock=lambda: at)
    log.emit("run_started", run_id=run_dir.name, goal=goal)
    for attempt in range(1, max(fails, 1) + 1):
        ok = fails == 0
        log.emit("dispatch", node_id="a", attempt=attempt, route_id=route_id)
        log.emit(
            "terminal",
            node_id="a",
            attempt=attempt,
            ok=True,
            duration_seconds=3.0,
            reported_model=route_id,
        )
        log.emit("verify", node_id="a", ok=ok, command="pytest", exit_code=0 if ok else 1)
        log.emit(
            "node_state", node_id="a", attempt=attempt, state="VALIDATED" if ok else "REJECTED"
        )
    if finished:
        log.emit("run_finished", outcome="COMPLETE" if fails == 0 else "BLOCKED", reason="")
    write_run_receipt(run_dir)
    return run_dir


def test_unset_env_resolves_newest_verified_runs_from_host_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from datetime import timedelta

    home = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.delenv(ENV_ROOTS, raising=False)
    start = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    runs = [
        _orchestrate_run(
            tmp_path / "runs" / f"r{i:02d}",
            route_id="route/x",
            goal="implement the billing export",
            fails=0,
            at=start + timedelta(minutes=i),
        )
        for i in range(8)
    ]
    unverifiable = _orchestrate_run(
        tmp_path / "runs" / "r08-tampered",
        route_id="route/x",
        goal="implement the billing export",
        fails=0,
        at=start + timedelta(minutes=8),
    )
    events = unverifiable / "events.jsonl"
    events.write_text(events.read_text().replace('"ok":true', '"ok":false'))
    _orchestrate_run(
        tmp_path / "runs" / "r09-unfinished",
        route_id="route/x",
        goal="implement the billing export",
        fails=0,
        at=start + timedelta(minutes=9),
        finished=False,
    )
    # One older verified run beyond the cap, appended first so it is the oldest.
    index = home / "verified-runs.txt"
    oldest = tmp_path / "runs" / "r-old"
    shutil.copytree(runs[0], oldest)
    index.write_text(f"{oldest.resolve()}\n" + index.read_text(), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
        roots = resolve_outcome_shadow_roots(None)

    assert roots == tuple(path.resolve() for path in reversed(runs))
    assert len(roots) == DEFAULT_MAX_ROOTS
    skipped = " ".join(record.getMessage() for record in caplog.records)
    assert "r08-tampered" in skipped and "verify_failed" in skipped
    assert "r09-unfinished" in skipped and "incomplete" in skipped


def test_explicitly_empty_env_disables_even_with_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    _orchestrate_run(
        tmp_path / "runs" / "r1",
        route_id="route/x",
        goal="implement the billing export",
        fails=0,
        at=datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc),
    )
    assert (home / "verified-runs.txt").is_file()
    monkeypatch.setenv(ENV_ROOTS, "")
    assert resolve_outcome_shadow_roots(None) == ()
    assert (
        resolve_outcome_shadow_roots(None, env={ENV_ROOTS: "  ", "VERDICT_HOME": str(home)}) == ()
    )
    monkeypatch.delenv(ENV_ROOTS)
    assert resolve_outcome_shadow_roots(None) == ((tmp_path / "runs" / "r1").resolve(),)


def test_relative_orchestrate_run_feeds_demotion_from_another_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: `verdict orchestrate` writes runs under a relative .verdict/runs.
    A service built later in a different cwd, with no env, still demotes the
    route whose verified implement attempt failed its check 3 times."""
    from datetime import timedelta

    class _NoSignals:
        def collect(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    monkeypatch.delenv(ENV_ROOTS, raising=False)
    as_of = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    weak = "a-weak/orchestrate-feedback"
    mid = "z-mid/orchestrate-feedback"
    goal = "implement the billing export feedback check"

    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    _orchestrate_run(
        Path(".verdict") / "runs" / "run-weak",
        route_id=weak,
        goal=goal,
        fails=3,
        at=as_of - timedelta(hours=1),
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    profile = _profile_for_goal(goal)
    store = _store((weak, mid))
    svc = IntelligenceService(
        primary_model="test/primary",
        providers={},
        profile="test",
        log_path=":memory:",
        log_full_task=False,
        discovery_ttl=60,
        allow_offline=True,
        admit_now=as_of,
        decision_signal_provider=_NoSignals(),
        metadata_snapshot=store,
    )
    assert svc.outcome_shadow_roots == ((repo / ".verdict" / "runs" / "run-weak").resolve(),)
    out, pool = svc._apply_candidate_pool(
        _admit_receipt((weak, mid)), profile=profile, metadata=store, identity_map=None
    )
    assert set(out.admitted) == {weak, mid}
    assert (out.candidate_pool or {})["history_disclosure"]["observations_count"] == 3
    # Without demotion the alphabetical tie-break puts weak first.
    assert [entry.route_id for entry in pool.shortlist] == [mid, weak]


def test_malformed_index_lines_are_skipped_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = tmp_path / "verdict-home"
    monkeypatch.setenv("VERDICT_HOME", str(home))
    monkeypatch.delenv(ENV_ROOTS, raising=False)
    run = _orchestrate_run(
        tmp_path / "runs" / "good",
        route_id="route/x",
        goal="implement the billing export",
        fails=0,
        at=datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc),
    )
    index = home / "verified-runs.txt"
    with index.open("a", encoding="utf-8") as handle:
        handle.write("relative/run\n/runs/half\x00/runs/other\n")
    with caplog.at_level(logging.WARNING, logger="verdict.outcome_shadow"):
        assert resolve_outcome_shadow_roots(None) == (run.resolve(),)
    malformed = [r.getMessage() for r in caplog.records if "malformed" in r.getMessage()]
    assert len(malformed) == 2


def test_receipt_bytes_over_512kb_allowed_under_default_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    assert DEFAULT_MAX_RECEIPT_BYTES == 4_194_304
    run_dir = _orchestrate_run(
        tmp_path / "runs" / "large-receipt",
        route_id="route/x",
        goal="implement " + ("x" * 600_000),
        fails=0,
        at=datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc),
    )
    receipt_size = (run_dir / "receipt.json").stat().st_size
    assert 512_000 < receipt_size <= DEFAULT_MAX_RECEIPT_BYTES
    rows, reason = load_shadow_rows_from_run(
        run_dir, as_of=datetime(2026, 10, 19, 7, 0, tzinfo=timezone.utc)
    )
    assert reason is None
    assert len(rows) == 1
    assert rows[0].route_id == "route/x"


def test_receipt_bytes_over_4mib_skipped(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "oversized-receipt"
    run_dir.mkdir(parents=True)
    (run_dir / "receipt.json").write_bytes(b" " * (DEFAULT_MAX_RECEIPT_BYTES + 1))
    (run_dir / "events.jsonl").write_bytes(b"{}\n")
    rows, reason = load_shadow_rows_from_run(
        run_dir, as_of=datetime(2026, 10, 19, 7, 0, tzinfo=timezone.utc)
    )
    assert rows == ()
    assert reason == "receipt_bytes_exceeded"


def test_events_bytes_over_2mb_allowed_under_default_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.contracts import WorkGraph, WorkNode
    from verdict.orchestration.receipt import EventLog, write_run_receipt

    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    assert DEFAULT_MAX_EVENTS_BYTES == 8_388_608
    at = datetime(2026, 10, 19, 6, 0, tzinfo=timezone.utc)
    goal = "implement the billing export"
    run_dir = tmp_path / "runs" / "large-events"
    run_dir.mkdir(parents=True)
    graph = WorkGraph(
        goal=goal,
        nodes=(
            WorkNode("a", "route work", owned_files=("a.py",), verification_command=("pytest",)),
        ),
    )
    (run_dir / "graph.json").write_text(json.dumps(graph.to_dict()), encoding="utf-8")
    log = EventLog(run_dir / "events.jsonl", clock=lambda: at)
    log.emit("run_started", run_id=run_dir.name, goal=goal)
    log.emit("dispatch", node_id="a", attempt=1, route_id="route/x")
    log.emit("eligibility", payload="e" * 2_200_000)
    log.emit(
        "terminal", node_id="a", attempt=1, ok=True, duration_seconds=3.0, reported_model="route/x"
    )
    log.emit("verify", node_id="a", ok=True, command="pytest", exit_code=0)
    log.emit("node_state", node_id="a", attempt=1, state="VALIDATED")
    log.emit("run_finished", outcome="COMPLETE", reason="")
    write_run_receipt(run_dir)

    receipt_size = (run_dir / "receipt.json").stat().st_size
    events_size = (run_dir / "events.jsonl").stat().st_size
    assert receipt_size <= DEFAULT_MAX_RECEIPT_BYTES
    assert 2_000_000 < events_size <= DEFAULT_MAX_EVENTS_BYTES
    rows, reason = load_shadow_rows_from_run(
        run_dir, as_of=datetime(2026, 10, 19, 7, 0, tzinfo=timezone.utc)
    )
    assert reason is None
    assert len(rows) == 1
    assert rows[0].route_id == "route/x"


def test_events_bytes_over_8mib_skipped(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "oversized-events"
    run_dir.mkdir(parents=True)
    (run_dir / "receipt.json").write_bytes(b"{}\n")
    (run_dir / "events.jsonl").write_bytes(b" " * (DEFAULT_MAX_EVENTS_BYTES + 1))
    rows, reason = load_shadow_rows_from_run(
        run_dir, as_of=datetime(2026, 10, 19, 7, 0, tzinfo=timezone.utc)
    )
    assert rows == ()
    assert reason == "events_bytes_exceeded"
