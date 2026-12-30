"""Limits from the verified size label: chosen once, at binding, and never refilled."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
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


def test_a_crash_while_drafting_is_charged_its_calls_and_one_full_call_of_time(
    tmp_path: Path,
) -> None:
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


@pytest.mark.parametrize(
    ("step", "reserved"),
    [("draft", 600), ("validate", 1200), ("builder", 1800), ("review", 600), ("publish", 7200)],
)
def test_a_crash_in_any_step_is_charged_the_time_that_step_may_take(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, reserved: int
) -> None:
    from tests.test_spec_draft_orchestration import (
        _base_kwargs,
        _bundle,
        _entry,
        _repo,
        _validator_ok,
    )
    from tests.test_spec_draft_orchestration import _pass_review as passed

    now = [0.0]
    began: list[float] = []
    allowed: list[float] = []
    published = sd._DraftOutcome(sd._DraftStatus.AWAITING_APPROVAL, "ok", pr_url="https://x/1")

    def at(name: str, value: Any) -> Any:
        if name == step and not began:
            began.append(now[0])
            raise KeyboardInterrupt
        now[0] += 10
        return value

    reserve_attempt = sd._reserve_draft_attempt

    def watched(**kw: Any) -> sd._DraftOutcome:
        run = kw.pop("run")

        def record(allowance: Any) -> sd._DraftOutcome:
            allowed.append(allowance.wall_seconds)
            return run(allowance)

        return reserve_attempt(run=record, **kw)

    monkeypatch.setattr(sd, "_reserve_draft_attempt", watched)
    repo = _repo(tmp_path)

    def draft() -> sd._DraftOutcome:
        return sd._draft_spec(
            root=repo,
            home=tmp_path / "home",
            issue=42,
            limits=LIMITS,
            clock=lambda: now[0],
            draft_call=lambda _p, _b: at("draft", (_bundle(), None)),
            builder_call=lambda _b: at("builder", '{"blocking": []}'),
            reviewer_call=lambda r, b: at("review", passed(r, b)),
            publish=True,
            publisher=lambda **_kw: at("publish", published),
            **{
                **_base_kwargs(_entry()),
                "validator_runner": lambda a, c: at("validate", _validator_ok(a, c)),
            },
        )

    with pytest.raises(KeyboardInterrupt):
        draft()
    out = draft()
    left = LIMITS.wall_seconds - began[0] - reserved
    if left > 0:
        assert allowed[1:] == [pytest.approx(left, abs=5)]
    else:
        assert (len(allowed), out.detail) == (1, "story_draft_time")


def test_a_failed_attempt_is_charged_what_it_used_even_if_the_clock_goes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steady = [0.0]
    monkeypatch.setattr(sd.time, "monotonic", lambda: steady[0])
    wall = iter([5000.0, 5000.0])
    left: list[float] = []

    def fail(_allowance: Any) -> sd._DraftOutcome:
        steady[0] += 900
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        reserve(tmp_path, fail, lambda: next(wall, 100.0))
    reserve(tmp_path, lambda a: left.append(a.wall_seconds) or failed(), lambda: 0.0)
    assert left == [7200 - 900]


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


def test_a_slow_reply_is_stopped_at_the_time_left_even_while_it_is_still_sending(
    tmp_path: Path,
) -> None:
    from verdict.orchestration.contracts import WorkerTerminal

    class Trickle:
        """A reply that never stalls long enough to trip a per-read timeout."""

        answer_only_supported = True

        async def run(self, prompt: str, **kwargs: Any) -> WorkerTerminal:
            for _ in range(600):
                await asyncio.sleep(0.05)
            return WorkerTerminal(ok=True, output="{}")

    began = time.monotonic()
    bundle, problem = sd._run_drafter_call(
        executor=Trickle(), selection="a/b", prompt="p", cwd=tmp_path, timeout_seconds=0.2
    )
    assert bundle is None and problem is not None
    assert (problem.detail, problem.recovery) == ("drafter timeout", "infrastructure")
    assert time.monotonic() - began < 10


def test_a_crash_between_the_two_state_files_keeps_the_draft_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def state(calls: int) -> sd._DraftState:
        return sd._DraftState(
            repository=REPO,
            issue_number=42,
            content_digest=DIGEST,
            calls=tuple({"attempt": 1, "elapsed": float(i)} for i in range(calls)),
        )

    sd._write_draft_state(tmp_path, state(1))
    write = sd._atomic_write_bytes
    for stop_after in (1, 2):
        done = []

        def stop(path: Path, data: bytes, done: list[Path] = done, n: int = stop_after) -> None:
            if len(done) == n:
                raise KeyboardInterrupt
            write(path, data)
            done.append(path)

        monkeypatch.setattr(sd, "_atomic_write_bytes", stop)
        with pytest.raises(KeyboardInterrupt):
            sd._write_draft_state(tmp_path, state(2))
        monkeypatch.setattr(sd, "_atomic_write_bytes", write)
        kept = sd._read_draft_state(tmp_path)
        assert kept is not None and len(kept.calls) == stop_after
    # Stopped again and again before the file is replaced: the kept version stays readable.
    for calls in (4, 5, 6):

        def before_file(path: Path, data: bytes) -> None:
            if path.name == "spec-draft.json":
                raise OSError("disk full")
            write(path, data)

        monkeypatch.setattr(sd, "_atomic_write_bytes", before_file)
        with pytest.raises(OSError, match="disk full"):
            sd._write_draft_state(tmp_path, state(calls))
        monkeypatch.setattr(sd, "_atomic_write_bytes", write)
        kept = sd._read_draft_state(tmp_path)
        assert kept is not None and len(kept.calls) == 2
    sd._write_draft_state(tmp_path, state(3))
    assert len((tmp_path / "spec-draft.sha256").read_text().split()) == 1
    (tmp_path / "spec-draft.json").write_text("{}")
    with pytest.raises(ValueError, match="digest mismatch"):
        sd._read_draft_state(tmp_path)
    monkeypatch.setattr(sd, "_atomic_write_bytes", before_file)
    with pytest.raises(OSError, match="disk full"):  # a stopped write does not accept it either
        sd._write_draft_state(tmp_path, state(4))
    with pytest.raises(ValueError, match="digest mismatch"):
        sd._read_draft_state(tmp_path)


def test_nothing_is_published_once_the_drafting_time_is_used(tmp_path: Path) -> None:
    from tests.test_spec_draft_orchestration import (
        _base_kwargs,
        _bundle,
        _entry,
        _pass_review,
        _repo,
    )

    now = [0.0]
    published: list[int] = []

    def slow_review(route: str, bundle: Any) -> Any:
        now[0] += LIMITS.wall_seconds
        return _pass_review(route, bundle)

    out = sd._draft_spec(
        root=_repo(tmp_path),
        home=tmp_path / "home",
        issue=42,
        limits=LIMITS,
        clock=lambda: now[0],
        draft_call=lambda _p, _b: (_bundle(), None),
        builder_call=lambda _b: '{"blocking": []}',
        reviewer_call=slow_review,
        publish=True,
        publisher=lambda **_kw: published.append(1),
        **_base_kwargs(_entry()),
    )
    assert (out.detail, published) == ("time limit before publication", [])
