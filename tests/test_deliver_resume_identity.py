from __future__ import annotations

import json
from pathlib import Path

import pytest

from verdict.orchestration import deliver_service as ds
from verdict.orchestration.deliver import DeliverPlan
from verdict.orchestration.deliver_publish import PrSnapshot

SHA = "a" * 40
URL = "https://github.com/acme/project/pull/17"


def _plan() -> DeliverPlan:
    return DeliverPlan(
        run_id="run-1",
        goal="goal",
        issue_number=17,
        base_branch="main",
        head_branch="verdict/issue-17",
        integration_commit=SHA,
        receipt_path=Path("receipt.json"),
        receipt_digest="receipt",
        events_digest="events",
        openspec_change=None,
        nodes=(),
        review=None,
    )


def _snapshot() -> PrSnapshot:
    return PrSnapshot(
        number=17,
        url=URL,
        state="OPEN",
        is_draft=True,
        head_sha=SHA,
        base_branch="main",
        head_branch="verdict/issue-17",
        base_repo="acme/project",
        head_repo="acme/project",
        body="",
    )


def _pending(**changes: object) -> ds._DeliveryPending:
    values = dict(
        run_id="run-1",
        issue_number=17,
        repository="acme/project",
        pr_url=URL,
        branch="verdict/issue-17",
        base_branch="main",
        integration_commit=SHA,
        receipt_digest="receipt",
        events_digest="events",
        head_sha=SHA,
        created=True,
        created_at="2026-01-01T00:00:00Z",
    )
    values.update(changes)
    return ds._DeliveryPending(**values)


def test_row2_rejects_nonready_final_without_pending_or_marker(tmp_path: Path) -> None:
    reason, _ = ds._row2_identity_reason(
        _snapshot(),
        plan=_plan(),
        origin_repo="acme/project",
        pending=None,
        correlation_ok=False,
        run_dir=tmp_path,
    )
    assert reason == ds.DeliverServiceReason.PR_NOT_DRAFT.value


def test_resume_does_not_accept_nonready_final_as_correlation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan()
    request = ds.DeliverRequest(run_dir=tmp_path, issue_number=17)
    existing = ds.DeliveryRecord(
        run_id=plan.run_id,
        issue_number=17,
        pr_url=URL,
        branch=plan.head_branch,
        base_branch=plan.base_branch,
        integration_commit=SHA,
        receipt_digest=plan.receipt_digest,
        events_digest=plan.events_digest,
        delivered_at="2026-01-01T00:00:00Z",
        created=True,
        ready=False,
        repository="acme/project",
    )
    snapshot = _snapshot()
    snapshot = ds.dataclasses.replace(snapshot, is_draft=False)
    monkeypatch.setattr(ds, "read_pr_snapshot", lambda *args, **kwargs: snapshot)
    adopted = []
    monkeypatch.setattr(ds, "_adopt_ready_pr", lambda *args, **kwargs: adopted.append(True))
    outcome = ds._run_resume_delivery(
        plan,
        request,
        pending=None,
        existing=existing,
        binding_status="bound",
        origin_root=tmp_path,
        home=tmp_path,
        origin_repo="acme/project",
        identity_key="acme/project",
        reviewer=None,
        active_runner=object(),
        deadline_s=1.0,
        clock=None,
        holder_scan=None,
    )
    assert adopted == []
    assert outcome.reason == ds.DeliverServiceReason.PR_NOT_DRAFT.value


def test_row2_accepts_matching_pending_correlation(tmp_path: Path) -> None:
    reason, _ = ds._row2_identity_reason(
        _snapshot(),
        plan=_plan(),
        origin_repo="acme/project",
        pending=_pending(),
        correlation_ok=True,
        run_dir=tmp_path,
    )
    assert reason == ""


def test_pending_reason_must_be_ready_gate_reason(tmp_path: Path) -> None:
    pending = _pending(reason="some_other_reason")
    ds._write_delivery_pending(tmp_path, pending)
    with pytest.raises(ValueError, match="invalid reason"):
        ds._read_delivery_pending(tmp_path)


def test_pending_reason_accepts_expected_value(tmp_path: Path) -> None:
    raw = _pending().to_dict()
    (tmp_path / ds.PENDING_FILE).write_text(json.dumps(raw), encoding="utf-8")
    assert ds._read_delivery_pending(tmp_path) == _pending()


def test_pending_mismatches_detects_run_identity() -> None:
    assert ds._pending_mismatches(_pending(run_id="other"), _plan(), "acme/project") == ["run_id"]
