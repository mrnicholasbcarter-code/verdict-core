"""Live design_status composition, task 5.4 require_approved_design and orchestrate gate tests."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from verdict.intake_record import VerifiedIntake
from verdict.orchestration import cli as orch_cli
from verdict.orchestration import spec_draft as sd

CD = "a" * 64
SHA = "b" * 40
TOKEN = CD[:24]
FILES = {
    "proposal.md": "Risk tier: low\n\nDesign",
    "design.md": "Design",
    "tasks.md": "- [ ] 1.1 Do it\n",
}


def _entry(cd: str = CD, login: str = "octocat") -> VerifiedIntake:
    return VerifiedIntake(
        seq=3,
        repository="acme/widgets",
        issue_number=42,
        status="accepted",
        decision_digest="d" * 64,
        decision={"operator": {"login": login}, "content_digest": cd},
    )


def _row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "number": 77,
        "url": "https://github.com/acme/widgets/pull/77",
        "headRefName": "verdict/spec-issue-42-widget",
        "baseRefName": "main",
        "state": "MERGED",
        "mergedAt": "2026-12-24T12:00:00Z",
        "mergedBy": {"login": "octocat"},
        "mergeCommit": {"oid": SHA},
        "body": f"spec: Widget\nRefs #42\nChange: issue-42-widget\nContent digest: `{CD}`\nCreate token: {TOKEN}\n",
        "author": {"login": "octocat"},
    }
    base.update(over)
    return base


@pytest.fixture
def verified(monkeypatch: pytest.MonkeyPatch) -> VerifiedIntake:
    e = _entry()
    monkeypatch.setattr(sd, "_load_verified_intake", lambda root, issue, home: (e, None))
    return e


def _call(**over: Any) -> Any:
    kw: dict[str, Any] = {
        "repo_root": Path("/repo"),
        "issue": 42,
        "change_id": "issue-42-widget",
        "home": Path("/home"),
        "fetch_spec_prs": lambda prefix: [_row()],
        "validate_at_merge": lambda root, cid, sha: (True, ""),
        "read_change_at_merge": lambda root, cid, sha: dict(FILES),
        "is_ancestor": lambda root, sha: True,
    }
    kw.update(over)
    return kw


def test_drafted_issue_number_matching() -> None:
    assert sd._drafted_issue_number("issue-42-widget") == 42
    assert sd._drafted_issue_number("issue-1-a") == 1
    for bad in ("story-spec-drafting", "issue-0-x", "issue-x-y", "issue-42-", "../issue-1-a", ""):
        assert sd._drafted_issue_number(bad) is None


def test_render_spec_pr_body_has_visible_token_and_no_html() -> None:
    body = sd._render_spec_pr_body(
        issue=42,
        change_id="issue-42-widget",
        content_digest=CD,
        title="Widget",
        gates_passed=["validate"],
        families={"drafter": "kimi"},
        resolved_questions=(),
    )
    assert f"Create token: {TOKEN}" in body and "<!--" not in body
    assert "issue-42-widget" in body and "Refs #42" in body


def test_require_approved_design_refuses_pr_body_with_old_digest(verified: VerifiedIntake) -> None:
    # PR merged an older design (recorded old digest), while intake now has new digest CD.
    stale_row = _row(
        body=f"Refs #42\nChange: issue-42-widget\nContent digest: `{'9' * 64}`\nCreate token: {TOKEN}\n"
    )
    # _live_design_status must not approve: visible token in stale_row also must match? Give matching token separately to isolate digest check.
    ap, prob = sd._require_approved_design(**_call(fetch_spec_prs=lambda p: [stale_row]))
    assert ap is None and prob is not None and prob.status is not sd._DraftStatus.APPROVED


def test_default_fetch_filters_prefix_and_uses_intake_reads(
    monkeypatch: pytest.MonkeyPatch, verified: VerifiedIntake
) -> None:
    from verdict import intake_reads

    seen: list[tuple[str, int]] = []
    matching = _row()
    other = _row(headRefName="verdict/spec-issue-999-other", number=88)

    def fake_rows(runner: Any, cwd: Any, repository: str, issue: int) -> Any:
        seen.append((repository, issue))
        return [matching, other]

    monkeypatch.setattr(intake_reads, "_read_spec_pr_rows", fake_rows)
    out = sd._live_design_status(**_call(fetch_spec_prs=None))
    assert out.status is sd._DraftStatus.APPROVED and seen == [("acme/widgets", 42)]


def test_live_design_status_binds_intake_content_digest(verified: VerifiedIntake) -> None:
    out = sd._live_design_status(**_call())
    assert out.status is sd._DraftStatus.APPROVED
    assert out.approval is not None and out.approval.content_digest == CD


def test_require_approved_design_approves_matching_digest(verified: VerifiedIntake) -> None:
    ap, prob = sd._require_approved_design(**_call())
    assert prob is None and ap is not None and ap.content_digest == CD and ap.merge_sha == SHA


def test_require_approved_design_refuses_stale_expected_digest(verified: VerifiedIntake) -> None:
    ap, prob = sd._require_approved_design(**_call(), expected_content_digest="c" * 64)
    assert ap is None and prob is not None


@pytest.mark.parametrize(
    "override,expected",
    [
        ({"mergedBy": {"login": "other"}}, sd._DraftStatus.UNKNOWN),
        ({"mergedBy": None}, sd._DraftStatus.UNKNOWN),
        ({"mergedBy": {"login": "app[bot]"}}, sd._DraftStatus.UNKNOWN),
        ({"state": "OPEN", "mergedAt": None}, sd._DraftStatus.AWAITING_APPROVAL),
        ({"state": "CLOSED", "mergedAt": None}, sd._DraftStatus.REJECTED),
        ({"body": "no token here"}, sd._DraftStatus.UNKNOWN),
    ],
)
def test_require_approved_design_non_approval_rows(
    verified: VerifiedIntake, override: dict[str, Any], expected: sd._DraftStatus
) -> None:
    ap, prob = sd._require_approved_design(
        **_call(fetch_spec_prs=lambda p, o=override: [_row(**o)])
    )
    assert ap is None and prob is not None and prob.status is expected


def test_non_ancestor_merge_refused(verified: VerifiedIntake) -> None:
    ap, prob = sd._require_approved_design(**_call(is_ancestor=lambda r, s: False))
    assert ap is None and prob is not None and prob.status is sd._DraftStatus.UNKNOWN


def test_validator_failure_returns_approval_invalid(verified: VerifiedIntake) -> None:
    ap, prob = sd._require_approved_design(
        **_call(validate_at_merge=lambda r, c, s: (False, "bad spec"))
    )
    assert ap is None and prob is not None and prob.status is sd._DraftStatus.APPROVAL_INVALID


def test_unreadable_fetch_returns_unknown_not_exception(verified: VerifiedIntake) -> None:
    def boom(prefix: str) -> Any:
        raise RuntimeError("offline")

    ap, prob = sd._require_approved_design(**_call(fetch_spec_prs=boom))
    assert ap is None and prob is not None and prob.status is sd._DraftStatus.UNKNOWN


def test_unreadable_reader_none_returns_unknown(verified: VerifiedIntake) -> None:
    def _fetch(prefix: str) -> Any:
        return None

    # fetch_spec_prs returning None -> _design_status sees invalid_pr_list -> unknown
    ap, prob = sd._require_approved_design(**_call(fetch_spec_prs=_fetch))
    assert ap is None and prob is not None and prob.status is sd._DraftStatus.UNKNOWN


def test_missing_operator_login_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    e = _entry()
    e.decision["operator"] = {}
    monkeypatch.setattr(sd, "_load_verified_intake", lambda r, i, h: (e, None))
    ap, prob = sd._require_approved_design(**_call())
    assert ap is None and prob is not None and prob.status is sd._DraftStatus.UNKNOWN


def test_gate_helper_ignores_non_drafted_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        sd, "_require_approved_design", lambda **kw: calls.append(kw) or (None, None)
    )
    assert orch_cli._check_spec_design_gate(Path("/tmp"), "story-spec-drafting") is None
    assert orch_cli._check_spec_design_gate(Path("/tmp"), "self-build-completion") is None
    assert calls == []


def test_gate_helper_approves_and_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    ap_obj = object()
    monkeypatch.setattr(sd, "_require_approved_design", lambda **kw: (ap_obj, None))
    assert (
        orch_cli._check_spec_design_gate(Path("/tmp"), "issue-42-widget", home=Path("/tmp")) is None
    )
    monkeypatch.setattr(
        sd,
        "_require_approved_design",
        lambda **kw: (None, sd._DraftOutcome(sd._DraftStatus.AWAITING_APPROVAL, "pr_not_merged")),
    )
    msg = orch_cli._check_spec_design_gate(Path("/tmp"), "issue-42-widget", home=Path("/tmp"))
    assert msg is not None and "awaiting_approval" in msg


def test_gate_helper_fails_closed_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**kw: Any) -> Any:
        raise RuntimeError("network down")

    monkeypatch.setattr(sd, "_require_approved_design", boom)
    assert orch_cli._check_spec_design_gate(Path("/tmp"), "issue-42-widget") is not None


def _orch_args(tmp_path: Path, change: str) -> Any:
    import argparse

    return argparse.Namespace(
        repo=str(tmp_path),
        openspec_change=change,
        runs_dir=str(tmp_path / "runs"),
        goal="goal",
        graph=None,
        resume=None,
        constraints_file=None,
        json=True,
        plain=True,
    )


def test_orchestrate_blocks_unapproved_before_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        orch_cli,
        "_check_spec_design_gate",
        lambda repo, change_id: "spec design not approved (awaiting_approval)",
    )
    # Import inside _orchestrate pulls resolve_api_key locally; ensure we fail before any runner work.
    rc = orch_cli._orchestrate(_orch_args(tmp_path, "issue-42-widget"))
    assert rc == 2


def test_orchestrate_returns_gate_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(
        orch_cli,
        "_check_spec_design_gate",
        lambda *, repo, change_id: seen.append(change_id) or "block",
    )
    rc = orch_cli._orchestrate(_orch_args(tmp_path, "other-change"))
    assert rc == 2 and seen == ["other-change"]


def test_call_graph_orchestrate_passes_through_gate_before_orchestration() -> None:
    import inspect

    wrapper = ast.parse(inspect.getsource(orch_cli._orchestrate)).body[0]
    assert isinstance(wrapper, ast.FunctionDef)
    assert any(
        isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_orchestrate_body"
        for n in ast.walk(wrapper)
    )
    src = inspect.getsource(orch_cli._orchestrate_body)
    tree = ast.parse(src)
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    gate_lines = [
        n.lineno
        for n in ast.walk(fn)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_check_spec_design_gate"
    ]
    run_lines = [
        n.lineno for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == "run_golden_path"
    ]
    exit_lines = [
        n.lineno
        for n in ast.walk(fn)
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and n.value.value == 2
    ]
    assert gate_lines and run_lines
    assert min(gate_lines) < min(run_lines)
    assert any(min(gate_lines) < ln < min(run_lines) for ln in exit_lines)
