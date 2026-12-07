"""One closeout cycle per invocation: steps, window, retries, merge cache, fingerprint (D3, D7, D8)."""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import closeout_fixture
from tests.helpers.closeout_fixture import (  # noqa: F401
    DOCTOR,
    ITEM_ONE,
    ITEM_TWO,
    FakeInstalledMain,
    StoryHarness,
    merged_answer,
    pr_view_argv,
    run_line,
    spawned,
)
from verdict.closeout import cycle, declaration, identity, ledger
from verdict.closeout.identity import Completed

VERDICT_STEPS = [
    "verdict eligibility --no-refresh",
    "verdict eligibility --no-refresh --json",
    "verdict doctor --json",
]
ON_MAIN_READS = ["gh_api", "gh_api"]

fake_installed_main = closeout_fixture.fake_installed_main  # the shared pytest fixture


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "vh" / "closeout"


@pytest.fixture
def h(fake_installed_main: FakeInstalledMain) -> StoryHarness:
    return StoryHarness(fake_installed_main)


def _read_output(h: StoryHarness, entry: ledger.Entry) -> bytes:
    return (ledger.closeout_home() / h.decl.story / str(entry.fields["output"])).read_bytes()


class TestCycle:
    def test_installed_sha_is_recorded_for_runs_and_the_merge_sha_for_on_main(
        self, h: StoryHarness
    ) -> None:
        assert h.main.head != h.main.merge
        h.invoke()
        by_step = {e.fields["step"]: e.fields["sha"] for e in h.step_entries()}
        assert by_step == {
            "item-1": h.main.head,
            "item-2": h.main.head,
            "doctor": h.main.head,
            "on_main": h.main.merge,
        }

    def test_first_run_records_the_installed_sha_time_exit_code_and_output_digest(
        self, h: StoryHarness
    ) -> None:
        h.invoke()
        entry = h.step_entries()[0]
        assert entry.kind == "first"
        assert entry.fields["sha"] == h.main.head
        assert datetime.fromisoformat(entry.fields["at"]).utcoffset() == timedelta(0)
        assert entry.fields["exit_code"] == 0
        assert entry.fields["command"] == "verdict eligibility --no-refresh"
        assert entry.fields["failed"] is None
        assert entry.fields["fingerprint"] == declaration.fingerprint(h.decl)
        data = _read_output(h, entry)
        assert data == b"ok-one mark-one\n"
        assert entry.fields["output_sha256"] == hashlib.sha256(data).hexdigest()

    @pytest.mark.parametrize(
        ("stdout", "exit_code", "reason"),
        [
            ("ok-one mark-one\n", 1, "exit_code_mismatch"),
            ("nothing here mark-one\n", 0, "expect_missing"),
            ("ok-one but no marker\n", 0, "marker_missing"),
        ],
    )
    def test_failing_command_keeps_its_output_and_yields_no_draft(
        self, h: StoryHarness, stdout: str, exit_code: int, reason: str
    ) -> None:
        h.spawn.script("verdict", ITEM_ONE, spawned(stdout, exit_code=exit_code))
        result = h.invoke()
        first = h.step_entries()[0]
        assert first.fields["failed"] == reason
        assert _read_output(h, first) == stdout.encode()
        assert result.failed_cycles == 1
        assert result.state == "needs_first"
        assert [e for e in h.entries() if e.kind == "draft"] == []

    def test_spawn_failure_records_no_run(self, h: StoryHarness) -> None:
        h.spawn.script("verdict", ITEM_ONE, OSError("no such file"))
        result = h.invoke()
        skips = [e for e in h.entries() if e.kind == "skip"]
        assert [(e.fields["step"], e.fields["reason"]) for e in skips] == [
            ("item-1", "spawn_error")
        ]
        assert "output" not in skips[0].fields
        assert h.steps() == ["item-2", "doctor", "on_main"]  # every other step still ran
        assert result.failed_cycles == 0
        assert result.state == "needs_first"
        assert not [e for e in h.entries() if e.kind == "draft"]

    @pytest.mark.parametrize(
        ("reason", "message"),
        [
            ("venv_unusable", "refused: .venv is missing or resolves outside the installed root"),
            (
                "package_not_in_installed_main",
                "refused: verdict/__main__.py is not a regular file inside the root",
            ),
        ],
    )
    def test_installed_root_refusal_is_recorded_under_its_own_reason(
        self, h: StoryHarness, reason: str, message: str
    ) -> None:
        from verdict.closeout.execute import InstalledRootRefusalError

        h.spawn.script("verdict", ITEM_ONE, InstalledRootRefusalError(reason, message))
        h.invoke()
        skips = [e for e in h.entries() if e.kind == "skip"]
        assert [(e.fields["step"], e.fields["reason"]) for e in skips] == [("item-1", reason)]
        assert "output" not in skips[0].fields

    def test_red_doctor_fails_the_cycle(self, h: StoryHarness) -> None:
        h.set_commands(doctor_exit=1)
        result = h.invoke()
        doctor = next(e for e in h.step_entries() if e.fields["step"] == "doctor")
        assert doctor.fields["failed"] == "doctor_not_green"
        assert _read_output(h, doctor) == b"doctor fine\n"
        assert result.failed_cycles == 1
        assert not [e for e in h.entries() if e.kind == "draft"]

    def test_cycle_runs_its_steps_in_order_and_repeats_on_main_until_it_passes(
        self, h: StoryHarness
    ) -> None:
        from tests.helpers.closeout_fixture import run_line

        merge = h.main.merge
        h.set_runs(run_line(1, "ci-ok", head_sha=merge, conclusion="failure"))
        h.invoke()  # cycle 1: on_main fails
        h.set_runs(run_line(2, "ci-ok", head_sha=merge))
        h.invoke()  # cycle 2: on_main is retried and passes
        h.clock.advance(minutes=61)
        h.invoke()  # cycle 3: fresh, no on_main
        assert h.log == [
            "gh_pr_view",
            *VERDICT_STEPS,
            *ON_MAIN_READS,
            *VERDICT_STEPS,
            *ON_MAIN_READS,
            *VERDICT_STEPS,
        ]
        assert [e.kind for e in h.step_entries()] == ["first"] * 8 + ["fresh"] * 3

    def test_corrupt_ledger_stops_only_its_story(
        self, h: StoryHarness, fake_installed_main: FakeInstalledMain
    ) -> None:
        other = StoryHarness(fake_installed_main, story="story-two")
        runtime = other.runtime()
        results = _run_all([h.decl, other.decl], runtime)
        assert [r.state for r in results] == ["waiting_window", "waiting_window"]
        path = ledger.closeout_home() / h.decl.story / "ledger.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        edited = json.loads(lines[1])
        edited["exit_code"] = 1
        lines[1] = json.dumps(edited)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        other.clock.advance(minutes=61)
        before = len(other.log)
        results = _run_all([h.decl, other.decl], runtime)
        assert [r.state for r in results] == ["ledger_corrupt", "needs_draft"]
        assert results[0].seq == 2
        assert len(other.log) - before == 3  # only story-two spawned
        assert h.status().state == "ledger_corrupt"


class TestUnsafeLedgerIsIsolated:
    """A symlinked story directory or an unreadable ledger stops only that story."""

    def _break(self, h: StoryHarness, how: str, tmp_path: Path) -> None:
        story_dir = ledger.closeout_home() / h.decl.story
        if how == "symlink":
            moved = tmp_path / "moved-story"
            story_dir.rename(moved)
            os.symlink(moved, story_dir)
        elif how == "directory":
            (story_dir / "ledger.jsonl").unlink()
            (story_dir / "ledger.jsonl").mkdir()
        else:
            (story_dir / "ledger.jsonl").chmod(0)

    @pytest.mark.parametrize("how", ["symlink", "directory", "unreadable"])
    def test_other_stories_still_run(
        self, h: StoryHarness, fake_installed_main: FakeInstalledMain, tmp_path: Path, how: str
    ) -> None:
        if how == "unreadable" and os.geteuid() == 0:
            pytest.skip("root reads any file")
        other = StoryHarness(fake_installed_main, story="story-two")
        runtime = other.runtime()
        assert [r.state for r in _run_all([h.decl, other.decl], runtime)] == [
            "waiting_window",
            "waiting_window",
        ]
        self._break(h, how, tmp_path)
        other.clock.advance(minutes=61)

        results = _run_all([h.decl, other.decl], runtime)

        assert [r.state for r in results] == ["ledger_corrupt", "needs_draft"]
        assert results[0].exit_code == 1
        assert h.status().state == "ledger_corrupt"
        assert h.reset().state == "ledger_corrupt"


class TestWindow:
    def test_run_before_the_window_spawns_nothing(self, h: StoryHarness) -> None:
        h.invoke()
        first_at = max(datetime.fromisoformat(e.fields["at"]) for e in h.step_entries())
        h.clock.advance(minutes=59)
        mark = h.mark()
        result = h.invoke()
        assert h.spawned_since(mark) == (0, 0)
        assert result.state == "waiting_window"
        assert result.until == first_at + timedelta(hours=1)
        assert h.status().state == "waiting_window"
        assert h.status().until == first_at + timedelta(hours=1)

    def test_run_after_the_window_records_a_fresh_run(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=61)
        assert h.status().state == "needs_fresh"
        result = h.invoke()
        fresh = [e for e in h.step_entries() if e.kind == "fresh"]
        assert [e.fields["step"] for e in fresh] == ["item-1", "item-2", "doctor"]
        assert {e.fields["sha"] for e in fresh} == {h.main.head}
        assert result.state == "needs_draft"

    def test_window_counts_from_the_passing_first_run(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=1)
        h.invoke()  # a failing cycle at t0
        h.clock.advance(minutes=30)
        h.set_commands()
        h.invoke()  # the passing first cycle at t0 + 30 minutes
        h.clock.advance(minutes=59)  # 89 minutes after the failing cycle, 59 after the pass
        mark = h.mark()
        assert h.invoke().state == "waiting_window"
        assert h.spawned_since(mark) == (0, 0)
        h.clock.advance(minutes=2)
        assert h.invoke().state == "needs_draft"
        assert [e.kind for e in h.step_entries()][-3:] == ["fresh"] * 3


class TestRetries:
    def test_failed_cycle_is_retried_on_the_next_invocation(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=1)
        assert h.invoke().failed_cycles == 1
        before = len(h.spawn.calls)
        result = h.invoke()
        assert len(h.spawn.calls) - before == 3
        assert result.failed_cycles == 2
        assert [e.fields["cycle"] for e in h.step_entries() if e.fields["step"] == "item-1"] == [
            1,
            2,
        ]

    def test_third_failed_cycle_leaves_the_story_for_a_person(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=1)
        for _ in range(3):
            h.invoke()
        assert h.status().state == "needs_person"
        mark = h.mark()
        result = h.invoke()
        assert result.state == "needs_person"
        assert h.spawned_since(mark) == (0, 0)
        assert len([e for e in h.step_entries() if e.fields["step"] == "item-1"]) == 3

    def test_reset_resumes_a_story_and_keeps_its_history(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=1)
        for _ in range(3):
            h.invoke()
        before = [e.sha256 for e in h.entries()]
        assert h.reset().state == "needs_first"
        entries = h.entries()
        assert entries[-1].kind == "reset"
        assert [e.sha256 for e in entries[:-1]] == before
        h.set_commands()
        result = h.invoke()
        assert result.ran and result.state == "waiting_window"
        failed = [e for e in h.step_entries() if e.fields["failed"] is not None]
        assert len(failed) == 3  # the history is still there, and no longer counts

    def test_reset_does_nothing_for_a_story_that_needs_no_person(self, h: StoryHarness) -> None:
        h.invoke()
        count = len(h.entries())
        assert h.reset().reason == "not_needs_person"
        assert len(h.entries()) == count


class TestNoClockOption:
    def test_no_option_changes_the_clock_or_the_window(self, tmp_path: Path) -> None:
        for fn in (cycle.run_story, cycle.reset_story):
            names = set(inspect.signature(fn).parameters)
            assert names <= {"decl", "decls", "runtime"}, (fn.__name__, names)
        assert set(inspect.signature(cycle.story_status).parameters) == {"decl", "clock"}
        assert {f.name for f in dataclasses.fields(cycle.Runtime)} == {
            "installed",
            "run",
            "spawn",
            "clock",
            "build_drafts",
            "check_dod_argv",
        }
        source = Path(cycle.__file__).read_text(encoding="utf-8")
        assert "environ" not in source and "getenv" not in source
        installed = cycle.production_runtime(cycle.InstalledMain(tmp_path, "a" * 40))
        assert abs(installed.clock() - datetime.now(timezone.utc)) < timedelta(seconds=5)
        from tests.test_closeout_declaration import _load, _valid

        result = _load(tmp_path, _valid(freshness_window_hours=0.5))
        assert result.declaration is None
        assert [r.field for r in result.refusals] == ["freshness_window_hours"]


def _bad(kind: str) -> list[Completed]:
    states = {
        "OPEN": Completed(0, json.dumps({"state": "OPEN", "mergeCommit": None})),
        "CLOSED": Completed(0, json.dumps({"state": "CLOSED", "mergeCommit": None})),
        "failing": Completed(1, ""),
        "timeout": Completed(1, "", timed_out=True),
        "malformed": Completed(0, "not json"),
    }
    return [states[kind]]


class TestMergeCache:
    def test_merged_lookup_is_asked_once_per_story(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=61)
        h.invoke()
        assert h.log.count("gh_pr_view") == 1
        merges = [e for e in h.entries() if e.kind == "merge"]
        assert [(e.fields["pr"], e.fields["oid"]) for e in merges] == [(1308, h.main.merge)]

    @pytest.mark.parametrize("answer", ["OPEN", "CLOSED", "failing", "timeout", "malformed"])
    def test_pull_request_that_merges_later_progresses(self, h: StoryHarness, answer: str) -> None:
        h.gh.answer(pr_view_argv(), *_bad(answer), merged_answer(h.main.merge))
        first = h.invoke()
        assert first.state == "waiting_install" and not first.ran
        assert h.log == ["gh_pr_view"] and not h.spawn.calls
        assert [e for e in h.entries() if e.kind == "merge"] == []
        second = h.invoke()
        assert h.log.count("gh_pr_view") == 2
        assert next(e.kind for e in h.entries() if e.kind != "skip") == "merge"
        assert second.ran and second.state == "waiting_window"

    def test_changed_pull_request_refreshes_the_merge_lookup(self, h: StoryHarness) -> None:
        h.invoke()
        moved = dataclasses.replace(h.decl, pr=10)
        assert cycle.story_status(moved, h.clock).state == "waiting_install"
        h.gh.answer(pr_view_argv(10), *_bad("OPEN"), merged_answer(h.main.merge))
        runtime = h.runtime()
        mark = h.mark()
        result = cycle.run_story(moved, runtime)
        assert result.state == "waiting_install"
        assert h.spawned_since(mark) == (0, 1)
        assert h.gh.gh_calls[-1] == pr_view_argv(10)
        assert not [e for e in h.entries() if e.kind == "draft"]
        assert [e.fields["pr"] for e in h.entries() if e.kind == "merge"] == [1308]
        again = cycle.run_story(moved, runtime)
        assert again.ran and again.state == "waiting_window"
        assert [e.fields["pr"] for e in h.entries() if e.kind == "merge"] == [1308, 10]
        newest = [
            e for e in h.step_entries() if e.fields["fingerprint"] == declaration.fingerprint(moved)
        ]
        assert {e.kind for e in newest} == {"first"}


def _item(decl: declaration.Declaration, **changes: Any) -> declaration.Declaration:
    first = dataclasses.replace(decl.acceptance[0], **changes)
    return dataclasses.replace(decl, acceptance=(first, *decl.acceptance[1:]))


class TestFingerprint:
    @pytest.mark.parametrize(
        "change",
        [
            "longer",
            "shorter",
            "criterion",
            "argv",
            "expect",
            "expect_exit_code",
            "real_state_marker",
        ],
    )
    def test_changed_declaration_voids_the_first_run(
        self, fake_installed_main: FakeInstalledMain, change: str
    ) -> None:
        h = StoryHarness(fake_installed_main, hours=2)
        h.spawn.script("verdict", (*ITEM_ONE, "--verified"), spawned("ok-one mark-one\n"))
        h.invoke()
        assert h.status().state == "waiting_window"
        variants = {
            "longer": dataclasses.replace(h.decl, freshness_window_hours=3),
            "shorter": dataclasses.replace(h.decl, freshness_window_hours=1),
            "criterion": _item(h.decl, criterion="a different criterion"),
            "argv": _item(h.decl, argv=(*ITEM_ONE, "--verified")),
            "expect": _item(h.decl, expect="ok-"),
            "expect_exit_code": _item(h.decl, expect_exit_code=3),
            "real_state_marker": _item(h.decl, real_state_marker="mark-"),
        }
        changed = variants[change]
        assert declaration.fingerprint(changed) != declaration.fingerprint(h.decl)
        # every other field keeps the run valid: a change outside the fingerprint does not void it
        outside = _item(h.decl, timeout_seconds=61)
        assert declaration.fingerprint(outside) == declaration.fingerprint(h.decl)
        assert cycle.story_status(outside, h.clock).state == "waiting_window"
        voided = cycle.story_status(changed, h.clock)
        assert (voided.state, voided.reason) == ("needs_first", "declaration_changed")
        h.clock.advance(hours=3)  # past even the old window: a fresh run is still not due
        result = cycle.run_story(changed, h.runtime())
        new = [
            e
            for e in h.step_entries()
            if e.fields["fingerprint"] == declaration.fingerprint(changed)
        ]
        assert result.ran and {e.kind for e in new} == {"first"}
        assert len([e for e in h.step_entries() if e.kind == "first"]) > len(new)  # history stays

    def test_declaration_fields_outside_the_fingerprint_do_not_void_the_first_run(
        self, h: StoryHarness
    ) -> None:
        h.invoke()
        outside = [
            _item(h.decl, timeout_seconds=120),
            dataclasses.replace(h.decl, author="someone-else"),
            dataclasses.replace(h.decl, stays_true_job="another-job"),
            dataclasses.replace(h.decl, openspec_change=None, openspec_not_applicable="docs only"),
            dataclasses.replace(h.decl, kind="infra", live=True),
        ]
        for decl in outside:
            assert declaration.fingerprint(decl) == declaration.fingerprint(h.decl)
            assert cycle.story_status(decl, h.clock).state == "waiting_window"
        mark = h.mark()
        assert cycle.run_story(outside[0], h.runtime()).state == "waiting_window"
        assert h.spawned_since(mark) == (0, 0)

    def test_changed_declaration_restarts_the_failed_cycle_count(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=1)
        h.invoke()
        h.invoke()
        assert h.status().failed_cycles == 2
        changed = _item(h.decl, criterion="reworded after two failures")
        assert cycle.story_status(changed, h.clock).failed_cycles == 0
        h.set_commands()
        result = cycle.run_story(changed, h.runtime())
        assert result.ran and result.state == "waiting_window"

    def test_changed_declaration_gets_a_story_in_needs_person_running_without_reset(
        self, h: StoryHarness
    ) -> None:
        h.set_commands(item_one_exit=1)
        for _ in range(3):
            h.invoke()
        assert h.status().state == "needs_person"
        changed = _item(h.decl, real_state_marker="mark-")
        assert cycle.story_status(changed, h.clock).state == "needs_first"
        result = cycle.run_story(changed, h.runtime())
        assert result.ran
        assert not [e for e in h.entries() if e.kind == "reset"]


class TestFingerprintFunction:
    def test_fingerprint_is_the_sha256_of_the_canonical_json_of_the_named_fields(
        self, h: StoryHarness
    ) -> None:
        body = {
            "pr": 1308,
            "freshness_window_hours": 1,
            "acceptance": [
                {
                    "criterion": "first thing holds",
                    "command": "verdict eligibility --no-refresh",
                    "expect": "ok-one",
                    "expect_exit_code": 0,
                    "real_state_marker": "mark-one",
                },
                {
                    "criterion": "second thing holds",
                    "command": "verdict eligibility --no-refresh --json",
                    "expect": "ok-two",
                    "expect_exit_code": 0,
                    "real_state_marker": "mark-two",
                },
            ],
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert declaration.fingerprint(h.decl) == hashlib.sha256(canonical.encode()).hexdigest()
        assert declaration.canonical_command(("doctor", "--json")) == "verdict doctor --json"
        swapped = dataclasses.replace(h.decl, acceptance=h.decl.acceptance[::-1])
        assert declaration.fingerprint(swapped) != declaration.fingerprint(h.decl)


def _run_all(decls: Sequence[Any], runtime: cycle.Runtime) -> list[cycle.StoryResult]:
    return [cycle.run_story(decl, runtime) for decl in decls]


def _observed(h: StoryHarness) -> tuple[cycle.Runtime, list[tuple[str, tuple[str, ...]]]]:
    """A runtime whose every spawn (git included) records the ledger kinds present at that moment."""
    runtime = h.runtime()
    seen: list[tuple[str, tuple[str, ...]]] = []
    inner = runtime.run

    def run(kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
        seen.append((kind, tuple(e.kind for e in h.entries())))
        return inner(kind, argv, cwd=cwd, timeout=timeout)

    return dataclasses.replace(runtime, run=run), seen


class TestSpawnOrdering:
    """Withdraw, derive, and only then spawn: nothing runs for a story that is only waiting."""

    def test_waiting_window_spawns_no_git_and_no_gh(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=30)
        runtime, seen = _observed(h)

        result = cycle.run_story(h.decl, runtime)

        assert result.state == "waiting_window"
        assert seen == []

    def test_a_cycle_checks_ancestry_once_just_before_it_runs(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=61)
        runtime, seen = _observed(h)

        result = cycle.run_story(h.decl, runtime)

        assert result.ran
        assert {kind for kind, _ in seen} == {"git"}  # the merge is cached: no gh lookup
        assert all(kinds[-1] != "skip" for _, kinds in seen)

    def test_an_unmerged_story_spawns_the_lookup_only(self, h: StoryHarness) -> None:
        h.gh.answer(pr_view_argv(), *_bad("OPEN"))
        runtime, seen = _observed(h)

        result = cycle.run_story(h.decl, runtime)

        assert result.state == "waiting_install"
        assert [kind for kind, _ in seen] == ["gh_pr_view"]


class TestMergeSkipsAreRecorded:
    @pytest.mark.parametrize(
        ("answer", "reason", "field"),
        [
            ("OPEN", "pr_not_merged", None),
            ("failing", "lookup_failed", None),
            ("timeout", "lookup_timeout", None),
            ("malformed", "lookup_malformed", "output"),
        ],
    )
    def test_a_lookup_skip_is_a_named_ledger_entry(
        self, h: StoryHarness, answer: str, reason: str, field: str | None
    ) -> None:
        h.gh.answer(pr_view_argv(), *_bad(answer))

        first = h.invoke()

        skips = [e for e in h.entries() if e.kind == "skip"]
        assert len(skips) == 1
        assert skips[0].fields["reason"] == reason == first.reason
        assert skips[0].fields.get("field") == field
        assert skips[0].fields["pr"] == h.decl.pr
        assert "step" not in skips[0].fields and "cycle" not in skips[0].fields
        # the story is no longer "not started": something was recorded, and it is named
        status = h.status()
        assert status.state == "waiting_install" and status.reason == reason

    def test_a_malformed_state_names_its_field(self, h: StoryHarness) -> None:
        body = Completed(0, json.dumps({"state": "MERGED", "mergeCommit": {"oid": "nope"}}))
        h.gh.answer(pr_view_argv(), body)

        h.invoke()

        (skip,) = [e for e in h.entries() if e.kind == "skip"]
        assert skip.fields["reason"] == "lookup_malformed"
        assert skip.fields["field"] == "mergeCommit.oid"

    def test_an_ancestry_skip_is_a_named_ledger_entry_and_nothing_ran(
        self, h: StoryHarness
    ) -> None:
        h.gh.answer(pr_view_argv(), merged_answer("c" * 40))

        result = h.invoke()

        assert result.state == "waiting_install" and not result.ran
        (skip,) = [e for e in h.entries() if e.kind == "skip"]
        assert skip.fields["reason"] == result.reason
        assert h.step_entries() == []
        assert [e.kind for e in h.entries()] == ["merge", "skip"]


class TestStatusAfterASkip:
    """``status`` replays the latest merge or ancestry skip of the current ``pr`` (D8)."""

    def test_an_ancestry_skip_is_reported_with_its_reason(self, h: StoryHarness) -> None:
        h.gh.answer(pr_view_argv(), merged_answer("c" * 40))
        ran = h.invoke()
        assert ran.reason == "merge_commit_not_installed"

        status = h.status()

        assert status.state == "waiting_install" == ran.state
        assert status.reason == "merge_commit_not_installed"
        assert status.exit_code == ran.exit_code

    def test_a_refusing_ancestry_skip_is_reported_as_refused(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=61)
        skip = identity.Skip(reason="merge_commit_not_ancestor")
        cycle._record_skip(h.decl, h.runtime(), skip)

        status = h.status()

        assert status.state == "refused" and status.reason == "merge_commit_not_ancestor"
        assert status.exit_code == 1

    def test_a_skip_of_another_pr_is_not_reported(self, h: StoryHarness) -> None:
        h.gh.answer(pr_view_argv(), *_bad("failing"))
        assert h.invoke().reason == "lookup_failed"
        moved = dataclasses.replace(h.decl, pr=h.decl.pr + 1)

        status = cycle.story_status(moved, h.clock)

        assert status.state == "waiting_install" and status.reason == "pr_not_merged"

    def test_a_skip_that_a_later_cycle_supersedes_is_not_reported(self, h: StoryHarness) -> None:
        h.invoke()
        h.clock.advance(minutes=61)
        cycle._record_skip(h.decl, h.runtime(), identity.Skip(reason="merge_commit_not_installed"))
        assert h.status().reason == "merge_commit_not_installed"

        h.set_commands(doctor_exit=1)
        assert h.invoke().failed_cycles == 1  # the check passes now, and the cycle that runs fails

        status = h.status()
        assert status.state in ("needs_first", "needs_fresh") and status.failed_cycles == 1
        assert status.reason != "merge_commit_not_installed"


class TestNeedsPersonSpawnsNothing:
    def test_a_story_that_needs_a_person_spawns_no_git_and_no_gh(self, h: StoryHarness) -> None:
        h.set_commands(item_one_exit=3)
        for _ in range(3):
            h.invoke()
            h.clock.advance(minutes=61)
        assert h.status().state == "needs_person"
        runtime, seen = _observed(h)

        result = cycle.run_story(h.decl, runtime)

        assert result.state == "needs_person"
        assert seen == []


class TestDerivedFieldsAreScrubbed:
    """Fields derived from remote answers are scrubbed like the output beside them."""

    def test_required_names_and_marker_hold_no_home_path(
        self, h: StoryHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", "/srv/hh")
        name = "ci-/srv/hh/check"
        merge = h.main.merge
        h.set_protection((name, None))
        h.set_runs(run_line(1, name, head_sha=merge))
        h.invoke()

        entry = next(e for e in h.entries() if e.fields.get("step") == "on_main")

        assert entry.fields["required"] == ["ci-~/check"]
        assert "/srv/hh" not in json.dumps(entry.fields)

    def test_a_marker_holding_a_credential_is_redacted(self, h: StoryHarness) -> None:
        merge = h.main.merge
        run = run_line(1, "ci-ok", head_sha=merge)
        run["details_url"] = "https://github.example/runs/1?token=" + closeout_fixture_secret()
        h.set_runs(run)
        h.invoke()

        entry = next(e for e in h.entries() if e.fields.get("step") == "on_main")

        assert closeout_fixture_secret() not in json.dumps(entry.fields)


def closeout_fixture_secret() -> str:
    return "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


class TestStepTimestampsAreSpawnTime:
    def test_a_slow_step_is_stamped_when_it_started(self, h: StoryHarness) -> None:
        start = h.clock()
        inner = h.spawn

        def slow(*args: Any, **kwargs: Any) -> Any:
            h.clock.advance(minutes=45)
            return inner(*args, **kwargs)

        runtime = dataclasses.replace(h.runtime(), spawn=slow)

        cycle.run_story(h.decl, runtime)

        stamps = [datetime.fromisoformat(e.fields["at"]) for e in h.step_entries()]
        assert stamps[0] == start
        assert stamps == sorted(stamps)
