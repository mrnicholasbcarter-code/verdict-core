"""#1591: each permitted worker attempt records the variation it is about to run with.

No network and no provider calls. The executors are spies and every log is a temporary file.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.test_dagruntime_dispatch_permits import PermitSpy, _authority, _make, _passport
from tests.test_orch_runtime import Events, Executor, make, node
from tests.test_orch_runtime import repo as repo
from verdict.orchestration.contracts import (
    NodeState,
    OrchestrationError,
    RunOutcome,
    WorkerTerminal,
    WorkGraph,
)
from verdict.orchestration.executor_opencode import OpenCodeExecutor
from verdict.orchestration.executors import MixedExecutor
from verdict.orchestration.receipt import EventLog, ExposureRefusedError, run_attempt_records
from verdict.orchestration.runtime import RuntimePolicy, node_profile_digest, runtime_policy_digest
from verdict.outcome_records import append_new_attempt_records, build_attempt_record
from verdict.variants import (
    UNKNOWN,
    VARIANT_AXES,
    UnsafeExposureError,
    build_exposure,
    canonical_digest,
)

DIGEST = "sha256:" + "a" * 64
SHA = "b" * 40
SENTINEL = "SENTINEL-do-not-record"


def _settings(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict.fromkeys(VARIANT_AXES)
    base.update(route="cc/s", capability_tier=1, context_budget_bytes=60_000, policy=DIGEST)
    return {**base, **changes}


def _build(**changes: Any) -> dict[str, Any]:
    return build_exposure(_settings(**changes), attempt=1, verdict_revision=SHA, work_base=SHA)


class LogSpy(Executor):
    """Notes which attempts the log on disk already shows when the worker is called."""

    def __init__(self, log_path: Path, behaviour: dict[tuple[str, str], str] | None = None) -> None:
        super().__init__(behaviour or {}, delay=0)
        self.log_path = log_path
        self.seen: list[list[tuple[str, int]]] = []

    async def run(
        self, prompt: str, *, route_id: str, cwd: Path, timeout_seconds: float
    ) -> WorkerTerminal:
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines()]
        self.seen.append(
            [(r["node_id"], r["data"]["attempt"]) for r in rows if r["type"] == "exposure"]
        )
        return await super().run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )


def _logged(rt: Any, tmp: Path) -> Events:
    events = Events(tmp / "events.jsonl")
    rt.events = events
    return events


def test_event_log_instances_serialize_all_appends(tmp_path: Path) -> None:
    import threading

    path = tmp_path / "events.jsonl"
    left = EventLog(path)
    right = EventLog(path)
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def append(log: EventLog, event_type: str) -> None:
        try:
            barrier.wait(timeout=10)
            for index in range(20):
                log.emit(
                    event_type,
                    f"n-{index}" if event_type == "dispatch" else f"x-{index}",
                    attempt=index + 1,
                )
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=append, args=(left, "dispatch")),
        threading.Thread(target=append, args=(right, "exposure")),
    ]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)

    assert errors == []
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 40
    assert [row["seq"] for row in rows] == list(range(1, 41))


# ---------------------------------------------------------------- the dispatch boundary


async def test_exposure_is_on_disk_before_the_worker_is_called(repo: Path, tmp_path: Path) -> None:
    ex = LogSpy(tmp_path / "events.jsonl")
    rt, _, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"])
    events = _logged(rt, tmp_path)
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert ex.seen == [[("a", 1)]]
    (exposure,) = events.of("exposure", "a")
    assert exposure["variant_set"]["route"] == "cc/s"
    assert exposure["work_base"] == events.of("dispatch", "a")[0]["base"]
    assert exposure["experiment_id"] is None and exposure["arm"] is None


async def test_rerouted_attempts_each_have_their_own_variant(repo: Path, tmp_path: Path) -> None:
    ex = LogSpy(tmp_path / "events.jsonl", {("a", "cc/s"): "quota"})
    rt, _, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s", "cx/g"])
    events = _logged(rt, tmp_path)
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    first, second = events.of("exposure", "a")
    assert (first["attempt"], first["variant_set"]["route"]) == (1, "cc/s")
    assert (second["attempt"], second["variant_set"]["route"]) == (2, "cx/g")
    assert first["variant_digest"] != second["variant_digest"]


async def test_a_denied_permit_records_no_exposure(repo: Path) -> None:
    from tests.test_dagruntime_dispatch_permits import _cache, _scope

    ex = PermitSpy()
    rt, events = _make(repo, ex, ["cc/s"], _authority({"cc/s": _passport("cc/s")}))
    bind = rt._bind_proof

    def bind_then_revoke(work_node: Any, route_id: str) -> Any:
        bound = bind(work_node, route_id)
        _cache().record_revocation(
            _scope(route_id),
            route_id=route_id,
            event_id="revoked",
            source_revision=None,
            observed_at=rt.now(),
        )
        return bound

    rt._bind_proof = bind_then_revoke  # type: ignore[method-assign]
    await rt.run()
    assert ex.calls == []
    assert events.of("failure", "a")[0]["category"] == "permit_denied"
    assert events.of("exposure") == []


async def test_input_that_does_not_fit_records_no_exposure(repo: Path) -> None:
    ex = Executor({}, delay=0)
    rt, events, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"])
    rt.prompt_for = lambda n, cwd: "x" * 200_000
    await rt.run()
    assert ex.calls == []
    assert events.of("failure", "a")[0]["category"] == "context_input_rejected"
    assert events.of("exposure") == []


async def test_an_attempt_already_exposed_is_not_sent(repo: Path, tmp_path: Path) -> None:
    ex = Executor({}, delay=0)
    rt, _, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s", "cx/g"])
    EventLog(tmp_path / "events.jsonl").emit("exposure", "a", attempt=1)
    events = _logged(rt, tmp_path)
    result = await rt.run()
    assert ex.calls == []
    assert result.nodes["a"].state is NodeState.BLOCKED
    assert events.of("failure", "a")[0]["category"] == "exposure_refused"
    assert len([e for e in EventLog(tmp_path / "events.jsonl").read() if e.type == "exposure"]) == 1


async def test_a_resumed_run_exposes_its_next_attempt(repo: Path, tmp_path: Path) -> None:
    """A controller that died after the exposure leaves it unmatched and moves on."""
    from verdict.orchestration.run import prior_attempts

    before = EventLog(tmp_path / "events.jsonl")
    before.emit("dispatch", "a", attempt=1)
    before.emit("exposure", "a", attempt=1)
    ex = LogSpy(tmp_path / "events.jsonl")
    rt, _, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"])
    _logged(rt, tmp_path)
    rt.nodes["a"].attempt = prior_attempts(tmp_path)["a"]
    result = await rt.run()
    assert result.outcome is RunOutcome.COMPLETE, result.reason
    assert ex.seen == [[("a", 1), ("a", 2)]]


async def test_the_running_revision_is_read_once_per_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never between a permit and its send, where slow git calls would delay the worker."""
    from verdict.orchestration import runtime

    reads: list[int] = []
    rt, events, _ = make(
        repo, WorkGraph("g", (node("a"), node("b"))), Executor({}, delay=0), ["cc/s"]
    )

    def revision() -> str:
        reads.append(len(events.of("dispatch")))
        return SHA

    monkeypatch.setattr(runtime, "_running_revision", revision)
    await rt.run()
    assert reads == [0]
    assert [e["verdict_version"] for e in events.of("exposure")] == [SHA, SHA]


async def test_final_preflight_refusal_never_exposes_or_sends(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration import model_preflight

    ex = Executor({}, delay=0)
    rt, events, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"])
    released: list[str] = []
    monkeypatch.setattr(
        ex, "release_origin_pin", lambda node_id, **kw: released.append(node_id), raising=False
    )
    monkeypatch.setattr(model_preflight, "contract_already_qualified", lambda *args: False)
    result = await rt.run()
    assert ex.calls == []
    assert events.of("exposure") == []
    assert result.nodes["a"].state is NodeState.BLOCKED
    assert "exposure_refused:" in result.nodes["a"].reason
    assert released == ["a"]
    assert rt.nodes["a"].dispatched_attempt == 0
    assert sum(row.get("category") == "exposure_refused" for row in events.of("failure")) == 1


async def test_an_unsafe_setting_stops_the_attempt_without_repeating_it(repo: Path) -> None:
    ex = Executor({}, delay=0)
    ex.pinned_version = f"{SENTINEL} with spaces"  # type: ignore[attr-defined]
    rt, events, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"])
    result = await rt.run()
    assert ex.calls == []
    assert result.nodes["a"].state is NodeState.BLOCKED
    assert events.of("exposure") == []
    assert SENTINEL not in json.dumps(events.rows, default=str)


@pytest.mark.parametrize("when", ["before_write", "after_write"])
async def test_a_failed_or_uncertain_append_never_sends(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """``after_write``: the line may be on disk, so it is neither trusted nor written again."""
    ex = Executor({}, delay=0)
    rt, _, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s", "cx/g"])
    events = _logged(rt, tmp_path)
    assert events.log is not None
    emit = events.log.emit
    fsync = os.fsync
    appends = 0

    def failing_fsync(fd: int) -> None:
        raise OSError("disk says no")

    def emit_or_fail(type: str, /, node_id: str = "", **data: Any) -> Any:
        nonlocal appends
        if type != "exposure":
            return emit(type, node_id, **data)
        appends += 1
        if when == "before_write":
            raise OSError("disk says no")
        monkeypatch.setattr(os, "fsync", failing_fsync)
        try:
            return emit(type, node_id, **data)
        finally:
            monkeypatch.setattr(os, "fsync", fsync)

    monkeypatch.setattr(events.log, "emit", emit_or_fail)
    try:
        result = await rt.run()
    except (OSError, OrchestrationError):
        pass
    else:
        assert result.outcome is not RunOutcome.COMPLETE
    assert ex.calls == []
    assert appends == 1
    written = [
        line
        for line in (tmp_path / "events.jsonl").read_text().splitlines()
        if json.loads(line)["type"] == "exposure"
    ]
    assert len(written) == (0 if when == "before_write" else 1)


def test_two_writers_commit_one_exposure(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    EventLog(path).emit("dispatch", "a", attempt=1)
    one, two = EventLog(path), EventLog(path)
    one.emit("exposure", "a", attempt=1)
    with pytest.raises(ExposureRefusedError):
        two.emit("exposure", "a", attempt=1)
    with pytest.raises(ExposureRefusedError):
        one.emit("exposure", "a", attempt=1)
    # A refusal writes nothing and leaves the log usable: another attempt still records.
    one.emit("exposure", "a", attempt=2)
    one.emit("exposure", "b", attempt=1)
    kept = [(e.node_id, e.data["attempt"]) for e in EventLog(path).read() if e.type == "exposure"]
    assert kept == [("a", 1), ("a", 2), ("b", 1)]


# ---------------------------------------------------------------- identity and privacy


def test_variant_digest_is_pinned_and_ignores_key_order() -> None:
    value = {"b": {"z": 1, "é": "ü"}, "a": [2, 1]}
    text = '{"a":[2,1],"b":{"z":1,"é":"ü"}}'
    assert canonical_digest(value) == "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    assert canonical_digest({"a": [2, 1], "b": {"é": "ü", "z": 1}}) == canonical_digest(value)
    built = _build()
    assert built["variant_digest"] == canonical_digest(built["variant_set"])


def test_only_the_variation_changes_the_digest() -> None:
    first = _build()
    retry = build_exposure(_settings(), attempt=2, verdict_revision=None, work_base=None)
    assert retry["variant_digest"] == first["variant_digest"]
    assert _build(policy="sha256:" + "c" * 64)["variant_digest"] != first["variant_digest"]
    assert _build(route="cx/g")["variant_digest"] != first["variant_digest"]


def test_each_revision_is_unknown_on_its_own() -> None:
    no_verdict = build_exposure(_settings(), attempt=1, verdict_revision=None, work_base=SHA)
    assert (no_verdict["verdict_version"], no_verdict["work_base"]) == (UNKNOWN, SHA)
    no_base = build_exposure(_settings(), attempt=1, verdict_revision=SHA, work_base="main")
    assert (no_base["verdict_version"], no_base["work_base"]) == (SHA, UNKNOWN)


def test_a_missing_setting_is_unknown_and_an_unsafe_one_is_refused() -> None:
    assert _build(prompt=None)["variant_set"]["prompt"] == UNKNOWN
    unsafe: list[dict[str, Any]] = [
        {"prompt": SENTINEL},
        {"route": f"cc/s {SENTINEL}"},
        {"capability_tier": SENTINEL},
        {"capability_tier": True},
        {"extra": SENTINEL},
    ]
    for change in unsafe:
        with pytest.raises(UnsafeExposureError) as caught:
            _build(**change)
        assert SENTINEL not in str(caught.value)


def test_every_runtime_policy_field_changes_the_policy_identity() -> None:
    from dataclasses import fields, replace

    base = RuntimePolicy()
    seen = {runtime_policy_digest(base)}
    for item in fields(base):
        value = getattr(base, item.name)
        changed: Any = (
            frozenset()
            if isinstance(value, frozenset)
            else (not value if isinstance(value, bool) else value + 1)
        )
        seen.add(runtime_policy_digest(replace(base, **{item.name: changed})))
    assert len(seen) == len(fields(base)) + 1


async def test_nothing_sensitive_reaches_the_exposure(repo: Path) -> None:
    (repo / "pyproject.toml").write_text(f'[project]\nname = "{SENTINEL}"\n[tool.ruff]\n')
    ex = Executor({}, delay=0)
    rt, events, _ = make(repo, WorkGraph("g", (node("a"),)), ex, ["cc/s"], run_repo_gates=True)
    rt.prompt_for = lambda n, cwd: f"{n.node_id}: {SENTINEL}"
    await rt.run()
    (exposure,) = events.of("exposure")
    assert SENTINEL not in json.dumps(exposure)
    assert "grep" not in json.dumps(exposure)  # the verification command is a digest
    assert set(exposure["variant_set"]) == VARIANT_AXES
    assert exposure["variant_set"]["prompt"] == UNKNOWN  # a plain callback declares none


def test_the_standard_prompt_declares_its_builder_not_its_text(repo: Path) -> None:
    from verdict.orchestration.planner import hydrate_node_prompt
    from verdict.orchestration.worker_context import WorkerPrompt

    prompts = [
        hydrate_node_prompt(node(n), repo=repo, goal=f"goal {n}", structured=True) for n in "ab"
    ]
    assert all(isinstance(p, WorkerPrompt) for p in prompts)
    first, second = prompts
    assert first.text != second.text  # type: ignore[union-attr]
    assert first.prompt_id == second.prompt_id  # type: ignore[union-attr]
    assert str(first.prompt_id).startswith("sha256:")  # type: ignore[union-attr]


async def test_a_mapped_node_records_its_own_executor(repo: Path) -> None:
    class Other(Executor):
        pinned_version = "1.2.3"

    mixed = MixedExecutor({"a": Other({}, delay=0)}, Executor({}, delay=0))
    mixed.preflight_test_double = True  # type: ignore[attr-defined]
    rt, events, _ = make(repo, WorkGraph("g", (node("a"), node("b"))), mixed, ["cc/s"])  # type: ignore[arg-type]
    await rt.run()
    seen = {
        e["node_id"]: (e["variant_set"]["executor"], e["variant_set"]["executor_version"])
        for e in events.of("exposure")
    }
    assert seen == {"a": ("Other", "1.2.3"), "b": ("Executor", UNKNOWN)}
    assert OpenCodeExecutor.pinned_version == "2.4.4"


# ---------------------------------------------------------------- lineage


def _run_dir(tmp_path: Path, exposures: list[tuple[str, int, str]]) -> tuple[Path, dict[str, Any]]:
    """Two attempts of node ``a``: the first failed, the second was checked."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "graph.json").write_text(json.dumps(WorkGraph("g", (node("a"),)).to_dict()))
    log = EventLog(run_dir / "events.jsonl")
    for number, ok in ((1, False), (2, True)):
        log.emit("dispatch", "a", attempt=number, route_id="cc/s")
        for nid, attempt, route in exposures:
            if attempt == number:
                log.emit("exposure", nid, **{**_build(route=route), "attempt": attempt})
        log.emit("terminal", "a", attempt=number, ok=ok)
    log.emit("verify", "a", ok=True, command="pytest")
    receipt = {
        "run_id": "run",
        "events_digest": "sha256:e",
        "nodes": [
            {
                "node_id": "a",
                "kind": "implement",
                "attempts": [
                    {"attempt": 1, "route_id": "cc/s", "outcome": "failure"},
                    {"attempt": 2, "route_id": "cx/g", "outcome": "success"},
                ],
            }
        ],
    }
    return run_dir, receipt


def test_rows_carry_the_exposure_of_their_own_attempt(tmp_path: Path) -> None:
    run_dir, receipt = _run_dir(tmp_path, [("a", 1, "cc/s"), ("a", 2, "cx/g")])
    rows = [r.to_dict() for r in run_attempt_records(run_dir, receipt)]
    assert [(r["attempt_id"], r["record_kind"], r["variant_set"]["route"]) for r in rows] == [
        ("1", "terminal", "cc/s"),
        ("2", "terminal", "cx/g"),
        ("2", "checker_result", "cx/g"),
    ]
    assert {r["profile_digest"] for r in rows} == {node_profile_digest(node("a"))}
    assert {r["work_base"] for r in rows} == {SHA}
    assert all(r["experiment_id"] is None and r["arm"] is None for r in rows)


def test_a_missing_exposure_is_not_borrowed_from_a_neighbour(tmp_path: Path) -> None:
    run_dir, receipt = _run_dir(tmp_path, [("a", 1, "cc/s"), ("b", 2, "cx/g")])
    first, *second = [r.to_dict() for r in run_attempt_records(run_dir, receipt)]
    assert "variant_set" in first
    assert len(second) == 2
    assert all("variant_set" not in r and "variant_digest" not in r for r in second)


def test_an_exposure_without_a_result_creates_no_row(tmp_path: Path) -> None:
    run_dir, receipt = _run_dir(tmp_path, [("a", 1, "cc/s")])
    EventLog(run_dir / "events.jsonl").emit("exposure", "a", **{**_build(), "attempt": 3})
    assert {r.attempt_id for r in run_attempt_records(run_dir, receipt)} == {"1", "2"}


def test_a_run_without_a_plan_keeps_the_profile_missing(tmp_path: Path) -> None:
    run_dir, receipt = _run_dir(tmp_path, [("a", 1, "cc/s")])
    (run_dir / "graph.json").unlink()
    assert {r.profile_digest for r in run_attempt_records(run_dir, receipt)} == {None}


def test_older_rows_are_neither_changed_nor_repeated(tmp_path: Path) -> None:
    run_dir, receipt = _run_dir(tmp_path, [("a", 1, "cc/s"), ("a", 2, "cx/g")])
    old = build_attempt_record(
        task_kind="implement",
        harness="verdict-orchestrate",
        model="cc/s",
        outcome="failed",
        failure_class="other",
        source="verdict.orchestration.receipt",
        run_id="run",
        node_id="a",
        attempt_id="1",
        record_kind="terminal",
        ts="2026-01-01T00:00:00Z",
    )
    assert not {"variant_set", "variant_digest", "work_base", "arm"} & set(old.to_dict())
    append_new_attempt_records([old], store_dir=tmp_path)
    ledger = tmp_path / "outcome-attempts.jsonl"
    before = ledger.read_text()
    assert (
        append_new_attempt_records(run_attempt_records(run_dir, receipt), store_dir=tmp_path) == 2
    )
    assert ledger.read_text().startswith(before)


def test_the_same_attempt_in_another_run_is_not_joined(tmp_path: Path) -> None:
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    exposed, receipt = _run_dir(tmp_path / "x", [("a", 1, "cc/s")])
    bare, _ = _run_dir(tmp_path / "y", [])
    assert run_attempt_records(exposed, receipt)[0].variant_digest is not None
    assert run_attempt_records(bare, receipt)[0].variant_digest is None
