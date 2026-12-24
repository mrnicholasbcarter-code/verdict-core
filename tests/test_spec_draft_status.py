"""Tests for story-spec-drafting tasks 5.1-5.3: approval, record and post-approval."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import spec_draft as sd

SHA = "a" * 40
SHA2 = "b" * 40
ISSUE = 42
CHANGE_ID = "widgets-change"
BRANCH = f"verdict/spec-issue-{ISSUE}-widgets-change"
TOKEN = "0123456789abcdef0123456789abcdef"

FILES: dict[str, str] = {
    "proposal.md": "# Proposal\n\nRisk tier: low\n\nSome text.\n",
    "design.md": "# Design\n\nDetails.\n",
    "tasks.md": (
        "- [ ] 1.1 Implement the widget\n"
        "- [x] 1.2 (post-merge) Verify rollout Evidence: pipeline 99 green\n"
        "  continuation detail\n"
    ),
    "specs/widgets/spec.md": "#### Scenario: ok\n",
}


def _pr(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "number": 7,
        "url": "https://github.com/acme/widgets/pull/7",
        "state": "MERGED",
        "isDraft": False,
        "headRefName": BRANCH,
        "baseRefName": "main",
        "mergedBy": {"login": "octocat"},
        "mergeCommit": {"oid": SHA},
        "mergedAt": "2026-12-20T10:00:00Z",
        "body": f"spec: widgets\n\nRefs #{ISSUE}\nChange: {CHANGE_ID}\n<!-- verdict-create:{TOKEN} -->\n",
        "author": {"login": "octocat"},
    }
    base.update(overrides)
    return base


_UNSET = object()


def _status(prs: Any = _UNSET, **overrides: Any) -> sd._DraftOutcome:
    kwargs: dict[str, Any] = {
        "repo_root": Path("/nonexistent-repo"),
        "issue": ISSUE,
        "change_id": CHANGE_ID,
        "operator_login": "octocat",
        "create_token": TOKEN,
        "fetch_spec_prs": lambda prefix: [_pr()] if prs is _UNSET else prs,
        "is_ancestor": lambda root, sha: True,
        "validate_at_merge": lambda root, cid, sha: (True, ""),
        "change_files": dict(FILES),
    }
    kwargs.update(overrides)
    return sd._design_status(**kwargs)


# ---------------------------------------------------------------------------
# Task 5.1: what counts as approval
# ---------------------------------------------------------------------------


def test_operator_merge_returns_approved_and_approval_record() -> None:
    out = _status()
    assert out.status == sd._DraftStatus.APPROVED
    assert isinstance(out.approval, sd._DraftApproval)
    ap = out.approval
    assert ap.change_id == CHANGE_ID
    assert ap.issue == ISSUE
    assert ap.pr_number == 7
    assert ap.pr_url == "https://github.com/acme/widgets/pull/7"
    assert ap.merge_sha == SHA
    assert ap.merged_by == "octocat"
    assert ap.merged_at == "2026-12-20T10:00:00Z"
    assert ap.risk_tier == "low"
    assert ap.extra_files == ()


def test_operator_login_from_decision_operator_mapping() -> None:
    out = _status(operator_login=None, decision={"operator": {"login": "octocat"}})
    assert out.status == sd._DraftStatus.APPROVED


def test_missing_operator_login_fails_closed() -> None:
    out = _status(operator_login=None, decision={})
    assert out.status == sd._DraftStatus.UNKNOWN
    assert out.approval is None


def test_merger_comparison_is_case_insensitive() -> None:
    pr = _pr(mergedBy={"login": "OctoCat"})
    assert _status([pr]).status == sd._DraftStatus.APPROVED


def test_author_login_does_not_count_for_merger() -> None:
    pr = _pr(author={"login": "octocat"}, mergedBy={"login": "someone-else"})
    out = _status([pr])
    assert out.status in (sd._DraftStatus.UNKNOWN, sd._DraftStatus.DESIGN_CHANGED)
    assert out.approval is None


@pytest.mark.parametrize("login", ["app/verdict", "github-actions[bot]", "verdict-bot"])
def test_bot_or_app_merger_is_not_approval(login: str) -> None:
    pr = _pr(mergedBy={"login": login})
    out = _status([pr], operator_login=login if login == "verdict-bot" else "octocat")
    if login == "verdict-bot":
        # Same login string is only acceptable if not bot-shaped; "[bot]" and "app/" always refused.
        assert out.status == sd._DraftStatus.APPROVED
    else:
        assert out.approval is None


def test_open_pr_is_awaiting_approval() -> None:
    pr = _pr(state="OPEN", mergedAt=None, mergeCommit=None, mergedBy=None)
    out = _status([pr])
    assert out.status == sd._DraftStatus.AWAITING_APPROVAL
    assert out.approval is None


def test_comments_reviews_labels_and_ready_state_are_ignored() -> None:
    pr = _pr(
        state="OPEN",
        isDraft=False,
        mergedAt=None,
        mergeCommit=None,
        mergedBy=None,
        comments=[{"body": "approved, go ahead", "author": {"login": "octocat"}}],
        reviews=[{"state": "APPROVED", "author": {"login": "octocat"}}],
        labels=[{"name": "merge:auto"}],
    )
    assert _status([pr]).status == sd._DraftStatus.AWAITING_APPROVAL


def test_closed_unmerged_pr_is_rejected() -> None:
    pr = _pr(state="CLOSED", mergedAt=None, mergeCommit=None, mergedBy=None)
    out = _status([pr])
    assert out.status == sd._DraftStatus.REJECTED
    assert out.approval is None


def test_missing_merged_at_is_not_approval() -> None:
    out = _status([_pr(mergedAt=None)])
    assert out.status != sd._DraftStatus.APPROVED
    assert out.approval is None


@pytest.mark.parametrize("mc", [None, {}, "bad", {"oid": "short"}, {"oid": "g" * 40}])
def test_invalid_merge_commit_field(mc: Any) -> None:
    out = _status([_pr(mergeCommit=mc)])
    assert out.status != sd._DraftStatus.APPROVED
    assert out.approval is None


def test_non_ancestor_merge_commit_is_not_approval() -> None:
    out = _status(is_ancestor=lambda root, sha: False)
    assert out.approval is None


def test_ancestor_check_exception_fails_closed() -> None:
    def boom(root: Path, sha: str) -> bool:
        raise RuntimeError("shallow clone")

    out = _status(is_ancestor=boom)
    assert out.status == sd._DraftStatus.UNKNOWN
    assert out.approval is None


@pytest.mark.parametrize("exc", [RuntimeError("gh down"), TimeoutError("timeout"), OSError("net")])
def test_fetch_exception_gives_unknown_without_raising(exc: Exception) -> None:
    def fetch(prefix: str) -> Any:
        raise exc

    out = _status(fetch_spec_prs=fetch)
    assert out.status == sd._DraftStatus.UNKNOWN
    assert out.approval is None


@pytest.mark.parametrize("bad", [None, {"pr": 1}, "oops", [None], ["not-a-dict"], [123]])
def test_malformed_fetch_result_gives_unknown_or_ignores_non_dict(bad: Any) -> None:
    out = _status(prs=bad)
    assert out.status != sd._DraftStatus.APPROVED
    assert out.approval is None


def test_wrong_branch_prefix_is_not_matched() -> None:
    out = _status(prs=[_pr(headRefName="verdict/spec-issue-999-other")])
    assert out.status == sd._DraftStatus.AWAITING_APPROVAL


def test_expected_branch_selects_right_pr() -> None:
    other_branch = f"verdict/spec-issue-{ISSUE}-other-r2"
    old_pr = _pr(number=8, headRefName=other_branch, url="https://example/8")
    exact = _pr(number=7, headRefName=BRANCH, url="https://example/7")
    out = _status(prs=[exact, old_pr], expected_branch=BRANCH)
    assert out.status == sd._DraftStatus.APPROVED
    assert out.approval is not None and out.approval.pr_url == "https://example/7"


def test_newest_merged_pr_selected_by_default() -> None:
    newer_sha = "c" * 40
    older = _pr(number=7, mergedAt="2026-12-20T10:00:00Z")
    newer = _pr(number=9, mergedAt="2026-12-21T10:00:00Z", mergeCommit={"oid": newer_sha})
    out = _status(prs=[older, newer])
    assert out.approval is not None and out.approval.merge_sha == newer_sha


def test_create_token_mismatch_is_not_approval() -> None:
    out = _status(create_token="f" * 32)
    assert out.status != sd._DraftStatus.APPROVED
    assert out.approval is None


def test_create_marker_required_even_without_expected_token() -> None:
    pr = _pr(body=f"Change: {CHANGE_ID} only, no marker")
    assert _status([pr], create_token=None).status != sd._DraftStatus.APPROVED


def test_change_id_must_appear_in_body() -> None:
    pr = _pr(body=f"<!-- verdict-create:{TOKEN} --> but wrong change id")
    assert _status([pr]).status != sd._DraftStatus.APPROVED


@pytest.mark.parametrize("body", [None, 123, ["x"]])
def test_non_string_body_does_not_crash(body: Any) -> None:
    assert _status([_pr(body=body)]).approval is None


def test_malformed_merged_by_does_not_crash() -> None:
    assert _status([_pr(mergedBy="octocat")]).approval is None
    assert _status([_pr(mergedBy={})]).approval is None


def test_validator_failure_at_merge_gives_approval_invalid() -> None:
    out = _status(validate_at_merge=lambda root, cid, sha: (False, "shape_invalid"))
    assert out.status == sd._DraftStatus.APPROVAL_INVALID
    assert out.approval is None


def test_validator_exception_fails_closed() -> None:
    def bad(root: Path, cid: str, sha: str) -> tuple[bool, str]:
        raise ValueError("unreadable worktree")

    out = _status(validate_at_merge=bad)
    assert out.status != sd._DraftStatus.APPROVED
    assert out.approval is None


def test_extra_files_from_pr_files_list() -> None:
    pr = _pr(
        files=[f"openspec/changes/{CHANGE_ID}/design.md", "docs/other.md", {"path": "README.md"}]
    )
    out = _status([pr])
    assert out.status == sd._DraftStatus.APPROVED
    assert out.approval is not None
    assert set(out.approval.extra_files) == {"docs/other.md", "README.md"}


def test_extra_files_explicit_param() -> None:
    out = _status(extra_files=("scripts/x.py",))
    assert out.approval is not None and out.approval.extra_files == ("scripts/x.py",)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Risk tier: low", "low"),
        ("Risk tier: medium", "medium"),
        ("Risk tier: high", "high"),
        ("Risk tier: HIGH", "high"),
        ("Risk tier: banana", "high"),
        ("Risk tier: low-ish extra", "high"),
        ("", "high"),
    ],
)
def test_risk_tier_parsing(line: str, expected: str) -> None:
    assert sd._parse_risk_tier(line) == expected


def test_missing_risk_tier_line_records_high() -> None:
    files = dict(FILES, **{"proposal.md": "# Proposal without tier\n"})
    out = _status(change_files=files)
    assert out.approval is not None and out.approval.risk_tier == "high"


def test_read_change_at_merge_callable_used() -> None:
    out = _status(change_files=None, read_change_at_merge=lambda root, cid, sha: dict(FILES))
    assert out.status == sd._DraftStatus.APPROVED


# ---------------------------------------------------------------------------
# Real git ancestor helper
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def test_is_ancestor_commit_real_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Tester")
    (repo / "f.txt").write_text("one")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", first)
    (repo / "f.txt").write_text("two")
    _git(repo, "commit", "-am", "two")
    second = _git(repo, "rev-parse", "HEAD")

    assert sd._is_ancestor_commit(repo, first) is True
    assert sd._is_ancestor_commit(repo, second) is False
    assert sd._is_ancestor_commit(repo, "not-a-sha") is False


def test_is_ancestor_commit_non_repo_returns_false(tmp_path: Path) -> None:
    assert sd._is_ancestor_commit(tmp_path, SHA) is False


# ---------------------------------------------------------------------------
# Digests and tasks fingerprint
# ---------------------------------------------------------------------------


def test_checkbox_and_evidence_changes_keep_fingerprint() -> None:
    base_fp = sd._task_item_fingerprints(FILES["tasks.md"])
    ticked = (
        "- [x] 1.1 Implement the widget Evidence: built in run 12\n"
        "- [X] 1.2 (post-merge) Verify rollout Evidence: new evidence text\n"
        "  continuation detail\n"
    )
    assert sd._task_item_fingerprints(ticked) == base_fp


@pytest.mark.parametrize(
    "mutated",
    [
        "- [ ] 1.1 Implement the widget BETTER\n- [x] 1.2 (post-merge) Verify rollout Evidence: pipeline 99 green\n  continuation detail\n",
        "- [ ] 1.1 Implement the widget\n- [x] 1.2 (post-merge) Verify rollout Evidence: pipeline 99 green\n  different continuation\n",
        "- [ ] 1.1 Implement the widget\n- [ ] 1.1 Implement the widget\n- [x] 1.2 (post-merge) Verify rollout Evidence: pipeline 99 green\n  continuation detail\n",
        "- [ ] 1.1 Implement the widget\n",
        "- [ ] 9.9 Implement the widget\n- [x] 1.2 (post-merge) Verify rollout Evidence: pipeline 99 green\n  continuation detail\n",
    ],
)
def test_task_add_remove_renumber_reword_change_fingerprint(mutated: str) -> None:
    assert sd._task_item_fingerprints(mutated) != sd._task_item_fingerprints(FILES["tasks.md"])


def test_post_merge_flag_recorded_as_bool() -> None:
    fp = sd._task_item_fingerprints(FILES["tasks.md"])
    assert fp[0][1] is False
    assert fp[1][1] is True


def test_design_digest_ignores_tasks_and_covers_specs() -> None:
    d1 = sd._design_files_digest(FILES)
    d2 = sd._design_files_digest(dict(FILES, **{"tasks.md": "- [x] changed"}))
    d3 = sd._design_files_digest(dict(FILES, **{"specs/widgets/spec.md": "changed scenario"}))
    assert d1 == d2
    assert d1 != d3


# ---------------------------------------------------------------------------
# Task 5.3: post-approval classification
# ---------------------------------------------------------------------------


def _approval() -> sd._DraftApproval:
    out = _status()
    assert out.approval is not None
    return out.approval


def _classify(ap: sd._DraftApproval, **kw: Any) -> sd._DraftStatus:
    kwargs: dict[str, Any] = {
        "current_design_digest": ap.design_digest,
        "current_tasks_fingerprint": ap.tasks_fingerprint,
    }
    kwargs.update(kw)
    return sd._classify_post_approval(ap, **kwargs)


def test_post_approval_unchanged_is_approved() -> None:
    assert _classify(_approval()) == "approved"


def test_post_approval_tick_only_change_stays_approved() -> None:
    ap = _approval()
    ticked = dict(
        FILES,
        **{
            "tasks.md": (
                "- [x] 1.1 Implement the widget Evidence: done\n"
                "- [x] 1.2 (post-merge) Verify rollout Evidence: newer proof\n"
                "  continuation detail\n"
            )
        },
    )
    fp = sd._task_item_fingerprints(ticked["tasks.md"])
    assert _classify(ap, current_tasks_fingerprint=fp) == sd._DraftStatus.APPROVED


def test_post_approval_operator_merged_design_edit_is_approved_supersession() -> None:
    assert (
        _classify(_approval(), current_design_digest="d" * 64, operator_merged=True) == "approved"
    )


def test_post_approval_operator_merged_invalid_change_is_approval_invalid() -> None:
    got = _classify(
        _approval(), current_design_digest="d" * 64, operator_merged=True, merged_result_valid=False
    )
    assert got == "approval_invalid"


def test_post_approval_non_pr_design_edit_is_design_changed() -> None:
    assert _classify(_approval(), current_design_digest="e" * 64, operator_merged=False) == (
        "design_changed"
    )


@pytest.mark.parametrize(
    "fp",
    [
        (("1.1", False, "0" * 64),),  # task removed / fingerprint shortened
        (("1.1", False, "0" * 64), ("1.2", True, "1" * 64), ("1.3", False, "2" * 64)),  # added
        (("1.1", False, "f" * 64), ("1.2", True, "1" * 64)),  # same-number rewrite
    ],
)
def test_post_approval_task_add_remove_reword_is_design_changed(
    fp: tuple[tuple[str, bool, str], ...],
) -> None:
    assert _classify(_approval(), current_tasks_fingerprint=fp) == "design_changed"


def test_post_approval_task_change_via_operator_merge_is_approved() -> None:
    fp = (("1.1", False, "0" * 64),)
    assert _classify(_approval(), current_tasks_fingerprint=fp, operator_merged=True) == "approved"


def test_post_approval_newer_content_digest_is_issue_changed() -> None:
    assert _classify(_approval(), latest_content_digest="9" * 64) == "issue_changed"


def test_post_approval_unaccepted_intake_is_issue_changed() -> None:
    assert _classify(_approval(), intake_accepted=False) == "issue_changed"


@pytest.mark.parametrize(
    "kw", [{"change_present": False}, {"change_archived": True}, {"current_design_digest": None}]
)
def test_post_approval_deleted_or_archived_is_design_missing(kw: dict[str, Any]) -> None:
    assert _classify(_approval(), **kw) == "design_missing"


# ---------------------------------------------------------------------------
# Task 5.2: idempotent recording and supersession
# ---------------------------------------------------------------------------


def test_record_first_approval_immutably() -> None:
    state: dict[str, Any] = {"schema": sd._SCHEMA, "approval": None}
    ap = _approval()
    out = sd._record_draft_design_status(state, ap, "2026-12-20T11:00:00Z")
    assert state["approval"] is None and "history" not in state
    assert out["approval"] == ap.to_dict()
    assert len(out["history"]) == 1
    assert out["design_status"] == "approved"


def test_record_same_merge_is_idempotent_and_keeps_first_timestamp() -> None:
    ap = _approval()
    once = sd._record_draft_design_status({}, ap, "2026-12-20T11:00:00Z")
    twice = sd._record_draft_design_status(once, ap, "2026-12-21T12:00:00Z")
    assert twice == once
    assert len(twice["history"]) == 1
    assert twice["history"][0]["recorded_at"] == "2026-12-20T11:00:00Z"
    assert twice["first_approved_at"] == "2026-12-20T11:00:00Z"


def test_record_operator_supersession_keeps_old_record_in_history() -> None:
    ap1 = _approval()
    pr2 = _pr(number=9, mergeCommit={"oid": SHA2}, mergedAt="2026-12-21T09:00:00Z")
    ap2_out = _status([pr2])
    ap2 = ap2_out.approval
    assert ap2 is not None and ap2.merge_sha == SHA2

    s1 = sd._record_draft_design_status({}, ap1, "2026-12-20T11:00:00Z")
    s2 = sd._record_draft_design_status(s1, ap2, "2026-12-21T11:00:00Z")
    assert s2["approval"]["merge_sha"] == SHA2
    assert len(s2["history"]) == 2
    assert s2["history"][0]["merge_sha"] == SHA
    assert s2["history"][1]["supersedes"] == SHA
    assert s2["first_approved_at"] == "2026-12-20T11:00:00Z"


def test_expected_branch_outside_prefix_matches_exact_branch() -> None:
    row = _pr(headRefName="custom-design-branch")
    out = _status(prs=[row], expected_branch="custom-design-branch")
    assert out.status is sd._DraftStatus.APPROVED
    assert out.pr_url == row["url"]
