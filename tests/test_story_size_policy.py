"""Limits from the verified size label: chosen once, at binding, and never refilled."""

from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.test_story_lifecycle_budget_integration import DIGEST, STORY_ID, FakeIntake, Harness
from verdict.orchestration import spec_draft as sd
from verdict.repository_identity import RepositoryIdentity
from verdict.story_lifecycle.budget import restore_budget
from verdict.story_lifecycle.controller import advance
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import StoryState
from verdict.story_lifecycle.size_policy import (
    LEGACY_DRAFT_LIMITS,
    bound_draft_limits,
    story_policy,
)

REPO = "acme/widgets"


class LabelledIntake(FakeIntake):
    def __init__(self, *labels: str) -> None:
        super().__init__()
        self.labels = ["type/story", *labels]

    def verify_intake(self, repository: str, issue: int) -> dict[str, Any]:
        return {**super().verify_intake(repository, issue), "labels": self.labels}


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    identity = RepositoryIdentity(repo, "Acme", "Project")
    ledger = StageLedger(home / "repos" / identity.key / "lifecycle", STORY_ID)
    return Harness(tmp_path, home, repo, FakeIntake(), ledger, [1_000.0])


def bind(harness: Harness, *labels: str, **ports: Any) -> dict[str, Any]:
    harness.intake = LabelledIntake(*labels)
    advance(harness.repo, 42, ports=harness.ports(**{"bind_policy": story_policy, **ports}))
    return next(e.fields for e in harness.ledger.fold() if e.kind == "story_bound")


@pytest.mark.parametrize(
    ("labels", "revisions", "execute"),
    [
        (("size:XS",), 3, 8),
        (("size:S",), 5, 15),
        (("size:M",), 8, 25),
        (("size:L",), 12, 40),
        ((), 5, 25),
        (("Size:m ",), 8, 25),
    ],
)
def test_a_new_story_is_bound_with_limits_for_its_size(
    harness: Harness, labels: tuple[str, ...], revisions: int, execute: int
) -> None:
    fields = bind(harness, *labels)
    assert fields["ceilings"]["execute"] == execute
    assert fields["ceilings"]["specify"] == 10
    assert fields["ceilings"]["repair_attempts"] == 2
    assert fields["wall_seconds"] == 48 * 3600
    assert fields["draft"] == {
        "attempts": 10,
        "revisions": revisions,
        "calls": 24,
        "wall_seconds": 7200.0,
    }


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (("size:XL",), "needs_splitting"),
        (("size:XL", "size:S"), "needs_splitting"),
        (("size:S", "size:M"), "ambiguous_size"),
        (("size:huge",), "ambiguous_size"),
    ],
)
def test_an_unusable_size_is_refused_before_anything_is_written(
    harness: Harness, labels: tuple[str, ...], reason: str
) -> None:
    started: list[str] = []
    with pytest.raises(ValueError, match=reason):
        bind(harness, *labels, start_run=started.append)
    assert started == []
    assert harness.ledger.fold() == []
    assert not list(harness.home.rglob("binding.json"))


def test_missing_label_evidence_is_refused(harness: Harness) -> None:
    with pytest.raises(ValueError, match="intake_malformed"):
        advance(harness.repo, 42, ports=harness.ports(bind_policy=story_policy))
    assert harness.ledger.fold() == []


def test_an_older_ledger_keeps_its_limits_deadline_and_bytes(harness: Harness) -> None:
    advance(harness.repo, 42, ports=harness.ports())  # bound before sized limits existed
    before = harness.ledger.path.read_bytes()
    old = restore_budget(harness.ledger)

    harness.intake = LabelledIntake("size:L")
    advance(
        harness.repo,
        42,
        ports=harness.ports(bind_policy=story_policy, budget_ceilings={"execute": 999}),
    )
    assert harness.ledger.path.read_bytes().startswith(before)
    now = restore_budget(harness.ledger)
    assert (now.remaining, now.deadline) == (old.remaining, old.deadline)
    assert now.remaining["execute"] == 10
    assert bound_draft_limits(harness.ledger.fold()) == LEGACY_DRAFT_LIMITS


def test_relabelling_a_bound_story_changes_nothing(harness: Harness) -> None:
    bind(harness, "size:XS")
    harness.intake = LabelledIntake("size:L")
    advance(harness.repo, 42, ports=harness.ports(bind_policy=story_policy))
    assert restore_budget(harness.ledger).remaining["execute"] == 8


def test_specify_attempts_and_the_story_deadline_fail_closed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[int] = []
    ports: dict[str, Any] = {"bind_policy": story_policy, "specify": lambda _ctx: ran.append(1)}
    fields = bind(harness, "size:S", **ports)
    harness.clock_value[0] = fields["story_started_at"] + 1
    for _ in range(11):  # research, then ten attempts
        result = advance(harness.repo, 42, ports=harness.ports(**ports))
    assert (len(ran), result.state) == (10, StoryState.SPECIFY)
    assert advance(harness.repo, 42, ports=harness.ports(**ports)).state is StoryState.FAILED
    assert len(ran) == 10


def test_nothing_is_dispatched_at_the_48_hour_deadline(harness: Harness) -> None:
    ran: list[int] = []
    ports: dict[str, Any] = {"bind_policy": story_policy, "specify": lambda _ctx: ran.append(1)}
    fields = bind(harness, "size:S", **ports)
    deadline = fields["story_started_at"] + 48 * 3600
    harness.clock_value[0] = deadline - 1
    advance(harness.repo, 42, ports=harness.ports(**ports))
    advance(harness.repo, 42, ports=harness.ports(**ports))
    assert ran == [1]
    harness.clock_value[0] = deadline
    assert advance(harness.repo, 42, ports=harness.ports(**ports)).state is StoryState.FAILED
    assert ran == [1]


# --------------------------------------------------------------------------- drafting


LIMITS = story_policy({"labels": ["size:S"]}).draft


def reserve(home: Path, run: Any, clock: Any, limits: Any = LIMITS) -> sd._DraftOutcome:
    return sd._reserve_draft_attempt(
        home=home, repository=REPO, issue=42, content_digest=DIGEST, run=run, clock=clock,
        limits=limits,
    )  # fmt: skip


def failed(charge: bool = True) -> sd._DraftOutcome:
    return sd._DraftOutcome(sd._DraftStatus.SHAPE_INVALID, "bad", charge_budget=charge)


def test_draft_calls_are_counted_across_attempts_even_when_an_attempt_is_returned(
    tmp_path: Path,
) -> None:
    seen: list[int] = []

    def use_ten(allowance: Any) -> sd._DraftOutcome:
        seen.append(allowance.calls)
        for _ in range(min(10, allowance.calls)):
            allowance.record_call()
        return failed(charge=False)

    for _ in range(3):
        reserve(tmp_path, use_ten, lambda: 0.0)
    out = reserve(tmp_path, lambda _a: pytest.fail("must not run"), lambda: 0.0)
    assert seen == [24, 14, 4]
    assert (out.status.value, out.detail) == ("budget_exhausted", "story_draft_calls")
    assert not out.charge_budget


def test_draft_time_is_counted_across_attempts_without_the_gaps_between_them(
    tmp_path: Path,
) -> None:
    now = [0.0]
    seen: list[float] = []

    def take_3000s(allowance: Any) -> sd._DraftOutcome:
        seen.append(allowance.wall_seconds)
        allowance.record_call()
        now[0] += 3000
        return failed()

    for _ in range(3):
        reserve(tmp_path, take_3000s, lambda: now[0])
        now[0] += 50_000  # waiting for the operator is not drafting
    assert seen == [7200, 4200, 1200]
    out = reserve(tmp_path, lambda _a: pytest.fail("must not run"), lambda: now[0])
    assert out.detail == "story_draft_time"


def test_a_crashed_attempt_is_charged_its_calls_and_one_full_call_of_time(tmp_path: Path) -> None:
    now = [0.0]

    def crash(allowance: Any) -> sd._DraftOutcome:
        allowance.record_call()
        now[0] = 100.0
        allowance.record_call()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        reserve(tmp_path, crash, lambda: now[0])
    left: list[Any] = []

    def look(allowance: Any) -> sd._DraftOutcome:
        left.append((allowance.calls, allowance.wall_seconds))
        return failed()

    reserve(tmp_path, look, lambda: now[0])
    assert left == [(22, 7200 - 700)]


def test_an_older_story_keeps_three_attempts_of_eight_calls(tmp_path: Path) -> None:
    seen: list[Any] = []

    def run(allowance: Any) -> sd._DraftOutcome:
        seen.append((allowance.calls, allowance.wall_seconds))
        allowance.record_call()
        return failed()

    for _ in range(3):
        reserve(tmp_path, run, lambda: 0.0, LEGACY_DRAFT_LIMITS)
    out = reserve(tmp_path, run, lambda: 0.0, LEGACY_DRAFT_LIMITS)
    assert seen == [(8, 2400.0)] * 3
    assert out.detail == "attempt_limit_3"


@pytest.mark.parametrize("bad", [{"attempts": 0}, {"calls": True}, {"wall_seconds": -1}, {"x": 1}])
def test_malformed_bound_draft_limits_are_refused(harness: Harness, bad: dict[str, Any]) -> None:
    fields = bind(harness, "size:S")
    entry = next(e for e in harness.ledger.fold() if e.kind == "story_bound")
    broken = replace(entry, fields={**fields, "draft": {**fields["draft"], **bad}})
    with pytest.raises(ValueError, match="invalid_draft_limits"):
        bound_draft_limits([broken])


@pytest.mark.parametrize(("label", "drafts"), [("size:XS", 4), ("size:L", 13)])
def test_the_specify_stage_uses_the_revisions_bound_for_the_size(
    harness: Harness, tmp_path: Path, label: str, drafts: int
) -> None:
    from tests.test_spec_draft_orchestration import _base_kwargs, _bundle, _entry, _pass_review

    git = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
    for argv in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty",
         "-m", "base"],
    ):  # fmt: skip
        subprocess.run(["git", *argv], cwd=harness.repo, env=git, check=True)
    prompts: list[str] = []

    def draft(prompt: str, _budget: Any) -> Any:
        prompts.append(prompt)
        return _bundle(), None

    port = sd._make_specify_draft_port(
        home=harness.home,
        deps={
            **_base_kwargs(_entry(labels=(label,))),
            "draft_call": draft,
            "builder_call": lambda _b: '{"blocking": ["not yet"]}',
            "reviewer_call": _pass_review,
        },
    )
    bind(harness, label, specify=port)
    harness.clock_value[0] = restore_budget(harness.ledger).deadline - 1
    ports = harness.ports(bind_policy=story_policy, specify=port)
    advance(harness.repo, 42, ports=ports)
    assert advance(harness.repo, 42, ports=ports).state is StoryState.BLOCKED
    assert len(prompts) == drafts
