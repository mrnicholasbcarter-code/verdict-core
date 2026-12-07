"""The closeout ledger (D7) is a verified chain; its write helper (D10) keeps writes in the home."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from verdict.closeout import ledger

STORY = "story-a"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The closeout home under a throwaway ``VERDICT_HOME``."""
    monkeypatch.setenv("VERDICT_HOME", str(tmp_path / "vh"))
    return tmp_path / "vh" / "closeout"


def _fields(step: str, exit_code: int = 0) -> dict[str, Any]:
    return {"step": step, "exit_code": exit_code, "fingerprint": "f" * 8}


def _three_entries() -> None:
    ledger.append(STORY, "first", _fields("doctor"), output=b"doctor ok\n")
    ledger.append(STORY, "first", _fields("eligibility"), output=b"eligible\n")
    ledger.append(STORY, "skip", _fields("on_main"))


def _lines(home: Path) -> list[str]:
    return (home / STORY / "ledger.jsonl").read_text(encoding="utf-8").splitlines()


def _write_lines(home: Path, lines: list[str]) -> None:
    (home / STORY / "ledger.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestLedger:
    def test_replay_returns_the_appended_entries_in_order(self, home: Path) -> None:
        _three_entries()

        entries = ledger.replay(STORY)

        assert [(e.seq, e.kind, e.fields["step"]) for e in entries] == [
            (1, "first", "doctor"),
            (2, "first", "eligibility"),
            (3, "skip", "on_main"),
        ]
        assert entries[0].prev == ledger.GENESIS
        assert entries[1].prev == entries[0].sha256
        assert entries[2].prev == entries[1].sha256
        assert (home / STORY / "runs" / "1-doctor.txt").read_bytes() == b"doctor ok\n"
        assert (home / STORY / "runs" / "2-eligibility.txt").read_bytes() == b"eligible\n"
        assert not (home / STORY / "runs" / "3-on_main.txt").exists()

    def test_replay_of_an_unstarted_story_is_empty(self, home: Path) -> None:
        assert ledger.replay(STORY) == []

    def test_edited_exit_code_is_refused(self, home: Path) -> None:
        _three_entries()
        lines = _lines(home)
        edited = json.loads(lines[1])
        edited["exit_code"] = 1
        lines[1] = json.dumps(edited)
        _write_lines(home, lines)

        with pytest.raises(ledger.LedgerCorruptError) as excinfo:
            ledger.replay(STORY)

        assert excinfo.value.seq == 2

    def test_edited_output_file_is_refused(self, home: Path) -> None:
        _three_entries()
        output = home / STORY / "runs" / "2-eligibility.txt"
        output.write_bytes(b"eligiblE\n")

        with pytest.raises(ledger.LedgerCorruptError) as excinfo:
            ledger.replay(STORY)

        assert excinfo.value.seq == 2

    def test_removed_or_reordered_middle_entry_is_refused(self, home: Path) -> None:
        _three_entries()
        original = _lines(home)

        _write_lines(home, [original[0], original[2]])
        with pytest.raises(ledger.LedgerCorruptError) as removed:
            ledger.replay(STORY)
        assert removed.value.seq == 2

        _write_lines(home, [original[0], original[2], original[1]])
        with pytest.raises(ledger.LedgerCorruptError) as swapped:
            ledger.replay(STORY)
        assert swapped.value.seq == 2

    def test_orphan_output_without_an_entry_is_ignored(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger.append(STORY, "first", _fields("doctor"), output=b"doctor ok\n")
        real_write = ledger.write_file

        def failing_write(rel: str | Path, data: bytes, *, append: bool = False) -> Path:
            if str(rel).endswith("ledger.jsonl"):
                raise OSError("disk full")
            return real_write(rel, data, append=append)

        monkeypatch.setattr(ledger, "write_file", failing_write)
        with pytest.raises(OSError, match="disk full"):
            ledger.append(STORY, "first", _fields("eligibility"), output=b"orphan\n")
        monkeypatch.setattr(ledger, "write_file", real_write)

        orphan = home / STORY / "runs" / "2-eligibility.txt"
        assert orphan.read_bytes() == b"orphan\n"
        assert [e.seq for e in ledger.replay(STORY)] == [1]

        again = ledger.append(STORY, "first", _fields("eligibility"), output=b"fresh run\n")
        assert again.seq == 2
        assert orphan.read_bytes() == b"fresh run\n"
        assert [e.seq for e in ledger.replay(STORY)] == [1, 2]

    def test_a_garbled_line_names_its_position(self, home: Path) -> None:
        _three_entries()
        lines = _lines(home)
        lines[2] = "{not json"
        _write_lines(home, lines)

        with pytest.raises(ledger.LedgerCorruptError) as excinfo:
            ledger.replay(STORY)

        assert excinfo.value.seq == 3

    def test_a_missing_output_file_is_refused(self, home: Path) -> None:
        _three_entries()
        (home / STORY / "runs" / "1-doctor.txt").unlink()

        with pytest.raises(ledger.LedgerCorruptError) as excinfo:
            ledger.replay(STORY)

        assert excinfo.value.seq == 1

    def test_append_to_a_corrupt_story_is_refused(self, home: Path) -> None:
        _three_entries()
        (home / STORY / "runs" / "1-doctor.txt").write_bytes(b"x")

        with pytest.raises(ledger.LedgerCorruptError):
            ledger.append(STORY, "skip", _fields("on_main"))

        assert len(_lines(home)) == 3

    def test_another_story_is_unaffected_by_a_corrupt_one(self, home: Path) -> None:
        _three_entries()
        ledger.append("story-b", "skip", _fields("on_main"))
        (home / STORY / "runs" / "1-doctor.txt").write_bytes(b"x")

        assert [e.seq for e in ledger.replay("story-b")] == [1]

    @pytest.mark.parametrize(
        ("kind", "fields", "output"),
        [
            ("bogus", {"step": "doctor"}, None),
            ("first", {"seq": 9}, None),
            ("first", {"sha256": "x"}, None),
            ("first", {"step": "doctor", "bad": float("nan")}, None),
            ("first", {"step": "doctor", "bad": {1: 2}}, None),
            ("first", {"exit_code": 0}, b"output without a step"),
            ("first", {"step": "../x"}, b"output"),
            ("first", {"step": "a/b"}, b"output"),
            ("first", {"step": ""}, b"output"),
        ],
    )
    def test_invalid_entry_is_refused_and_writes_nothing(
        self, home: Path, kind: str, fields: dict[str, Any], output: bytes | None
    ) -> None:
        with pytest.raises(ledger.EntryError):
            ledger.append(STORY, kind, fields, output=output)

        assert not home.exists() or not any(home.rglob("*.*"))

    @pytest.mark.parametrize("story", ["", ".", "..", "a/b", "/abs", ".lock", "x y"])
    def test_invalid_story_name_is_refused(self, home: Path, story: str) -> None:
        with pytest.raises(ledger.EntryError):
            ledger.append(story, "skip", _fields("on_main"))

    def test_every_kind_is_accepted(self, home: Path) -> None:
        for kind in ("merge", "first", "fresh", "skip", "reset", "draft", "withdraw"):
            ledger.append(STORY, kind, {"step": "s"})

        assert [e.kind for e in ledger.replay(STORY)] == [
            "merge",
            "first",
            "fresh",
            "skip",
            "reset",
            "draft",
            "withdraw",
        ]


class TestLock:
    def test_second_holder_is_refused_until_release(self, home: Path) -> None:
        with ledger.lock(), pytest.raises(ledger.LockHeldError), ledger.lock():
            pytest.fail("a second holder got the lock")

        with ledger.lock():
            pass

    def test_lock_file_lives_in_the_closeout_home(self, home: Path) -> None:
        with ledger.lock():
            assert (home / ".lock").is_file()


class TestWriteHelper:
    def test_write_lands_under_the_closeout_home(self, home: Path) -> None:
        written = ledger.write_file("s/runs/x.txt", b"hello")

        assert written == (home / "s" / "runs" / "x.txt").resolve()
        assert written.read_bytes() == b"hello"

    @pytest.mark.parametrize("bad", ["/etc/passwd-copy", "../escape.txt", "s/../../escape.txt"])
    def test_escaping_path_is_refused(self, home: Path, tmp_path: Path, bad: str) -> None:
        with pytest.raises(ledger.PathRefusedError):
            ledger.write_file(bad, b"x")

        assert not (tmp_path / "escape.txt").exists()
        assert not Path("/etc/passwd-copy").exists()

    def test_absolute_path_inside_the_home_is_refused_too(self, home: Path) -> None:
        with pytest.raises(ledger.PathRefusedError):
            ledger.write_file(home / "s" / "x.txt", b"x")

    def test_symlinked_story_directory_is_refused(self, home: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        home.mkdir(parents=True)
        os.symlink(outside, home / STORY)

        with pytest.raises(ledger.PathRefusedError):
            ledger.write_file(f"{STORY}/ledger.jsonl", b"x", append=True)
        with pytest.raises(ledger.PathRefusedError):
            ledger.append(STORY, "skip", _fields("on_main"))

        assert list(outside.iterdir()) == []

    def test_symlinked_runs_directory_is_refused(self, home: Path, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (home / STORY).mkdir(parents=True)
        os.symlink(outside, home / STORY / "runs")

        with pytest.raises(ledger.PathRefusedError):
            ledger.write_file(f"{STORY}/runs/1-doctor.txt", b"x")
        with pytest.raises(ledger.PathRefusedError):
            ledger.append(STORY, "first", _fields("doctor"), output=b"x")

        assert list(outside.iterdir()) == []
        assert not (home / STORY / "ledger.jsonl").exists()

    def test_symlinked_final_component_is_refused(self, home: Path, tmp_path: Path) -> None:
        target = tmp_path / "target.txt"
        target.write_bytes(b"keep")
        (home / STORY).mkdir(parents=True)
        os.symlink(target, home / STORY / "ledger.jsonl")

        with pytest.raises(ledger.PathRefusedError):
            ledger.write_file(f"{STORY}/ledger.jsonl", b"x", append=True)

        assert target.read_bytes() == b"keep"

    def test_symlink_that_stays_inside_the_home_is_allowed(self, home: Path) -> None:
        (home / "real").mkdir(parents=True)
        os.symlink(home / "real", home / "alias")

        written = ledger.write_file("alias/x.txt", b"x")

        assert written == (home / "real" / "x.txt").resolve()

    def test_replay_will_not_read_through_a_symlinked_runs_directory(
        self, home: Path, tmp_path: Path
    ) -> None:
        _three_entries()
        outside = tmp_path / "outside"
        (home / STORY / "runs").rename(outside)
        os.symlink(outside, home / STORY / "runs")

        with pytest.raises(ledger.LedgerCorruptError) as excinfo:
            ledger.replay(STORY)

        assert excinfo.value.seq == 1
