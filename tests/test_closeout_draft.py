"""The draft (D9) and its withdrawal (D8): built from verified runs, checked by the real checker."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import closeout_fixture
from tests.helpers.closeout_fixture import (
    CHECK_DOD_ARGV,
    ITEM_ONE,
    PR,
    FakeInstalledMain,
    StoryHarness,
    check_runs_argv,
    pr_view_argv,
    run_line,
    spawned,
)
from verdict.closeout import cycle, declaration, draft, execute, ledger
from verdict.closeout.identity import Completed

fake_installed_main = closeout_fixture.fake_installed_main  # the shared pytest fixture

PR_HEAD = "b" * 40  # the pull request head H: never the merge commit M


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "vh" / "closeout"


@pytest.fixture
def h(fake_installed_main: FakeInstalledMain) -> StoryHarness:
    harness = StoryHarness(fake_installed_main)
    harness.build_drafts = True
    return harness


def _story_dir(h: StoryHarness) -> Path:
    return ledger.closeout_home() / h.decl.story


def _evidence_root(h: StoryHarness) -> Path:
    return _story_dir(h) / "draft"


def _evidence_file(h: StoryHarness) -> Path:
    return _evidence_root(h) / "docs" / "proof" / "dod" / f"{h.decl.story}.json"


def _complete(h: StoryHarness) -> cycle.StoryResult:
    """A first cycle, the window, then a fresh cycle; the last call builds the draft."""
    assert h.invoke().state == "waiting_window"
    h.clock.advance(minutes=61)
    return h.invoke()


def _kinds(h: StoryHarness, kind: str) -> list[ledger.Entry]:
    return [e for e in h.entries() if e.kind == kind]


def _check(h: StoryHarness, path: Path | None = None) -> subprocess.CompletedProcess[str]:
    """The repository's real draft check on a draft tree, run the way production runs it."""
    target = path or _evidence_file(h)
    return subprocess.run(
        [
            *CHECK_DOD_ARGV,
            "--draft",
            "--root",
            str(h.main.root),
            "--evidence-root",
            str(target.parents[3]),
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


class TestDraft:
    def test_complete_story_yields_a_draft_that_passes_the_draft_check(
        self, h: StoryHarness
    ) -> None:
        assert h.main.merge != h.main.head  # M earlier than the installed HEAD S
        result = _complete(h)
        assert result.state == "awaiting_confirmation"
        evidence = json.loads(_evidence_file(h).read_text(encoding="utf-8"))
        assert evidence["merged_sha"] == h.main.merge
        assert evidence["pr"] == PR
        assert evidence["on_main"]["sha"] == h.main.merge
        runs = [
            run for item in evidence["acceptance"] for run in (item["first_run"], item["fresh_run"])
        ]
        assert len(runs) == 4
        assert {run["sha"] for run in runs} == {h.main.head}
        assert evidence["setup_doctor"]["status"] == "green"
        assert evidence["setup_doctor"]["raw_output"]["path"].startswith("docs/proof/dod/")
        checked = _check(h)
        assert checked.returncode == 0, checked.stdout + checked.stderr
        entry = _kinds(h, "draft")[-1]
        assert entry.fields["fingerprint"] == declaration.fingerprint(h.decl)
        assert (
            entry.fields["evidence_sha256"]
            == hashlib.sha256(_evidence_file(h).read_bytes()).hexdigest()
        )
        assert cycle.story_status(h.decl, h.clock).state == "awaiting_confirmation"

    def test_outputs_are_copied_byte_for_byte_through_the_write_helper(
        self, h: StoryHarness
    ) -> None:
        _complete(h)
        evidence = json.loads(_evidence_file(h).read_text(encoding="utf-8"))
        cited: list[dict[str, str]] = [evidence["setup_doctor"]["raw_output"]]
        cited.append(evidence["on_main"]["raw_output"])
        for item in evidence["acceptance"]:
            cited += [item["first_run"]["raw_output"], item["fresh_run"]["raw_output"]]
        sources = {
            e.fields["output_sha256"]: _story_dir(h) / e.fields["output"] for e in h.step_entries()
        }
        for artifact in cited:
            copy = _evidence_root(h) / artifact["path"]
            assert copy.is_file()
            assert hashlib.sha256(copy.read_bytes()).hexdigest() == artifact["sha256"]
            assert copy.read_bytes() == sources[artifact["sha256"]].read_bytes()
        assert not (h.main.root / "docs" / "proof").exists()  # nothing under any repository

    def test_rejected_candidate_is_moved_aside_and_not_offered(self, h: StoryHarness) -> None:
        h.decl = dataclasses.replace(h.decl, author="x")  # the schema wants two characters
        result = _complete(h)
        assert result.state == "draft_invalid"
        assert result.exit_code == 1
        story = _story_dir(h)
        assert not (story / "draft").exists()
        assert _kinds(h, "draft") == []
        rejected = [p for p in (story / "rejected").rglob("*") if p.is_file()]
        names = {p.name for p in rejected}
        assert f"{h.decl.story}.json" in names
        output = next(p for p in rejected if p.name == "checker-output.txt")
        assert "DRAFT FAILED" in output.read_text(encoding="utf-8")
        assert cycle.story_status(h.decl, h.clock).state == "draft_invalid"
        # The same installed main is not asked again.
        count = len(h.entries())
        assert h.invoke().state == "draft_invalid"
        assert len(h.entries()) == count

    def test_draft_carries_no_confirmation(self, h: StoryHarness) -> None:
        _complete(h)
        evidence = json.loads(_evidence_file(h).read_text(encoding="utf-8"))
        assert "parent_confirmation" not in evidence
        report = (_story_dir(h) / "report.md").read_text(encoding="utf-8")
        assert "confirmation: pending" in report

    def test_strict_check_fails_on_the_draft_for_confirmation_and_archive_only(
        self, h: StoryHarness, tmp_path: Path
    ) -> None:
        _complete(h)
        clone = tmp_path / "clone"
        shutil.copytree(h.main.root, clone, symlinks=True)
        shutil.copytree(_evidence_root(h) / "docs", clone / "docs", dirs_exist_ok=True)
        target = clone / "docs" / "proof" / "dod" / f"{h.decl.story}.json"

        def strict() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [*CHECK_DOD_ARGV, "--root", str(clone), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )

        bare = strict()
        assert bare.returncode == 1
        errors = [line for line in bare.stdout.splitlines() if line.startswith("  - ")]
        assert len(errors) == 1 and "parent_confirmation" in errors[0], bare.stdout

        evidence = json.loads(target.read_text(encoding="utf-8"))
        first = evidence["acceptance"][0]["first_run"]
        stub = target.parent / h.decl.story / "stub-confirmation.txt"
        stub.write_text("ok-one mark-one\n", encoding="utf-8")
        evidence["parent_confirmation"] = {
            "by": "someone-else",
            "at": "2026-12-02T09:00:00+00:00",
            "command": first["command"],
            "raw_output": {
                "path": f"docs/proof/dod/{h.decl.story}/stub-confirmation.txt",
                "sha256": hashlib.sha256(stub.read_bytes()).hexdigest(),
            },
        }
        target.write_text(json.dumps(evidence), encoding="utf-8")
        stubbed = strict()
        errors = [line for line in stubbed.stdout.splitlines() if line.startswith("  - ")]
        assert len(errors) == 1, stubbed.stdout
        assert "openspec change dod-closeout-command" in errors[0]
        for word in ("sha256", "ancestor", "branch", "window", "credential", "digest"):
            assert word not in errors[0]

    def test_too_early_fresh_run_fails_the_draft_check(self, h: StoryHarness) -> None:
        _complete(h)
        path = _evidence_file(h)
        evidence = json.loads(path.read_text(encoding="utf-8"))
        item = evidence["acceptance"][0]
        item["fresh_run"]["at"] = item["first_run"]["at"]  # hand-built: no window between them
        path.write_text(json.dumps(evidence), encoding="utf-8")
        checked = _check(h)
        assert checked.returncode == 1
        assert "not after the freshness window" in checked.stdout

    def test_no_draft_for_a_run_that_did_not_happen(self, h: StoryHarness) -> None:
        # Only the first cycle ran.
        h.invoke()
        assert not _evidence_root(h).exists()
        assert _kinds(h, "draft") == []
        with pytest.raises(draft.DraftRefusedError):
            draft.build_draft(
                h.decl,
                installed_root=h.main.root,
                installed_sha=h.main.head,
                now=h.clock(),
                check=draft.local_checker(CHECK_DOD_ARGV, h.main.root, 60),
            )
        assert not _evidence_root(h).exists()

        # A step that could not be started: a skip, no run.
        h.clock.advance(minutes=61)
        h.spawn.script(
            "verdict",
            ITEM_ONE,
            execute.SpawnResult(
                ("x",), None, execute.SPAWN_ERROR, b"", b"", False, "no such program"
            ),
        )
        assert h.invoke().state != "awaiting_confirmation"
        assert any(e.kind == "skip" for e in h.entries())
        assert not _evidence_root(h).exists()
        assert _kinds(h, "draft") == []

    def test_no_draft_from_a_corrupt_ledger(self, h: StoryHarness) -> None:
        h.build_drafts = False
        assert _complete(h).state == "needs_draft"
        path = _story_dir(h) / "ledger.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        edited = json.loads(lines[1])
        edited["exit_code"] = 1
        lines[1] = json.dumps(edited)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        h.build_drafts = True
        assert h.invoke().state == "ledger_corrupt"
        assert not _evidence_root(h).exists()
        with pytest.raises(draft.DraftRefusedError, match="corrupt"):
            draft.build_draft(
                h.decl,
                installed_root=h.main.root,
                installed_sha=h.main.head,
                now=h.clock(),
                check=draft.local_checker(CHECK_DOD_ARGV, h.main.root, 60),
            )
        assert not _evidence_root(h).exists()

    def test_no_draft_from_an_output_that_changed_after_the_replay(
        self, h: StoryHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h.build_drafts = False
        assert _complete(h).state == "needs_draft"
        target = next(e for e in h.step_entries() if e.fields.get("step") == "item-1")
        (_story_dir(h) / target.fields["output"]).write_bytes(b"edited after the run\n")
        monkeypatch.setattr(ledger, "_verify_output", lambda *args, **kwargs: None)
        with pytest.raises(draft.DraftRefusedError, match="digest"):
            draft.build_draft(
                h.decl,
                installed_root=h.main.root,
                installed_sha=h.main.head,
                now=h.clock(),
                check=draft.local_checker(CHECK_DOD_ARGV, h.main.root, 60),
            )
        assert not _evidence_root(h).exists()

    def test_failed_runs_are_listed_in_the_report_and_not_in_the_evidence(
        self, h: StoryHarness
    ) -> None:
        old = h.decl
        h.set_commands(item_one_exit=1)
        assert h.invoke().state == "needs_first"  # cycle 1 fails under the old fingerprint
        h.set_commands()
        assert h.invoke().state == "waiting_window"  # cycle 2 passes, then is voided
        h.decl = dataclasses.replace(old, freshness_window_hours=2)
        h.set_commands(item_one_exit=1)
        assert h.invoke().state == "needs_first"  # cycle 3 fails under the current one
        h.set_commands()
        assert h.invoke().state == "waiting_window"  # cycle 4 passes: the first run
        h.clock.advance(minutes=121)
        assert h.invoke().state == "awaiting_confirmation"  # cycle 5 passes: the fresh run

        entries = h.entries()
        current = declaration.fingerprint(h.decl)
        runs = [e for e in entries if "step" in e.fields and e.kind != "skip"]
        failed = [e for e in runs if e.fields.get("failed") is not None]
        assert {e.fields["cycle"] for e in failed} == {1, 3}
        voided = [e for e in runs if e.fields["fingerprint"] != current]
        assert {e.fields["cycle"] for e in voided} == {1, 2}

        report = (_story_dir(h) / "report.md").read_text(encoding="utf-8")
        lines = report.splitlines()

        def line_of(entry: ledger.Entry) -> str:
            return next(line for line in lines if f"seq {entry.seq} " in line)

        for entry in runs:
            line = line_of(entry)
            expected = (
                "voided"
                if entry.fields["fingerprint"] != current
                else "failed"
                if entry.fields.get("failed") is not None
                else "run"
            )
            assert line.startswith(f"- {expected}"), line
            assert entry.fields["output"] in line
            assert str(entry.fields["exit_code"]) in line

        evidence = json.loads(_evidence_file(h).read_text(encoding="utf-8"))
        cited = {
            evidence["setup_doctor"]["raw_output"]["path"],
            evidence["on_main"]["raw_output"]["path"],
        }
        for item in evidence["acceptance"]:
            cited |= {
                item["first_run"]["raw_output"]["path"],
                item["fresh_run"]["raw_output"]["path"],
            }
        names = {Path(path).name for path in cited}
        for entry in failed + voided:
            assert f"{entry.seq}-{entry.fields['step']}.txt" not in names
        for entry in failed:
            assert entry.fields["output"] not in json.dumps(evidence)
        copied = {
            p.name for p in (_evidence_root(h) / "docs" / "proof" / "dod" / h.decl.story).iterdir()
        }
        assert copied == names  # only the runs the evidence cites were copied
        cited_seqs = {int(n.split("-")[0]) for n in names}
        cited_runs = [e for e in runs if e.seq in cited_seqs and e.fields["step"] != "on_main"]
        assert cited_runs and {e.fields["cycle"] for e in cited_runs} == {4, 5}
        assert _check(h).returncode == 0

    def test_passing_on_main_records_the_merge_commit_and_the_run_url(
        self, h: StoryHarness
    ) -> None:
        merge = h.main.merge
        # H is the pull request head; a read of it would fail the test as an unexpected call.
        assert merge != PR_HEAD
        url = "https://github.example/runs/2"  # the latest run of the first required check
        h.set_runs(
            run_line(1, "ci-ok", head_sha=merge),
            run_line(2, "ci-ok", head_sha=merge, conclusion="success"),
        )
        assert _complete(h).state == "awaiting_confirmation"
        on_main = [e for e in h.entries() if e.fields.get("step") == "on_main"]
        assert len(on_main) == 1  # no later cycle runs on_main
        entry = on_main[0]
        assert entry.fields["sha"] == merge and merge in entry.fields["command"]
        assert entry.fields["marker"] == url
        stored = (_story_dir(h) / entry.fields["output"]).read_text(encoding="utf-8")
        assert url in stored
        required = _story_dir(h) / entry.fields["required_output"]["path"]
        assert "ci-ok" in required.read_text(encoding="utf-8")

        evidence = json.loads(_evidence_file(h).read_text(encoding="utf-8"))
        run = evidence["on_main"]
        assert run["sha"] == merge
        assert run["command"] == entry.fields["command"] and merge in run["command"]
        assert run["real_state_marker"] == url
        copy = (_evidence_root(h) / run["raw_output"]["path"]).read_text(encoding="utf-8")
        heads = {json.loads(line)["head_sha"] for line in copy.splitlines() if line}
        assert heads == {merge}
        report = (_story_dir(h) / "report.md").read_text(encoding="utf-8")
        assert "ci-ok" in report
        assert not any(call[:3] == ("gh", "pr", "checks") for call in h.gh.gh_calls)
        assert check_runs_argv(PR_HEAD) not in h.gh.gh_calls
        assert _check(h).returncode == 0


Change = Callable[[declaration.Declaration], declaration.Declaration]


def _item(decl: declaration.Declaration, **changes: Any) -> declaration.Declaration:
    first, *rest = decl.acceptance
    return dataclasses.replace(decl, acceptance=(dataclasses.replace(first, **changes), *rest))


CHANGES: dict[str, Change] = {
    "pr": lambda d: dataclasses.replace(d, pr=PR + 1),
    "window_longer": lambda d: dataclasses.replace(d, freshness_window_hours=2),
    "window_shorter": lambda d: dataclasses.replace(d, freshness_window_hours=0.5),
    "criterion": lambda d: _item(d, criterion="first thing still holds"),
    "argv": lambda d: _item(d, argv=("eligibility", "--no-refresh", "--verified")),
    "expect": lambda d: _item(d, expect="ok-"),
    "expect_exit_code": lambda d: _item(d, expect_exit_code=3),
    "real_state_marker": lambda d: _item(d, real_state_marker="ok-one"),
}


def _arrange_new_declaration(h: StoryHarness, name: str) -> None:
    """Script what the changed declaration needs so its new first cycle can pass."""
    if name == "pr":
        open_pr = Completed(0, json.dumps({"state": "OPEN", "mergeCommit": None}))
        h.gh.answer(pr_view_argv(PR + 1), open_pr)
    elif name == "argv":
        h.spawn.script(
            "verdict", ("eligibility", "--no-refresh", "--verified"), spawned("ok-one mark-one\n")
        )
    elif name == "expect_exit_code":
        h.set_commands(item_one_exit=3)


class TestWithdrawal:
    @pytest.mark.parametrize("name", list(CHANGES))
    def test_changed_declaration_withdraws_an_offered_draft(
        self, h: StoryHarness, name: str
    ) -> None:
        assert _complete(h).state == "awaiting_confirmation"
        story = _story_dir(h)
        built = _kinds(h, "draft")[0]
        before = _tree(story / "draft")
        assert before
        old_fp = declaration.fingerprint(h.decl)

        h.decl = CHANGES[name](h.decl)
        _arrange_new_declaration(h, name)
        assert declaration.fingerprint(h.decl) != old_fp
        assert cycle.story_status(h.decl, h.clock).draft == "stale"
        assert (story / "draft").exists()  # status writes nothing
        mark = h.mark()
        result = h.invoke()

        assert not (story / "draft").exists()
        assert _tree(story / "withdrawn" / str(built.seq)) == before
        withdrawn = _kinds(h, "withdraw")
        assert len(withdrawn) == 1
        assert _kinds(h, "draft") == [built]  # the draft entry stays
        fields = withdrawn[0].fields
        assert fields["draft"] == built.seq
        assert fields["draft_fingerprint"] == old_fp
        assert fields["fingerprint"] == declaration.fingerprint(h.decl)
        assert fields["reason"] == "declaration_changed"
        report = (story / "report.md").read_text(encoding="utf-8")
        assert "withdrawn" in report and "declaration_changed" in report
        # Nothing was spawned for the story before the withdrawal entry.
        later_steps = [e for e in h.entries() if "step" in e.fields and e.seq > withdrawn[0].seq]
        earlier_steps = [
            e
            for e in h.entries()
            if "step" in e.fields and e.seq > built.seq and e.seq < withdrawn[0].seq
        ]
        assert earlier_steps == []
        if name == "pr":
            assert result.state == "waiting_install"
            assert h.spawned_since(mark)[0] == 0
            assert later_steps == []
        else:
            assert result.state == "waiting_window"
            assert later_steps
        assert result.state != "awaiting_confirmation"

    def test_unchanged_declaration_keeps_its_draft(self, h: StoryHarness) -> None:
        _complete(h)
        before = _tree(_story_dir(h) / "draft")
        count = len(h.entries())
        assert h.invoke().state == "awaiting_confirmation"
        assert _tree(_story_dir(h) / "draft") == before
        assert len(h.entries()) == count
        assert _kinds(h, "withdraw") == []

    def test_interrupted_withdrawal_is_finished_once(
        self, h: StoryHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _complete(h)
        story = _story_dir(h)
        built = _kinds(h, "draft")[0]
        before = _tree(story / "draft")
        h.decl = dataclasses.replace(h.decl, freshness_window_hours=2)

        real_append = ledger.append
        failures: list[str] = []

        def flaky(story_name: str, kind: str, fields: dict[str, Any], **kw: Any) -> ledger.Entry:
            if kind == "withdraw" and not failures:
                failures.append(kind)
                raise OSError("disk full")
            return real_append(story_name, kind, fields, **kw)

        monkeypatch.setattr(ledger, "append", flaky)
        mark = h.mark()
        stopped = h.invoke()  # the error stops this story and is named, not raised
        assert stopped.state == "refused" and "io_error" in stopped.reason
        assert "disk full" in stopped.reason and stopped.exit_code == 1
        assert h.spawned_since(mark)[0] == 0
        assert not (story / "draft").exists()  # the move came first
        assert _tree(story / "withdrawn" / str(built.seq)) == before
        assert _kinds(h, "withdraw") == []

        h.invoke()  # finishes the withdrawal once
        assert len(_kinds(h, "withdraw")) == 1
        assert _tree(story / "withdrawn" / str(built.seq)) == before
        assert "withdrawn" in (story / "report.md").read_text(encoding="utf-8")

        count = len(h.entries())
        mark = h.mark()
        assert h.invoke().state == "waiting_window"  # a third run changes nothing
        assert len(h.entries()) == count
        assert len(_kinds(h, "withdraw")) == 1
        assert h.spawned_since(mark) == (0, 0)


class TestSecondDraftAfterWithdrawal:
    """A withdrawn draft's evidence lives in ``withdrawn/<seq>``; a newer ``draft/`` is not its."""

    def _withdrawn_and_recycled(self, h: StoryHarness) -> ledger.Entry:
        assert _complete(h).state == "awaiting_confirmation"
        first = _kinds(h, "draft")[0]
        h.decl = CHANGES["criterion"](h.decl)
        assert h.invoke().state == "waiting_window"  # withdraws, then a new first cycle
        assert len(_kinds(h, "withdraw")) == 1
        h.clock.advance(minutes=61)
        return first

    def test_second_offered_draft_leaves_the_ledger_verifiable(self, h: StoryHarness) -> None:
        first = self._withdrawn_and_recycled(h)
        assert h.invoke().state == "awaiting_confirmation"  # builds the second draft
        drafts = _kinds(h, "draft")
        assert drafts[0].seq == first.seq and len(drafts) == 2
        assert drafts[0].fields["evidence_sha256"] != drafts[1].fields["evidence_sha256"]
        assert len(ledger.replay(h.decl.story)) == len(h.entries())  # replay verifies every line
        assert h.invoke().state == "awaiting_confirmation"  # and a further run still reads it
        assert (_story_dir(h) / "withdrawn" / str(first.seq)).is_dir()

    def test_interrupted_second_build_does_not_corrupt_the_ledger(
        self, h: StoryHarness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = self._withdrawn_and_recycled(h)
        real_append = ledger.append
        failures: list[str] = []

        def flaky(story_name: str, kind: str, fields: dict[str, Any], **kw: Any) -> ledger.Entry:
            if kind == "draft" and not failures:
                failures.append(kind)
                raise OSError("disk full")
            return real_append(story_name, kind, fields, **kw)

        monkeypatch.setattr(ledger, "append", flaky)
        stopped = h.invoke()
        assert stopped.state == "refused" and "disk full" in stopped.reason
        assert (_story_dir(h) / "draft").exists()  # the interrupted build's leftover
        assert ledger.replay(h.decl.story)  # the older, withdrawn entry is still verifiable
        assert [d.seq for d in _kinds(h, "draft")] == [first.seq]

        assert h.invoke().state == "awaiting_confirmation"  # leftover set aside, draft rebuilt
        assert len(_kinds(h, "draft")) == 2
        assert len(ledger.replay(h.decl.story)) == len(h.entries())
