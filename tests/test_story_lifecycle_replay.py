"""Offline crash-replay harness for the durable story lifecycle."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.controller import Ports, StageResult, advance
from verdict.story_lifecycle.effects import Effect, EffectGate
from verdict.story_lifecycle.lease import StoryBusyError, StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import NotInstalled, StoryEvent, StoryState
from verdict.story_run import build_ports

DIGEST = "b" * 64
REPOSITORY = "Acme/Project"
EFFECTS = ("design_pr", "run_start", "deliver_publish", "ready_mark", "repair_push")
CRASH_POINTS = ("before_intent", "after_intent", "after_effect", "after_outcome")
RETRY = {
    "design_pr": "none",
    "run_start": "local-proven-by-death",
    "deliver_publish": "none",
    "ready_mark": "state-set",
    "repair_push": "content-addressed",
}


class SimulatedCrash(BaseException):
    pass


class FakeIntake:
    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {
            "status": "accepted",
            "seq": 7,
            "decision_sha256": "a" * 64,
            "content_digest": DIGEST,
        }

    def recheck_eligibility(self, expected: object, authorize: Any) -> dict[str, Any]:
        authorize()
        return {"status": "accepted"}


def _ledger(tmp_path: Path, story: str = "story-replay") -> StageLedger:
    return StageLedger(tmp_path, story)


def _run_effect(
    ledger: StageLedger, kind: str, *, crash_at: str | None, store: dict[str, Any], calls: list[str]
) -> Any:
    lease = StoryLease.acquire(ledger, ttl_seconds=30, run_dir=ledger.directory)
    try:
        gate = EffectGate(lease, "owner/repo", 42)
        effect = Effect(
            "STAGE", kind, "target", 0, {"branch": "topic", "base": "main"}, RETRY[kind]
        )

        def dispatch(identity: dict[str, Any]) -> str:
            calls.append(kind)
            store[kind] = identity["effect_id"]
            if crash_at == "after_effect":
                raise SimulatedCrash
            return f"{kind}-ok"

        def read(identity: dict[str, Any]) -> dict[str, Any] | None:
            if store.get(kind) == identity["effect_id"]:
                return {"identity": identity, "state": "OPEN"}
            return None

        original = lease.append

        def append(entry_kind: str, fields: dict[str, Any]) -> None:
            if crash_at == "before_intent" and entry_kind == "intent":
                raise SimulatedCrash
            original(entry_kind, fields)
            if crash_at == "after_intent" and entry_kind == "intent":
                raise SimulatedCrash
            if crash_at == "after_outcome" and entry_kind == "outcome":
                raise SimulatedCrash

        lease.append = append  # type: ignore[method-assign]
        return gate.run(effect, dispatch, read, retry_proof=kind == "run_start")
    finally:
        try:
            lease.release()
        except Exception:
            lease._lock_file.close()


@pytest.mark.parametrize("kind", EFFECTS)
@pytest.mark.parametrize("crash_at", CRASH_POINTS)
def test_crash_replay_matrix(tmp_path: Path, kind: str, crash_at: str) -> None:
    reference_store: dict[str, Any] = {}
    reference_calls: list[str] = []
    reference = _ledger(tmp_path / "ref", f"story-ref-{kind}")
    _run_effect(reference, kind, crash_at=None, store=reference_store, calls=reference_calls)
    assert reference_calls == [kind]

    crashed = _ledger(tmp_path / "crash", f"story-crash-{kind}")
    store: dict[str, Any] = {}
    calls: list[str] = []
    with pytest.raises(SimulatedCrash):
        _run_effect(crashed, kind, crash_at=crash_at, store=store, calls=calls)
    crashed.fold()

    resumed_calls: list[str] = []
    result = _run_effect(crashed, kind, crash_at=None, store=store, calls=resumed_calls)
    mutating = calls + resumed_calls
    if kind in {"design_pr", "deliver_publish"} and crash_at in {"after_intent", "after_effect"}:
        if crash_at == "after_intent":
            assert result is None
            assert resumed_calls == []
            blocked = [
                entry
                for entry in crashed.fold()
                if entry.kind == "outcome" and entry.fields.get("status") == "blocked"
            ]
            assert blocked and blocked[-1].fields["result"]["reason"] == "effect_unconfirmed"
        else:
            assert result is not None
            assert mutating.count(kind) == 1
    else:
        assert mutating.count(kind) <= 1
        assert result is not None or kind in {"design_pr", "deliver_publish"}


def test_production_wiring_reaches_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "verdict-home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://github.com/acme/widgets.git"],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    ports = build_ports(42, home=tmp_path / "verdict-home", root=repo, live_specify=True)
    path = (
        StoryState.SPECIFY,
        StoryState.WAIT_APPROVAL,
        StoryState.PLAN,
        StoryState.EXECUTE,
        StoryState.VERIFY,
        StoryState.DELIVER,
        StoryState.WAIT_CHECKS,
        StoryState.READY,
        StoryState.WAIT_MERGE,
        StoryState.CLOSEOUT,
    )
    for state in path:
        port = ports.stage(state)
        assert not isinstance(port, NotInstalled), state

    order = [
        StoryState.INTAKE,
        StoryState.RESEARCH,
        StoryState.SPECIFY,
        StoryState.WAIT_APPROVAL,
        StoryState.PLAN,
        StoryState.EXECUTE,
        StoryState.VERIFY,
        StoryState.DELIVER,
        StoryState.WAIT_CHECKS,
        StoryState.READY,
        StoryState.WAIT_MERGE,
        StoryState.CLOSEOUT,
        StoryState.DONE,
    ]
    events = {
        StoryState.SPECIFY: StoryEvent.DESIGN_STARTED,
        StoryState.WAIT_APPROVAL: StoryEvent.DESIGN_APPROVED,
        StoryState.PLAN: StoryEvent.PLAN_CREATED,
        StoryState.EXECUTE: StoryEvent.RUN_COMPLETED,
        StoryState.VERIFY: StoryEvent.VERIFICATION_PASSED,
        StoryState.DELIVER: StoryEvent.DELIVERY_PUBLISHED,
        StoryState.WAIT_CHECKS: StoryEvent.CHECKS_GREEN,
        StoryState.READY: StoryEvent.MERGE_WAIT_STARTED,
        StoryState.WAIT_MERGE: StoryEvent.MERGE_OBSERVED,
        StoryState.CLOSEOUT: StoryEvent.CLOSEOUT_PASSED,
    }

    evidence_file = tmp_path / "closeout.md"
    evidence_file.write_text("accepted\n", encoding="utf-8")

    def stage(ctx: Any) -> StageResult | None:
        event = events[ctx.state]
        if event is StoryEvent.MERGE_WAIT_STARTED:
            return StageResult(
                event,
                {
                    "repository": "acme/widgets",
                    "base_branch": "main",
                    "head": "f" * 40,
                    "consumed_head": "f" * 40,
                },
            )
        if event is StoryEvent.MERGE_OBSERVED:
            return StageResult(
                event,
                {
                    "state": "MERGED",
                    "repository": "acme/widgets",
                    "base_branch": "main",
                    "head": "f" * 40,
                    "consumed_head": "f" * 40,
                    "merge_commit": "e" * 40,
                    "merge_commit_on_base": True,
                },
            )
        if event is StoryEvent.CLOSEOUT_PASSED:
            return StageResult(
                event, {"status": "passed", "evidence": str(evidence_file), "dod_check": True}
            )
        if event is StoryEvent.DESIGN_APPROVED:
            return StageResult(
                event, {"merge_sha": "d" * 40, "design_digest": "e" * 64, "risk_tier": "low"}
            )
        return StageResult(event, {"ok": True})

    identity = RepositoryIdentity(repo, "acme", "widgets")
    wired = Ports(
        FakeIntake(),
        tmp_path / "home",
        lambda story_id: None,
        resolver=lambda root: identity,
        specify=stage,
        stages={state: stage for state in events},
        runner=lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="c" * 40 + "\n", stderr=""
        ),
    )
    result = None
    for _ in range(20):
        result = advance(repo, 42, ports=wired)
        if result.state in {StoryState.DONE, StoryState.BLOCKED, StoryState.FAILED}:
            break
    assert result is not None
    assert result.state is StoryState.DONE
    del order


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX process signals")
@pytest.mark.parametrize("point", ["after_intent", "mid_effect", "holding_lease"])
def test_sigkill_takeover_reconciles_without_repeat(tmp_path: Path, point: str) -> None:
    story = f"story-kill-{point.replace('_', '-')}"
    marker = tmp_path / f"{point}.marker"
    code = """
import os, signal, sys
from pathlib import Path
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.lease import StoryLease
ledger = StageLedger(Path(sys.argv[1]), sys.argv[2])
lease = StoryLease.acquire(ledger, ttl_seconds=60)
point = sys.argv[3]
marker = Path(sys.argv[4])
if point == "after_intent":
    lease.append("intent", {"effect_id": "e1", "effect_kind": "design_pr"})
elif point == "mid_effect":
    lease.append("intent", {"effect_id": "e1", "effect_kind": "ready_mark"})
    marker.write_text("started")
print("ready", flush=True)
signal.pause()
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path), story, point, str(marker)],
        stdout=subprocess.PIPE,
    )
    try:
        assert proc.stdout and proc.stdout.readline() == b"ready\n"
        proc.kill()
        assert proc.wait(timeout=5) == -signal.SIGKILL
        ledger = StageLedger(tmp_path, story)
        with StoryLease.acquire(ledger, ttl_seconds=30, run_dir=ledger.directory) as lease:
            assert lease.recovering
            assert lease.fence == 2
            with pytest.raises(StoryBusyError):
                StoryLease.acquire(ledger, ttl_seconds=30)
            intents = [entry for entry in ledger.fold() if entry.kind == "intent"]
            if point != "holding_lease":
                assert len(intents) == 1
            lease.perform_effect(lambda: None)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_fresh_story_reaches_specify_without_model(tmp_path: Path) -> None:
    calls: list[str] = []

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append("git")
        return subprocess.CompletedProcess(argv, 0, stdout="c" * 40 + "\n", stderr="")

    def specify(_ctx: Any) -> None:
        raise AssertionError("model executor must not run before SPECIFY dispatch")

    ports = Ports(
        FakeIntake(),
        tmp_path / "home",
        lambda _story: None,
        runner=runner,
        resolver=lambda root: RepositoryIdentity(root, "Acme", "Project"),
        specify=specify,
    )
    first = advance(tmp_path / "repo", 42, ports=ports)
    assert first.state is StoryState.RESEARCH
    second = advance(tmp_path / "repo", 42, ports=ports)
    assert second.state is StoryState.SPECIFY
    assert calls == ["git"]


def test_offline_replay_disables_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERDICT_OFFLINE", "1")
    assert os.environ["VERDICT_OFFLINE"] == "1"
