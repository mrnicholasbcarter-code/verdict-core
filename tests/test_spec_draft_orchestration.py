"""End-to-end orchestration tests for ``spec_draft._draft_spec`` and SPECIFY port wiring."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_spec_draft_gates import ACCEPT, _valid_texts
from verdict.intake import EligibilityResult
from verdict.intake_record import VerifiedIntake
from verdict.orchestration import spec_draft as sd
from verdict.orchestration.contracts import ReviewResult
from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.controller import NotInstalled
from verdict.story_lifecycle.machine import StoryEvent
from verdict.story_run import build_ports

REPO = "acme/widgets"
ISSUE = 42
DIGEST = "c" * 64


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    (root / "openspec" / "changes").mkdir(parents=True)
    (root / "openspec" / "changes" / ".keep").write_text("", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


def _entry(labels: tuple[str, ...] = ("size:S",), status: str = "accepted") -> VerifiedIntake:
    return VerifiedIntake(
        1,
        REPO,
        ISSUE,
        status,
        "a" * 64,
        {
            "content_digest": DIGEST,
            "issue_updated_at": "2026-12-24T00:00:00Z",
            "operator": {"login": "octo", "id": 7},
            "title": "Add Widget Reuse",
            "labels": list(labels),
            "sections": {
                "goal": "Make widgets reusable.",
                "outcome": "Widget check passes.",
                "acceptance_check": ACCEPT,
            },
        },
    )


def _resolver(path: Path) -> RepositoryIdentity:
    return RepositoryIdentity(Path(path), "acme", "widgets")


def _recheck(entry: VerifiedIntake) -> Any:
    def _run(
        repository: str, issue: int, *, home: Path, root: Path, expected: Any, authorize: Any
    ) -> EligibilityResult:
        authorize(entry)
        return EligibilityResult("eligible", entry=entry)

    return _run


def _bundle() -> sd._DraftBundle:
    b, p = sd._parse_draft_output(json.dumps(_valid_texts()))
    assert b is not None and p is None
    return b


def _validator_ok(argv: list[str], cwd: Path) -> Any:
    return SimpleNamespace(returncode=0, stdout="ok", stderr="")


def _pass_review(route: str, bundle: sd._DraftBundle) -> ReviewResult:
    return ReviewResult(status="PASS", reviewer="ocr", route_id=route, findings=[])


def _base_kwargs(entry: VerifiedIntake) -> dict[str, Any]:
    return {
        "resolver": _resolver,
        "verifier": lambda *a, **k: entry,
        "recheck": _recheck(entry),
        "base_ref": "main",
        "validator_runner": _validator_ok,
        "reviewer_candidates": ["cx/gpt-6-luna", "cc/claude-sonnet-4"],
        "selection": "cx/gpt-6.3",
    }


def test_unverified_intake_short_circuits_before_model_call(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry(status="intake_not_accepted")
    calls: list[str] = []

    def draft(prompt: str, budget: Any) -> Any:
        calls.append(prompt)
        return _bundle(), None

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.INTAKE_UNVERIFIED
    assert calls == []
    assert not (tmp_path / "home" / "spec-drafts").exists()


def test_size_label_refusal_short_circuits_without_spending_attempt(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry(labels=("size:XL",))
    calls: list[str] = []

    def draft(prompt: str, budget: Any) -> Any:
        calls.append(prompt)
        return _bundle(), None

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.SIZE_NOT_DRAFTED
    assert calls == []
    assert not (tmp_path / "home" / "spec-drafts").exists()


def test_eligibility_recheck_failure_stops_before_reservation(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    calls: list[str] = []

    def bad_recheck(*a: Any, authorize: Any, **k: Any) -> EligibilityResult:
        return EligibilityResult("blocked", reason="issue_changed", detail="issue_changed")

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=lambda p, b: (calls.append(p), (_bundle(), None))[1],
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        **{**_base_kwargs(entry), "recheck": bad_recheck},
    )
    assert out.status is sd._DraftStatus.LIVE_CHECK_FAILED and calls == []


def test_existing_change_on_base_refused_before_model_call(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cid = sd._change_id_for(ISSUE, "Add Widget Reuse")
    cdir = repo / "openspec" / "changes" / cid
    cdir.mkdir(parents=True)
    (cdir / "proposal.md").write_text("existing\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "existing change")
    entry = _entry()
    calls: list[str] = []

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=lambda p, b: (calls.append(p), (_bundle(), None))[1],
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.CHANGE_EXISTS and calls == []


def test_attempt_cap_refuses_fourth_run_without_more_model_calls(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    calls: list[str] = []

    def draft(prompt: str, budget: Any) -> Any:
        calls.append(prompt)
        return None, sd._DraftOutcome(sd._DraftStatus.DRAFT_UNPARSEABLE, "bad json")

    for _ in range(3):
        out = sd._draft_spec(
            root=repo,
            home=home,
            issue=ISSUE,
            draft_call=draft,
            builder_call=lambda b: '{"blocking": []}',
            reviewer_call=_pass_review,
            **_base_kwargs(entry),
        )
        assert out.status is sd._DraftStatus.DRAFT_UNPARSEABLE
    spent = len(calls)
    assert spent > 0

    fourth = sd._draft_spec(
        root=repo,
        home=home,
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        **_base_kwargs(entry),
    )
    assert fourth.status is sd._DraftStatus.ATTEMPTS_EXHAUSTED
    assert len(calls) == spent


def test_happy_path_zero_revisions_runs_three_validators_and_cross_family_review(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    v_calls: list[list[str]] = []
    review_routes: list[str] = []
    prompts: list[str] = []

    def validator(argv: list[str], cwd: Path) -> Any:
        v_calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def draft(prompt: str, budget: Any) -> Any:
        prompts.append(prompt)
        return _bundle(), None

    def review(route: str, bundle: sd._DraftBundle) -> ReviewResult:
        review_routes.append(route)
        return _pass_review(route, bundle)

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=review,
        **{**_base_kwargs(entry), "validator_runner": validator},
    )
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL and out.pr_url == ""
    assert "draft_verified" in out.detail
    assert len(prompts) == 1 and "<<<ISSUE-DATA-" in prompts[0]
    assert len(v_calls) == 3  # openspec strict, vendored validator, open-tasks check
    assert review_routes == ["cc/claude-sonnet-4"]  # gpt drafter family excluded
    assert not list((tmp_path / "home").rglob("proposal.md"))  # scratch removed


def test_one_revision_needed_then_clean_pass(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    prompts: list[str] = []
    builder_answers = iter(['{"blocking": ["Which queue?"]}', '{"blocking": []}'])

    def draft(prompt: str, budget: Any) -> Any:
        prompts.append(prompt)
        return _bundle(), None

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: next(builder_answers),
        reviewer_call=_pass_review,
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert len(prompts) == 2 and "<<<GATE-FEEDBACK-" in prompts[1]
    assert "Which queue?" in prompts[1]


def test_max_revisions_exceeded_stops_without_publishing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    prompts: list[str] = []
    published: list[Any] = []

    def draft(prompt: str, budget: Any) -> Any:
        prompts.append(prompt)
        return _bundle(), None

    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=draft,
        builder_call=lambda b: '{"blocking": ["Still unresolved"]}',
        reviewer_call=_pass_review,
        publish=True,
        publisher=lambda **kw: published.append(kw),
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.BUILDER_BLOCKED
    assert len(prompts) == 3  # initial + 2 revisions, third never requested
    assert published == []


def test_no_independent_reviewer_returns_named_status(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    review_calls: list[str] = []
    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=lambda p, b: (_bundle(), None),
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=lambda r, b: review_calls.append(r),
        **{**_base_kwargs(entry), "reviewer_candidates": ["cx/gpt-6-luna", "cx/gpt-5.5"]},
    )
    assert out.status is sd._DraftStatus.NO_INDEPENDENT_REVIEWER
    assert review_calls == []


def test_publish_true_delegates_to_publisher_for_draft_pr_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    seen: list[dict[str, Any]] = []

    def fake_pub(**kwargs: Any) -> sd._DraftOutcome:
        worktree = Path(kwargs["worktree"])
        assert (worktree / "openspec" / "changes" / kwargs["change_id"] / "proposal.md").is_file()
        seen.append(kwargs)
        return sd._DraftOutcome(
            sd._DraftStatus.AWAITING_APPROVAL,
            "draft design PR open",
            pr_url="https://github.com/acme/widgets/pull/99",
        )

    monkeypatch.setattr(sd, "_publish_spec_draft_via_delivery", fake_pub)
    out = sd._draft_spec(
        root=repo,
        home=tmp_path / "home",
        issue=ISSUE,
        draft_call=lambda p, b: (_bundle(), None),
        builder_call=lambda b: '{"blocking": []}',
        reviewer_call=_pass_review,
        publish=True,
        base_plan=SimpleNamespace(issue_number=ISSUE),
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.AWAITING_APPROVAL
    assert out.pr_url == "https://github.com/acme/widgets/pull/99"
    assert len(seen) == 1
    kw = seen[0]
    assert set(kw) == {
        "base_plan",
        "worktree",
        "change_id",
        "branch",
        "title",
        "body",
        "repository",
        "runner",
        "push_runner",
    }
    assert callable(kw["push_runner"])
    assert kw["branch"].startswith("verdict/spec-issue-42-")
    assert "Refs #42" in kw["body"] and "closes #" not in kw["body"].lower()


def _ctx(repo: Path) -> Any:
    from verdict.story_lifecycle.budget import budget_fields
    from verdict.story_lifecycle.lease import StoryLease
    from verdict.story_lifecycle.ledger import StageLedger

    home = repo.parent / f"lease-{time.time_ns()}"
    ledger = StageLedger(home, "story-spec-draft")
    lease = StoryLease.acquire(ledger, ttl_seconds=30)
    lease.append(
        "story_bound", budget_fields({"specify": 3}, story_started_at=0.0, wall_seconds=9e9)
    )
    return SimpleNamespace(
        identity=SimpleNamespace(repository=REPO),
        repository=repo,
        issue=ISSUE,
        lease=lease,
        ledger=ledger,
        clock=time.time,
    )


def test_build_ports_default_and_boundary_unchanged_and_wired_port(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()

    default_ports = build_ports(ISSUE, home=home, root=repo)
    assert isinstance(default_ports.specify, NotInstalled)

    boundary = build_ports(ISSUE, home=home, root=repo, intake_checked_specify=True)
    assert boundary.specify is not None and not isinstance(boundary.specify, NotInstalled)

    # Incomplete injected dependencies refuse cleanly with a BLOCK StageResult.
    partial = build_ports(
        ISSUE,
        home=home,
        root=repo,
        intake_checked_specify=True,
        specify_draft={"draft_call": object()},
    )
    blocked = partial.specify(_ctx(repo)) if partial.specify else None
    assert blocked is not None and blocked.event is StoryEvent.BLOCK
    assert "spec_draft_dependencies_missing" in blocked.evidence["reason"]

    deps = {
        "draft_call": lambda p, b: (_bundle(), None),
        "builder_call": lambda b: '{"blocking": []}',
        "reviewer_call": _pass_review,
        "publish": True,
        "publisher": lambda **kw: sd._DraftOutcome(
            sd._DraftStatus.AWAITING_APPROVAL,
            "open",
            pr_url="https://github.com/acme/widgets/pull/7",
        ),
        **_base_kwargs(entry),
    }
    wired = build_ports(
        ISSUE, home=home, root=repo, intake_checked_specify=True, specify_draft=deps
    )
    result = wired.specify(_ctx(repo)) if wired.specify else None
    assert result is not None and result.event is StoryEvent.DESIGN_STARTED
    assert result.evidence["pr_url"] == "https://github.com/acme/widgets/pull/7"
    assert result.evidence["draft_status"] == "awaiting_approval"


def test_route_unavailable_preflight_does_not_reserve_draft_attempt(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    entry = _entry()
    home = tmp_path / "home"

    def unavailable(_goal: str) -> dict[str, Any]:
        raise RuntimeError("route_unavailable:no_non_metered_frontier")

    for _ in range(4):
        out = sd._draft_spec(
            root=repo,
            home=home,
            issue=ISSUE,
            clock=lambda: 100.0,
            live_factory=unavailable,
            **_base_kwargs(entry),
        )
        assert out.status is sd._DraftStatus.ROUTE_UNAVAILABLE

    state_dir = sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST)
    after_route_failures = sd._read_draft_state(state_dir)
    assert after_route_failures is not None
    assert after_route_failures.attempts == ()

    seen_attempts: list[int] = []

    def model_failure(_prompt: str, _budget: Any) -> tuple[Any, Any]:
        state = sd._read_draft_state(state_dir)
        assert state is not None
        seen_attempts.append(len(state.attempts))
        return None, sd._DraftOutcome(sd._DraftStatus.SHAPE_INVALID, "bad draft")

    live = {
        "draft_call": model_failure,
        "builder_call": lambda _b: '{"blocking": []}',
        "reviewer_call": _pass_review,
        "reviewer_candidates": ["cx/gpt-6-luna"],
        "selection": "cx/gpt-6.3",
        "publish": False,
    }
    out = sd._draft_spec(
        root=repo,
        home=home,
        issue=ISSUE,
        clock=lambda: 100.0,
        live_factory=lambda _goal: live,
        **_base_kwargs(entry),
    )
    assert out.status is sd._DraftStatus.SHAPE_INVALID
    assert seen_attempts and set(seen_attempts) == {1}
    state = sd._read_draft_state(state_dir)
    assert state is not None and len(state.attempts) == 1


def test_builder_missing_after_real_draft_remains_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    deps = _base_kwargs(entry)
    deps["live_factory"] = lambda goal: {"draft_call": lambda *_: (_bundle(), None)}
    result = sd._make_specify_draft_port(home=home, deps=deps)(_ctx(repo))
    assert result and result.evidence["reason"] == "route_unavailable:no builder callable"
    assert result.charge_budget
    state = sd._read_draft_state(sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST))
    assert state and len(state.attempts) == 1


def test_missing_reviewer_preflight_is_not_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()

    def unavailable(goal: str) -> None:
        raise RuntimeError("no_cross_family_reviewer")

    deps = dict(_base_kwargs(entry), live_factory=unavailable)
    result = sd._make_specify_draft_port(home=home, deps=deps)(_ctx(repo))
    assert result and result.evidence["draft_status"] == "no_independent_reviewer"
    assert not result.charge_budget
    state = sd._read_draft_state(sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST))
    assert state and not state.attempts


def test_base_ref_unavailable_preflight_is_not_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    deps = dict(
        _base_kwargs(entry),
        base_ref="missing-base-ref",
        live_factory=lambda _goal: pytest.fail("live factory must not run"),
    )
    result = sd._make_specify_draft_port(home=home, deps=deps)(_ctx(repo))
    assert result and result.evidence["draft_status"] == "live_check_failed"
    assert "base_ref_unavailable" in result.evidence["reason"]
    assert not result.charge_budget
    state = sd._read_draft_state(sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST))
    assert state is None or not state.attempts


def test_no_independent_reviewer_after_model_remains_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    live = {
        "draft_call": lambda *_: (_bundle(), None),
        "builder_call": lambda _b: '{"blocking": []}',
        "reviewer_call": _pass_review,
        "reviewer_candidates": [],
        "selection": "cx/gpt-6.3",
        "publish": False,
    }
    deps = dict(_base_kwargs(entry), live_factory=lambda _goal: live)
    result = sd._make_specify_draft_port(home=home, deps=deps)(_ctx(repo))
    assert result and result.evidence["draft_status"] == "no_independent_reviewer"
    assert result.charge_budget
    state = sd._read_draft_state(sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST))
    assert state and len(state.attempts) == 1


def test_live_check_failed_after_model_remains_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()

    def builder_failure(_bundle: sd._DraftBundle) -> str:
        raise RuntimeError("builder exploded")

    live = {
        "draft_call": lambda *_: (_bundle(), None),
        "builder_call": builder_failure,
        "reviewer_call": _pass_review,
        "selection": "cx/gpt-6.3",
        "publish": False,
    }
    deps = dict(_base_kwargs(entry), live_factory=lambda _goal: live)
    result = sd._make_specify_draft_port(home=home, deps=deps)(_ctx(repo))
    assert result and result.evidence["draft_status"] == "live_check_failed"
    assert result.charge_budget
    state = sd._read_draft_state(sd._issue_state_dir(home, entry.repository, ISSUE, DIGEST))
    assert state and len(state.attempts) == 1


def test_boundary_port_intake_failure_is_not_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    port = sd.make_specify_boundary_port(home=home, verifier=lambda *a, **k: None)
    result = port(_ctx(repo))
    assert result and result.event is StoryEvent.BLOCK
    assert result.evidence["draft_status"] == "intake_unverified"
    assert not result.charge_budget


def test_boundary_port_size_failure_is_not_charged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry(labels=("size:XL",))
    port = sd.make_specify_boundary_port(home=home, verifier=lambda *a, **k: entry)
    result = port(_ctx(repo))
    assert result and result.event is StoryEvent.BLOCK
    assert result.evidence["draft_status"] == "size_not_drafted"
    assert not result.charge_budget


def test_specify_port_builder_blocked_does_not_cache_design_pr_effect(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    calls = 0

    def draft_call(*_args: Any) -> tuple[Any, Any]:
        nonlocal calls
        calls += 1
        return _bundle(), None

    deps = _base_kwargs(entry)
    deps["draft_call"] = draft_call
    deps["builder_call"] = lambda _b: '{"blocking": ["missing fixture"]}'
    deps["reviewer_call"] = _pass_review
    deps["publish"] = True
    ctx = _ctx(repo)
    port = sd._make_specify_draft_port(home=home, deps=deps)

    first = port(ctx)
    assert first and first.event is StoryEvent.BLOCK
    assert first.evidence["draft_status"] == "builder_blocked"
    first_calls = calls
    assert first_calls > 0
    assert not any(
        e.kind == "intent" and e.fields.get("effect_kind") == "design_pr"
        for e in ctx.lease.ledger.fold()
    )

    second = port(ctx)
    assert second and second.event is StoryEvent.BLOCK
    assert second.evidence["draft_status"] == "builder_blocked"
    assert calls > first_calls


def test_specify_port_ambiguous_publish_does_not_replay(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    entry = _entry()
    pub_calls = 0

    def flaky_publisher(**_kwargs: Any) -> sd._DraftOutcome:
        nonlocal pub_calls
        pub_calls += 1
        raise RuntimeError("network lost after PR create")

    deps = _base_kwargs(entry)
    deps["draft_call"] = lambda *_: (_bundle(), None)
    deps["builder_call"] = lambda _b: '{"blocking": []}'
    deps["reviewer_call"] = _pass_review
    deps["publish"] = True
    deps["publisher"] = flaky_publisher
    ctx = _ctx(repo)
    port = sd._make_specify_draft_port(home=home, deps=deps)

    first = port(ctx)
    assert first and first.event is StoryEvent.BLOCK
    assert pub_calls == 1
    assert any(
        e.kind == "intent" and e.fields.get("effect_kind") == "design_pr"
        for e in ctx.lease.ledger.fold()
    )

    second = port(ctx)
    assert second and second.event is StoryEvent.BLOCK
    assert second.evidence["reason"] == "creation_unconfirmed:effect_unconfirmed"
    assert pub_calls == 1
