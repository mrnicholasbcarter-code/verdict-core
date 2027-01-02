"""The SelfBuildProof completion gate: what may and may not count as a finished run."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from tests.test_deliver_gate import _make_run
from tests.test_self_build_proof import _issue, _ports, _receipt, _runner
from verdict import repository_identity
from verdict.commands import self_build_proof as cli
from verdict.orchestration import self_build_proof as proof
from verdict.orchestration.deliver_service import DeliveryRecord, write_delivery_record
from verdict.orchestration.self_build_proof import (
    ProofPorts,
    SelfBuildProofError,
    _closeout_passed,
    load_story_evidence,
)
from verdict.story_lifecycle.closeout_stage import merge_accepted_for
from verdict.story_lifecycle.ledger import StageEntry, StageLedger

PR = "https://github.com/acme/widgets/pull/123"
OTHER_PR = "https://github.com/acme/widgets/pull/124"
REPOSITORY = "acme/widgets"
HEAD = "a" * 40
MERGED = {"head": HEAD, "merge_commit": "b" * 40}


def _wait(pr_url: str = PR, head: str = HEAD) -> dict[str, Any]:
    return {"event": "merge_wait_started", "evidence": {"pr_url": pr_url, "head": head}}


def _accept(merge: dict[str, Any] = MERGED) -> dict[str, Any]:
    return {"event": "merge_observed", "merge": merge}


def _entries(*rows: tuple[str, dict[str, Any]]) -> list[StageEntry]:
    return [StageEntry(seq, "", 1, kind, fields, "") for seq, (kind, fields) in enumerate(rows, 1)]


def _history(
    *,
    wait: dict[str, Any] | None = None,
    observed: dict[str, Any] | None = None,
    accept: dict[str, Any] | None = None,
) -> list[StageEntry]:
    return _entries(
        ("transition", wait or _wait()),
        ("merge_observed", observed or {**MERGED, "pr_url": PR}),
        ("transition", accept or _accept()),
    )


LEGACY = {**MERGED, "repository": "Acme/Widgets", "pr_number": 123}


@pytest.mark.parametrize("observed", [{**MERGED, "pr_url": PR}, LEGACY])
def test_merge_accepted_for_the_named_pull_request(observed: dict[str, Any]) -> None:
    assert merge_accepted_for(PR, _history(observed=observed), REPOSITORY) is True


@pytest.mark.parametrize(
    "entries",
    [
        [],
        _entries(("merge_observed", {**MERGED, "pr_url": PR}), ("transition", _accept())),
        _entries(("transition", _wait()), ("transition", _accept())),
        _entries(("transition", _wait()), ("merge_observed", {**MERGED, "pr_url": PR})),
        _history(wait=_wait(pr_url=OTHER_PR)),
        _history(wait=_wait(head="c" * 40)),
        _history(wait={"event": "merge_wait_started"}),
        _history(observed={**MERGED, "pr_url": OTHER_PR}),
        _history(observed={**MERGED, "merge_commit": "c" * 40, "pr_url": PR}),
        _history(accept=_accept({"head": HEAD})),
        _history(accept=_accept({"merge_commit": "b" * 40})),
        _history(accept={"event": "merge_observed"}),
        _history(observed={**LEGACY, "pr_number": 124}),
        _history(observed={**LEGACY, "repository": "acme/other"}),
        [*_history(), *_entries(("transition", _wait(pr_url=OTHER_PR)))],
    ],
    ids=[
        "empty",
        "no-wait",
        "no-observation",
        "no-acceptance",
        "waited-on-other-pr",
        "waited-on-other-head",
        "wait-without-evidence",
        "observed-other-pr",
        "observed-other-commit",
        "accepted-without-commit",
        "accepted-without-head",
        "accepted-without-merge",
        "legacy-other-number",
        "legacy-other-repository",
        "newer-wait-supersedes",
    ],
)
def test_merge_accepted_for_refuses(entries: list[StageEntry]) -> None:
    assert merge_accepted_for(PR, entries, REPOSITORY) is False


def _closeout(dod: Path, **change: Any) -> dict[str, Any]:
    evidence = {"status": "passed", "dod_check": True, "evidence": str(dod)}
    evidence.update(change.pop("evidence", {}))
    return {
        "event": "closeout_passed",
        "from": "CLOSEOUT",
        "to": "DONE",
        "evidence": evidence,
        **change,
    }


def _closeout_run(tmp_path: Path, last: dict[str, Any], *, merged: bool = True) -> Path:
    run_dir = tmp_path / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    ledger = StageLedger(tmp_path / "lifecycle", "run-1")
    if merged:
        ledger.append("transition", _wait(), fence=1)
        ledger.append("merge_observed", {**MERGED, "pr_url": PR}, fence=1)
        ledger.append("transition", _accept(), fence=1)
    ledger.append("transition", last, fence=1)
    return run_dir


def test_closeout_passed_binds_the_delivered_pull_request(tmp_path: Path) -> None:
    dod = tmp_path / "dod.json"
    dod.write_text('{"pr": 123}')
    run_dir = _closeout_run(tmp_path, _closeout(dod))
    assert _closeout_passed(run_dir, REPOSITORY, PR) is True
    assert _closeout_passed(run_dir, REPOSITORY, OTHER_PR) is False
    assert _closeout_passed(run_dir, "acme/other", PR) is False


@pytest.mark.parametrize(
    "change",
    [
        {"event": "block"},
        {"from": "VERIFY"},
        {"to": "CLOSEOUT"},
        {"evidence": {"status": "awaiting_proof"}},
        {"evidence": {"dod_check": "true"}},
        {"evidence": {"evidence": None}},
    ],
)
def test_closeout_passed_refuses_other_transitions(tmp_path: Path, change: dict[str, Any]) -> None:
    dod = tmp_path / "dod.json"
    dod.write_text('{"pr": 123}')
    run_dir = _closeout_run(tmp_path, _closeout(dod, **change))
    assert _closeout_passed(run_dir, REPOSITORY, PR) is False


@pytest.mark.parametrize(
    "content", ['{"pr": 124}', '{"pr": "123"}', '{"pr": 123.0}', '{"pr": true}', "{}", "[123]"]
)
def test_closeout_passed_refuses_dod_for_another_pr(tmp_path: Path, content: str) -> None:
    dod = tmp_path / "dod.json"
    dod.write_text(content)
    run_dir = _closeout_run(tmp_path, _closeout(dod))
    assert _closeout_passed(run_dir, REPOSITORY, PR) is False


def test_closeout_passed_needs_an_accepted_merge(tmp_path: Path) -> None:
    dod = tmp_path / "dod.json"
    dod.write_text('{"pr": 123}')
    run_dir = _closeout_run(tmp_path, _closeout(dod), merged=False)
    assert _closeout_passed(run_dir, REPOSITORY, PR) is False


def _real_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A delivered run with a receipt written by the production writer."""
    identity = repository_identity.RepositoryIdentity(tmp_path, "acme", "widgets")
    monkeypatch.setattr(repository_identity, "resolve_repository", lambda root: identity)
    home = tmp_path / "home"
    run_dir = _make_run(home / "repos" / identity.key)
    write_delivery_record(
        run_dir,
        DeliveryRecord(
            run_id=run_dir.name,
            issue_number=10,
            pr_url=PR,
            branch="fix",
            base_branch="main",
            integration_commit=HEAD,
            receipt_digest="",
            events_digest="",
            delivered_at="2026-12-01T01:00:00Z",
            created=True,
            ready=True,
        ),
    )
    return home, run_dir


def _digest_mismatch(run_dir: Path) -> None:
    events = run_dir / "events.jsonl"
    original = events.read_bytes()
    edited = original.replace(b"add feature x", b"add feature y")
    assert edited != original
    events.write_bytes(edited)


def _missing_events(run_dir: Path) -> None:
    (run_dir / "events.jsonl").unlink()


def _schema_mismatch(run_dir: Path) -> None:
    path = run_dir / "receipt.json"
    receipt = json.loads(path.read_text())
    receipt["schema"] = "verdict.run-receipt/v0"
    path.write_text(json.dumps(receipt))


def _snapshot(run_dir: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in run_dir.iterdir() if p.is_file()}


@pytest.mark.parametrize("damage", [_digest_mismatch, _missing_events, _schema_mismatch])
def test_damaged_receipt_evidence_is_refused_without_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: Any
) -> None:
    home, run_dir = _real_run(tmp_path, monkeypatch)
    intact = load_story_evidence(run_dir.name, home=home, root=tmp_path)
    assert intact["receipt_verified"] is True

    damage(run_dir)
    before = _snapshot(run_dir)
    evidence = load_story_evidence(run_dir.name, home=home, root=tmp_path)
    assert evidence["receipt_verified"] is False
    assert "receipt" not in evidence
    assert _snapshot(run_dir) == before

    ports = _ports()
    ports.story_run = lambda number: {
        "ok": True,
        "state": "done",
        "story_id": run_dir.name,
        **evidence,
        # Even with closeout satisfied, the receipt alone must hold the run back.
        "closeout_issue": number,
    }
    with pytest.raises(SelfBuildProofError):
        _runner(tmp_path / "out", ports=ports).run_proof(10)
    report = json.loads((tmp_path / "out" / "proof.json").read_text())
    assert report["runs"][0]["claim"] == "pending"
    assert report["aggregate"]["autonomous_runs"] == 0


def _with_story(overrides: dict[int, dict[str, Any]], **kwargs: Any) -> ProofPorts:
    ports = _ports(**kwargs)
    run = ports.story_run
    ports.story_run = lambda number: {**run(number), **overrides.get(number, {})}
    return ports


@pytest.mark.parametrize(
    "override",
    [
        {"state": "DONE"},
        {"ok": 1},
        {"story_id": ""},
        {"story_id": None},
        {"story_id": 10},
        {"receipt": "COMPLETE"},
        {"receipt": {**_receipt(), "run_id": "story-10-abc", "outcome": "BLOCKED"}},
        {"receipt_verified": 1},
        {"receipt_verified": None},
        {"closeout_issue": None},
    ],
)
def test_each_completion_condition_is_required(tmp_path: Path, override: dict[str, Any]) -> None:
    with pytest.raises(SelfBuildProofError):
        _runner(tmp_path, ports=_with_story({10: override})).run_proof(10)
    run = json.loads((tmp_path / "proof.json").read_text())["runs"][0]
    assert run["proof_ok"] is False
    assert run["claim"] == "pending"


def _cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ports: ProofPorts, *, consecutive: int
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(proof, "production_ports", lambda: ports)
    args = argparse.Namespace(
        issue=10,
        consecutive=consecutive,
        output=tmp_path,
        interventions_manual=0,
        interventions_authorized=0,
    )
    return cli.main(args), json.loads((tmp_path / "proof.json").read_text())


def test_cli_exits_2_when_every_run_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ports = _ports(story_state="wait_checks", story_ok=False)
    code, report = _cli(tmp_path, monkeypatch, ports, consecutive=2)
    assert code == 2
    assert "completion evidence is pending" in capsys.readouterr().err
    assert [r["claim"] for r in report["runs"]] == ["pending", "pending"]


def test_mixed_consecutive_runs_are_counted_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports = _with_story(
        {11: {"state": "wait_merge", "ok": False}, 12: {"state": "blocked", "ok": False}}
    )
    code, report = _cli(tmp_path, monkeypatch, ports, consecutive=3)
    assert code == 2
    assert [r["claim"] for r in report["runs"]] == ["autonomous", "pending", "failed"]
    assert report["aggregate"]["autonomous_runs"] == 1
    assert report["proof_ok"] is report["repeatability"] is False


def test_proven_assisted_run_passes_but_breaks_repeatability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unapproved = {**_issue(11), "authorized_approvals_recorded": False}
    ports = _ports(issues=[_issue(10), unapproved])
    code, report = _cli(tmp_path, monkeypatch, ports, consecutive=2)
    assert code == 0
    assert [r["claim"] for r in report["runs"]] == ["autonomous", "assisted"]
    assert report["aggregate"]["autonomous_runs"] == 1
    assert report["proof_ok"] is True
    assert report["repeatability"] is False


@pytest.mark.parametrize("state", ["done", "wait_merge", "blocked"])
def test_unauthorized_proof_run_never_calls_the_merge_port(tmp_path: Path, state: str) -> None:
    merges: list[int] = []
    ports = _ports(story_state=state, story_ok=state == "done")
    ports.merge = lambda number: merges.append(number) or {"merged": True}
    runner = _runner(tmp_path, ports=ports)
    if state == "done":
        runner.run_proof(10)
    else:
        with pytest.raises(SelfBuildProofError):
            runner.run_proof(10)
    assert merges == []
    assert json.loads((tmp_path / "proof.json").read_text())["runs"][0]["merge"] == {
        "merged": False,
        "refused": True,
        "reason": "unauthorized_merge",
        "issue": 10,
    }


def test_authorized_merge_without_a_port_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(SelfBuildProofError, match="no merge port"):
        _runner(tmp_path, merge_authorized=True).run_proof(10)
