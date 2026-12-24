from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from verdict.orchestration.deliver import DeliverPlan, ReviewEvidence
from verdict.orchestration.deliver_publish import CommandResult, find_open_pr


class RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], cwd: Path | None = None) -> CommandResult:
        self.calls.append(list(argv))
        if argv[:3] == ["gh", "pr", "list"]:
            return CommandResult(0, "[]")
        return CommandResult(0, "")


def _plan() -> DeliverPlan:
    return DeliverPlan(
        run_id="run-1",
        goal="goal",
        issue_number=7,
        base_branch="main",
        head_branch="verdict/issue-7",
        integration_commit="a" * 40,
        receipt_path=Path("receipt.json"),
        receipt_digest="sha256:r",
        events_digest="sha256:e",
        openspec_change=None,
        nodes=(),
        review=ReviewEvidence(
            status="PASS",
            reviewer="ocr",
            route_id="r",
            blocking=0,
            level="family",
            implementer_families=(),
            reviewer_family="x",
        ),
    )


def test_fork_origin_gh_lookup_always_targets_explicit_repository() -> None:
    runner = RecordingRunner()
    find_open_pr(_plan(), runner, repository="acme/widgets")
    gh_calls = [call for call in runner.calls if call[0] == "gh"]
    assert gh_calls
    assert all(
        "--repo" in call and call[call.index("--repo") + 1] == "acme/widgets" for call in gh_calls
    )
    assert not any("upstream" in arg for call in runner.calls for arg in call)
    assert not any(
        call[1:2] == ["label"] or "--add-label" in call or "merge:auto" in call for call in gh_calls
    )


def test_unsafe_repository_is_refused_before_github_call() -> None:
    runner = RecordingRunner()
    find_open_pr(_plan(), runner, repository="acme/../widgets;touch")
    assert not any(call[0] == "gh" for call in runner.calls)
