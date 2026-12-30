"""Tests for the production cross-family reviewer of the ready gate.

The review runner and the route source are fakes: no process, network, paid or
model call runs and no real home directory is touched.
"""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_deliver_service import PR_URL as DELIVER_PR_URL
from tests.test_deliver_service import _make_run as _deliver_make_run
from tests.test_deliver_service import _request as _deliver_request
from verdict import cli
from verdict.orchestration import deliver_review, deliver_service
from verdict.orchestration.contracts import ReviewFinding, ReviewResult
from verdict.orchestration.deliver_review import make_cross_family_reviewer
from verdict.orchestration.deliver_service import DeliverOutcome, DeliverStatus
from verdict.orchestration.ready_gate import CrossFamilyReviewRequest, NoCrossFamilyReviewerError

HEAD = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"
PR = "https://github.com/acme/repo/pull/77"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / ".verdict"))


class FakeSelector:
    """Stands in for the route source; nothing here is a live ladder."""


class FakeReviewRunner:
    def __init__(self, result: ReviewResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def review(self, **kwargs: Any) -> ReviewResult:
        self.calls.append(kwargs)
        return self.result


def _result(status: str = "PASS", route: str = "cx/gpt-5.5-low", **kw: Any) -> ReviewResult:
    return ReviewResult(status=status, reviewer="open-code-review", route_id=route, **kw)


def _reviewer(
    tmp_path: Path, result: ReviewResult
) -> tuple[Any, FakeReviewRunner, list[FakeSelector]]:
    runner = FakeReviewRunner(result)
    selectors: list[FakeSelector] = []

    def source() -> Any:
        selector = FakeSelector()
        selectors.append(selector)
        return selector

    def factory(selector: Any) -> Any:
        assert selector is selectors[-1]
        return runner

    reviewer = make_cross_family_reviewer(
        repo=tmp_path / "repo",
        out_dir=tmp_path / "out",
        selector_source=source,
        reviewer_factory=factory,
    )
    return reviewer, runner, selectors


def _request(*families: str) -> CrossFamilyReviewRequest:
    return CrossFamilyReviewRequest(HEAD, "main", PR, frozenset(families))


def test_cross_family_route_is_chosen_and_range_is_reviewed(tmp_path: Path) -> None:
    reviewer, runner, selectors = _reviewer(tmp_path, _result())
    result = reviewer(_request("claude"))
    assert result.passed
    assert len(selectors) == 1
    (call,) = runner.calls
    assert call["base_ref"] == "main"
    assert call["head_ref"] == HEAD
    assert call["repo"] == tmp_path / "repo"
    assert call["exclude_families"] == frozenset({"claude"})
    assert call["exclude_routes"] == frozenset()


def test_every_excluded_family_is_passed_to_the_review(tmp_path: Path) -> None:
    reviewer, runner, _ = _reviewer(tmp_path, _result(route="cx/gpt-5.5-low"))
    reviewer(_request("claude", "gemini"))
    assert runner.calls[0]["exclude_families"] == frozenset({"claude", "gemini"})


def test_reviewer_route_in_an_excluded_family_is_never_accepted(tmp_path: Path) -> None:
    reviewer, _, _ = _reviewer(tmp_path, _result(route="cc/claude-sonnet-5-5"))
    with pytest.raises(NoCrossFamilyReviewerError):
        reviewer(_request("claude"))


def test_no_admissible_route_raises(tmp_path: Path) -> None:
    result = _result(status="ERROR", route="", detail="no independent reviewer eligible")
    reviewer, _, _ = _reviewer(tmp_path, result)
    with pytest.raises(NoCrossFamilyReviewerError):
        reviewer(_request("claude"))


def test_no_recorded_implementer_family_raises_without_reviewing(tmp_path: Path) -> None:
    reviewer, runner, selectors = _reviewer(tmp_path, _result())
    with pytest.raises(NoCrossFamilyReviewerError):
        reviewer(_request())
    assert runner.calls == []
    assert selectors == []


@pytest.mark.parametrize(
    "detail", ["review skipped: no items reviewed", "review skipped: no items selected"]
)
def test_skipped_or_empty_review_is_an_error_never_a_pass(tmp_path: Path, detail: str) -> None:
    reviewer, _, _ = _reviewer(tmp_path, _result(status="ERROR", detail=detail))
    result = reviewer(_request("claude"))
    assert result.status == "ERROR"
    assert not result.passed
    assert detail in result.detail


def test_pass_without_a_reviewer_route_is_an_error(tmp_path: Path) -> None:
    reviewer, _, _ = _reviewer(tmp_path, _result(route=""))
    result = reviewer(_request("claude"))
    assert result.status == "ERROR"
    assert not result.passed


def test_pass_with_lost_findings_is_an_error(tmp_path: Path) -> None:
    reviewer, _, _ = _reviewer(tmp_path, _result(findings_lost=1))
    result = reviewer(_request("claude"))
    assert result.status == "ERROR"
    assert not result.passed


def test_pass_with_blocking_finding_is_an_error(tmp_path: Path) -> None:
    finding = ReviewFinding("high", "bug", "a.py", 1, "broken")
    reviewer, _, _ = _reviewer(tmp_path, _result(findings=(finding,)))
    assert not reviewer(_request("claude")).passed


def test_failed_review_is_returned_as_failed(tmp_path: Path) -> None:
    finding = ReviewFinding("critical", "bug", "a.py", 1, "broken")
    reviewer, _, _ = _reviewer(tmp_path, _result(status="FAIL", findings=(finding,)))
    result = reviewer(_request("claude"))
    assert result.status == "FAIL"
    assert not result.passed


def test_selector_is_built_lazily(tmp_path: Path) -> None:
    calls: list[int] = []

    def source() -> Any:
        calls.append(1)
        return FakeSelector()

    make_cross_family_reviewer(repo=tmp_path, out_dir=tmp_path / "out", selector_source=source)
    assert calls == []


def test_production_defaults_reuse_the_open_code_reviewer(tmp_path: Path) -> None:
    factory = deliver_review._open_code_reviewer_factory("http://gw.invalid:1/", tmp_path / "out")
    built = factory(FakeSelector())  # type: ignore[arg-type]
    assert isinstance(built, deliver_review.OpenCodeReviewer)


def test_deliver_command_passes_the_reviewer_to_deliver_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = object()
    built: list[dict[str, Any]] = []

    def fake_make(**kwargs: Any) -> Any:
        built.append(kwargs)
        return sentinel

    seen: list[dict[str, Any]] = []

    def fake_deliver(request: Any, **kwargs: Any) -> DeliverOutcome:
        seen.append(kwargs)
        return DeliverOutcome(status=DeliverStatus.DELIVERED, pr_url=PR)

    monkeypatch.setattr(deliver_review, "make_cross_family_reviewer", fake_make)
    monkeypatch.setattr(deliver_service, "deliver_run", fake_deliver)
    monkeypatch.setattr(cli.sys, "argv", ["verdict", "deliver", str(tmp_path), "--issue", "9"])
    cli.main()
    assert seen[0]["reviewer"] is sentinel
    assert len(built) == 1
    assert built[0]["out_dir"] == tmp_path / "deliver-review"


def test_error_helper_requires_the_review_result() -> None:
    """Every caller already has a result, so the helper has no ``None`` fallback branch."""
    parameter = inspect.signature(deliver_review._error).parameters["result"]
    assert parameter.default is inspect.Parameter.empty
    assert "is None" not in inspect.getsource(deliver_review._error)
    replaced = deliver_review._error("blocked", ReviewResult("PASS", "ocr", "gm/gemini-3"))
    assert replaced.status == "ERROR"
    assert replaced.detail == "blocked"
    assert replaced.route_id == "gm/gemini-3"


# --- deliver-hands-off section 2: revalidation in a detached review worktree ---


def _real_git_repo_with_two_commits(tmp_path: Path) -> tuple[Path, str, str]:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "t@example.org"],
        ["git", "config", "user.name", "Test"],
    ):
        subprocess.run(["git", "-C", str(repo), *argv[1:]], check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    sha_a = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "b.py").write_text("y = 2\n")
    subprocess.run(["git", "-C", str(repo), "add", "b.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "repair"], check=True)
    sha_b = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    return repo, sha_a, sha_b


def _git_real_gh_stub_runner(head_sha: str, gh_calls: list[list[str]]):
    from verdict.orchestration.deliver_publish import CommandResult, run_command

    def runner(argv: Any, cwd: Any) -> CommandResult:
        call = [str(a) for a in argv]
        if call and call[0] == "git":
            # Real git execution: real detached worktree checkout and removal.
            return run_command(call, cwd)
        gh_calls.append(call)
        if call[:3] == ["gh", "pr", "view"]:
            return CommandResult(0, json.dumps({"headRefOid": head_sha}))
        if call[:2] == ["gh", "api"] and "/check-runs" in call[2]:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "total_count": 1,
                        "check_runs": [
                            {
                                "name": "ci",
                                "status": "completed",
                                "conclusion": "success",
                                "head_sha": head_sha,
                            }
                        ],
                    }
                ),
            )
        if call[:2] == ["gh", "api"] and call[2].endswith("/status"):
            return CommandResult(
                0, json.dumps({"state": "success", "total_count": 0, "sha": head_sha})
            )
        return CommandResult(1, "", "unexpected gh call in revalidation test")

    return runner


def test_revalidation_reviews_the_repair_head_not_the_integration_commit(tmp_path: Path) -> None:
    from dataclasses import replace as _replace

    from verdict.orchestration import deliver_service as _ds

    repo, sha_a, sha_b = _real_git_repo_with_two_commits(tmp_path)
    assert sha_a != sha_b
    run_dir = _deliver_make_run(tmp_path)
    plan = _ds.plan_delivery(_deliver_request(run_dir))
    assert isinstance(plan, _ds.DeliverPlan)
    plan = _replace(plan, integration_commit=sha_a)

    gh_calls: list[list[str]] = []
    review_dirs: list[Path] = []
    real_heads_in_review: list[str] = []

    def reviewer(req: CrossFamilyReviewRequest) -> ReviewResult:
        assert req.repo is not None
        wt = Path(req.repo)
        review_dirs.append(wt)
        # Path layout <home>/repos/<key>/deliver/<run id>/<attempt id>/review/worktree.
        assert wt.name == "worktree" and wt.parent.name == "review"
        assert wt.parent.parent.parent.name == plan.run_id
        out = subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        real_heads_in_review.append(out)
        heads = {"head_at_start": out, "head_at_end": out}
        return ReviewResult("PASS", "ocr", "cx/gpt-5.5", attempts=({"status": "PASS", **heads},))

    home = tmp_path / "vh"
    ev, retained = _ds.revalidate_head(
        plan,
        pr_url=DELIVER_PR_URL,
        head_sha=sha_b,
        origin_root=repo,
        home=home,
        repository="acme/widgets",
        repository_key="acme-widgets-test",
        reviewer=reviewer,
        runner=_git_real_gh_stub_runner(sha_b, gh_calls),
        deadline_s=5.0,
        holder_scan=lambda _p: False,
    )
    assert ev.passed is True and ev.head_sha == sha_b
    assert ev.checks and all(c["conclusion"] == "success" for c in ev.checks)
    assert retained == ()
    assert real_heads_in_review == [sha_b]  # reviewed exact repair head, not integration commit
    assert len(review_dirs) == 1 and not review_dirs[0].exists()  # real worktree removed
    # Checks collected for repair sha_b only, never integration sha_a.
    api_calls = [c[2] for c in gh_calls if len(c) >= 3 and c[:2] == ["gh", "api"]]
    assert api_calls and all(f"/commits/{sha_b}/" in url for url in api_calls)
    assert not any(f"/commits/{sha_a}/" in url for url in api_calls)
    # Never marks or touches PR during revalidation.
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in gh_calls)


def test_unfetchable_head_ends_head_moved_without_review(tmp_path: Path) -> None:
    from dataclasses import replace as _replace

    from verdict.orchestration import deliver_service as _ds
    from verdict.orchestration.ready_gate import PrReadyReason

    repo, sha_a, _sha_b = _real_git_repo_with_two_commits(tmp_path)
    run_dir = _deliver_make_run(tmp_path)
    plan = _ds.plan_delivery(_deliver_request(run_dir))
    assert isinstance(plan, _ds.DeliverPlan)
    plan = _replace(plan, integration_commit=sha_a)
    missing_sha = "e" * 40

    gh_calls: list[list[str]] = []
    review_calls: list[CrossFamilyReviewRequest] = []

    def reviewer(req: CrossFamilyReviewRequest) -> ReviewResult:
        review_calls.append(req)
        return ReviewResult("PASS", "ocr", "cx/gpt-5.5")

    home = tmp_path / "vh"
    ev, retained = _ds.revalidate_head(
        plan,
        pr_url=DELIVER_PR_URL,
        head_sha=missing_sha,
        origin_root=repo,
        home=home,
        repository="acme/widgets",
        repository_key="acme-widgets-test",
        reviewer=reviewer,
        runner=_git_real_gh_stub_runner(missing_sha, gh_calls),
        deadline_s=5.0,
        holder_scan=lambda _p: False,
    )
    assert ev.passed is False
    assert ev.reason is PrReadyReason.HEAD_MOVED
    assert ev.reason.value == "head_moved"
    assert review_calls == []  # no review run when head cannot be checked out
    assert gh_calls == []  # no checks collected either
    assert retained == ()
    # No leftover review worktree directories or git worktree registrations remain.
    assert not any(p.name == "worktree" and p.is_dir() for p in home.glob("**/*"))
    wt_list = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert missing_sha not in wt_list


@pytest.mark.parametrize("capacity", [(), ("subscription",)])
def test_gateway_selector_source_threads_capacity_to_build_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: tuple[str, ...]
) -> None:
    import verdict.credentials_store as creds
    import verdict.orchestration.eligibility_report as elig

    seen: list[dict[str, Any]] = []

    def fake_build_selector(*args: Any, **kwargs: Any) -> Any:
        seen.append({"args": args, "kwargs": kwargs})
        return object()

    monkeypatch.setattr(creds, "resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(elig, "build_selector", fake_build_selector)
    kwargs: dict[str, Any] = {
        "repo": tmp_path / "repo",
        "out_dir": tmp_path / "out",
        "gateway": "http://gateway.invalid",
        "reviewer_factory": lambda _selector: FakeReviewRunner(_result()),
    }
    if capacity:
        kwargs["capacity"] = capacity
    reviewer = make_cross_family_reviewer(**kwargs)
    reviewer(_request("claude"))
    assert len(seen) == 1
    assert seen[0]["kwargs"].get("capacity") == capacity
