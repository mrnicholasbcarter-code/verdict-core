"""Safety gap tests for spec draft publication (#1271 OpenSpec section 4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.test_spec_publish import PubRunner, _base_plan
from verdict.orchestration import deliver_publish
from verdict.orchestration import spec_draft as sd
from verdict.orchestration import spec_publish as sp
from verdict.orchestration.deliver_publish import CommandResult

BRANCH = "verdict/spec-issue-42-widget"
CHANGE = "issue-42-widget"
SHA = "d" * 40
URL = "https://github.com/acme/widgets/pull/77"
SCOPE_FILE = "openspec/changes/issue-42-widget/tasks.md"


def _publish(runner: Any, **kw: Any) -> sd._DraftOutcome:
    params: dict[str, Any] = {
        "base_plan": _base_plan(),
        "worktree": Path("/tmp/wt"),
        "change_id": CHANGE,
        "branch": BRANCH,
        "title": "Widget",
        "body": "Refs #42",
        "repository": "acme/widgets",
        "runner": runner,
    }
    params.update(kw)
    return sp.publish_spec_draft(**params)


def _pushes(r: PubRunner) -> list[list[str]]:
    return [c for c, _ in r.calls if c[:2] == ["git", "push"]]


def _good_snap(**kw: Any) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "is_draft": True,
        "base": "main",
        "head": BRANCH,
        "head_sha": SHA,
        "files": [SCOPE_FILE],
    }
    snap.update(kw)
    return snap


def _intent_rec(**kw: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "branch": BRANCH,
        "commit_sha": SHA,
        "content_digest": "c" * 64,
        "create_token": "c" * 24,
        "change_id": CHANGE,
        "repository": "acme/widgets",
    }
    rec.update(kw)
    return rec


def _write_intent(state_dir: Path, **kw: Any) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "push-intent.json").write_text(json.dumps(_intent_rec(**kw)), encoding="utf-8")


def test_scope_violation_outside_change_blocks_push_and_create() -> None:
    r = PubRunner()
    out = _publish(r, changed_files_reader=lambda: ["src/evil.py"])
    assert out.status is sd._DraftStatus.SCOPE_VIOLATION
    assert "src/evil.py" in out.detail
    assert _pushes(r) == []
    assert not any(c[:3] == ["gh", "pr", "create"] for c, _ in r.calls)


def test_scope_violation_dotdot_segment_blocks_push() -> None:
    r = PubRunner()
    out = _publish(r, changed_files_reader=lambda: [f"openspec/changes/{CHANGE}/../../other/x.md"])
    assert out.status is sd._DraftStatus.SCOPE_VIOLATION
    assert _pushes(r) == []


def test_scope_violation_empty_diff_blocks_push() -> None:
    r = PubRunner()
    out = _publish(r, changed_files_reader=lambda: [])
    assert out.status is sd._DraftStatus.SCOPE_VIOLATION
    assert "empty_diff" in out.detail
    assert _pushes(r) == []


def test_default_git_diff_scope_path_allows_push() -> None:
    r = PubRunner()
    out = _publish(r)
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert len(_pushes(r)) == 1


def test_push_intent_written_before_push_with_expected_fields(tmp_path: Path) -> None:
    r = PubRunner()
    state_dir = tmp_path / "state"
    intent_file = state_dir / "push-intent.json"
    seen: list[dict[str, Any]] = []
    inner = r.__call__

    def wrapped(argv: list[str], cwd: Path | None) -> CommandResult:
        if argv[:2] == ["git", "push"]:
            assert intent_file.exists()
            seen.append(json.loads(intent_file.read_text(encoding="utf-8")))
        return inner(argv, cwd)

    out = _publish(wrapped, state_dir=state_dir, content_digest="c" * 64)
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert seen == [_intent_rec()]


def test_recovery_adopts_matching_open_pr_without_push_or_commit(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_intent(state_dir)
    r = PubRunner(remote_sha=SHA)
    pr = {"url": URL, "head_sha": SHA, "body": f"<!-- tok:{'c' * 24} -->"}
    out = _publish(
        r,
        state_dir=state_dir,
        existing_pr_reader=lambda: pr,
        pr_reader=lambda url: _good_snap(),
        pr_files_reader=lambda url: [SCOPE_FILE],
    )
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert out.pr_url == URL
    assert _pushes(r) == []
    assert not any(c[:2] == ["git", "add"] for c, _ in r.calls)
    assert not any(c[:3] == ["gh", "pr", "create"] for c, _ in r.calls)


def test_recovery_mismatched_identity_never_pushes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_intent(state_dir, branch="verdict/spec-issue-42-other")
    r = PubRunner(remote_sha=SHA)
    out = _publish(r, state_dir=state_dir, existing_pr_reader=lambda: {"url": URL})
    assert out.status is sd._DraftStatus.CREATION_UNCONFIRMED
    assert out.detail == "push_intent_mismatch"
    assert _pushes(r) == []


def test_recovery_remote_sha_differs_never_pushes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_intent(state_dir)
    r = PubRunner(remote_sha="e" * 40)
    out = _publish(
        r,
        state_dir=state_dir,
        existing_pr_reader=lambda: {"url": URL, "head_sha": SHA, "body": "c" * 24},
    )
    assert out.status is sd._DraftStatus.CREATION_UNCONFIRMED
    assert out.detail == "branch_not_at_intended_sha"
    assert _pushes(r) == []


def test_recovery_without_pr_reader_or_token_match_is_unconfirmed(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _write_intent(state_dir)
    r = PubRunner(remote_sha=SHA)
    out = _publish(r, state_dir=state_dir)
    assert out.status is sd._DraftStatus.CREATION_UNCONFIRMED
    assert out.detail == "pr_unverified"
    assert _pushes(r) == []

    pr = {"url": URL, "head_sha": SHA, "body": "no-token-here"}
    out2 = _publish(r, state_dir=state_dir, existing_pr_reader=lambda: pr)
    assert out2.status is sd._DraftStatus.CREATION_UNCONFIRMED
    assert _pushes(r) == []


def test_recovery_malformed_intent_never_pushes(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "push-intent.json").write_text("{not json", encoding="utf-8")
    r = PubRunner(remote_sha=SHA)
    out = _publish(r, state_dir=state_dir)
    assert out.status is sd._DraftStatus.CREATION_UNCONFIRMED
    assert _pushes(r) == []


def test_post_creation_pr_unexpected_on_each_mismatch() -> None:
    cases = [
        None,
        _good_snap(is_draft=False),
        _good_snap(base="develop"),
        _good_snap(head="other-branch", head_sha="e" * 40),
        _good_snap(head_sha="e" * 40),
        _good_snap(files=[]),
        _good_snap(files=["src/other.py"]),
    ]
    for snap in cases:
        r = PubRunner()
        out = _publish(r, pr_reader=lambda url, s=snap: s)
        assert out.status is sd._DraftStatus.PR_UNEXPECTED, snap
        assert out.pr_url == URL


def test_default_deliver_pr_snapshot_helper_normalizes_gh_json() -> None:
    def fake_runner(argv: list[str], cwd: Path | None) -> CommandResult:
        assert argv[:3] == ["gh", "pr", "view"]
        return CommandResult(
            0,
            json.dumps(
                {
                    "isDraft": True,
                    "baseRefName": "main",
                    "headRefName": BRANCH,
                    "headRefOid": SHA.upper(),
                    "files": [{"path": SCOPE_FILE}],
                }
            ),
        )

    snap = deliver_publish._read_pr_files_snapshot(
        fake_runner, Path("/tmp/wt"), URL, "acme/widgets"
    )
    assert snap == _good_snap()


def test_verify_shape_rejects_wrong_branch_even_with_matching_sha() -> None:
    snap = {
        "is_draft": True,
        "base": "main",
        "head": "other-branch",
        "head_sha": "d" * 40,
        "files": ["openspec/changes/issue-42-widget/tasks.md"],
    }
    assert (
        sp._verify_draft_pr_shape(snap, "verdict/spec-issue-42-widget", "d" * 40, "issue-42-widget")
        is not None
    )
    snap["head"] = "verdict/spec-issue-42-widget"
    assert (
        sp._verify_draft_pr_shape(snap, "verdict/spec-issue-42-widget", "d" * 40, "issue-42-widget")
        is None
    )
