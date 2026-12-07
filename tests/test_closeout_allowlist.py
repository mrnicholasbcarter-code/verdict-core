"""The closeout allowlist (D5) refuses by name and matches tokens exactly."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import home_snapshot
from verdict.closeout import allowlist

ELIGIBILITY = (
    "eligibility",
    "--no-refresh",
    "--json",
    "--no-pager",
    "--verified",
    "--frontier",
    "--reasoning",
)


class TestMatcher:
    def test_listed_command_matches(self) -> None:
        assert allowlist.match(["doctor"]).words == ("doctor",)
        assert allowlist.match(["doctor", "--json"]).words == ("doctor",)
        assert allowlist.match(list(ELIGIBILITY)).words == ("eligibility",)

    def test_unlisted_subcommand_is_refused(self) -> None:
        with pytest.raises(allowlist.RefusalError) as excinfo:
            allowlist.match(["route"])
        assert "route" in str(excinfo.value)

    def test_unlisted_or_abbreviated_flag_is_refused(self) -> None:
        for argv, token in (
            (["doctor", "--no-ref"], "--no-ref"),
            (["doctor", "--json=true"], "--json=true"),
            (["eligibility", "--no-refresh", "extra"], "extra"),
        ):
            with pytest.raises(allowlist.RefusalError) as excinfo:
                allowlist.match(argv)
            assert token in str(excinfo.value), argv

    def test_missing_required_flag_is_refused(self) -> None:
        with pytest.raises(allowlist.RefusalError) as excinfo:
            allowlist.match(["eligibility", "--json"])
        assert "--no-refresh" in str(excinfo.value)

    def test_live_and_mutating_commands_are_refused(self) -> None:
        for argv, token in (
            (["orchestrate", "a goal"], "orchestrate"),
            (["autodev"], "autodev"),
            (["bench"], "bench"),
            (["setup"], "setup"),
            (["serve"], "serve"),
            (["acceptance"], "acceptance"),
            (["doctor", "--fix"], "--fix"),
            (["doctor", "--allow-live-probe"], "--allow-live-probe"),
        ):
            with pytest.raises(allowlist.RefusalError) as excinfo:
                allowlist.match(argv)
            assert token in str(excinfo.value), argv


#: Unreachable on any machine: nothing listens on port 1, and the connection is refused at once.
UNREACHABLE_GATEWAY = "http://127.0.0.1:1"

#: The exit codes each handler documents for this run (design.md D5). Green is 0, which an
#: unreachable gateway cannot give: ``cmd_doctor`` exits 1 while an issue remains
#: (verdict/cli.py:2448-2449), and ``_eligibility`` returns ``result.exit_code or 1`` when the
#: gateway fails (verdict/orchestration/cli.py:1651) or 2 when it rejects the flags
#: (``_verified_error(..., exit_code=2)``, verdict/orchestration/cli.py:1569).
HANDLER_EXIT_CODES: dict[tuple[str, ...], frozenset[int]] = {
    ("doctor",): frozenset({0, 1}),
    ("eligibility",): frozenset({0, 1, 2}),
}

#: What a child prints when it never reached its handler: an import failure or argparse.
NOT_THE_HANDLER = (
    "Traceback (most recent call last)",
    "ModuleNotFoundError",
    "ImportError",
    "usage:",
    "unrecognized arguments",
    "invalid choice",
    "the following arguments are required",
)

#: A listed entry's checks apply to a command that is not in ENTRIES: ``route`` keeps a decision
#: log (D5), so this one must be seen to write. It is never matched against the allowlist.
WRITING_ENTRY = allowlist.Entry(words=("route", "fix-typo"), optional=("--allow-offline",))


def _variants(entry: allowlist.Entry) -> list[tuple[str, ...]]:
    """The full argv first, then the bare one, then each optional flag alone (so a flag the
    handler rejects in combination still runs its own path)."""
    base = (*entry.words, *entry.required)
    found = [(*base, *entry.optional), base, *((*base, flag) for flag in entry.optional)]
    return list(dict.fromkeys(found))


CASES = [(entry, argv) for entry in allowlist.ENTRIES for argv in _variants(entry)]

#: Folders of the temporary home that the operator accepted as the other tools' own state
#: (design.md Risks, 2026-12-07): with the real ``PATH``, ``doctor`` starts ``gh`` and ``opencode``,
#: which write there themselves. Everything else, ``.verdict/`` included, must stay untouched.
TOOL_STATE_FOLDERS = (
    ".local/state/gh",
    ".local/share/opencode",
    ".local/state/opencode",
    ".cache/opencode",
    ".config/opencode",
)

#: A tool cannot create a file in a folder without creating the folder's parents, so a parent
#: directory of an accepted folder is part of the same write (``.local``, ``.local/state``, ...).
_TOOL_STATE_PARENTS = frozenset(
    "/".join(folder.split("/")[:depth])
    for folder in TOOL_STATE_FOLDERS
    for depth in range(1, len(folder.split("/")))
)


def _is_tool_state(path: str) -> bool:
    return path in _TOOL_STATE_PARENTS or any(
        path == folder or path.startswith(f"{folder}/") for folder in TOOL_STATE_FOLDERS
    )


def _outside_tool_state(changes: dict[str, list[str]]) -> list[str]:
    """Every created, modified or deleted path that is not in an accepted tool-state folder."""
    return sorted(
        f"{kind}: {path}"
        for kind, paths in changes.items()
        for path in paths
        if not _is_tool_state(path)
    )


class Run:
    """One real child run against a throwaway home, with the home diffed around it."""

    def __init__(self, argv: tuple[str, ...], tmp_path: Path, *, real_path: bool = False) -> None:
        self.argv = argv
        self.real_path = real_path
        self.home = tmp_path / "home"
        self.work = tmp_path / "work"
        self.empty_path = tmp_path / "empty-path"
        for directory in (self.home / ".verdict", self.work, self.empty_path):
            directory.mkdir(parents=True)
        # An explicit environment, never assigned to ``os.environ``: nothing from the operator or
        # from the test session reaches the child except, in the ``real_path`` case, ``PATH``
        # itself (read, not assigned) so ``doctor`` finds the operator's ``gh`` and ``opencode``.
        # Otherwise ``PATH`` is an empty directory, which proves Verdict's own code writes nothing.
        self.env = {
            "HOME": str(self.home),
            "VERDICT_HOME": str(self.home / ".verdict"),
            "PATH": os.environ["PATH"] if real_path else str(self.empty_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            # Task 1.2: ``doctor`` reads OMNIROUTE_BASE_URL (verdict/doctor_diagnostics.py:1170);
            # ``eligibility`` defaults ``--gateway`` to VERDICT_GATEWAY
            # (verdict/orchestration/cli.py:331-333). They differ, so both are pinned.
            "OMNIROUTE_BASE_URL": UNREACHABLE_GATEWAY,
            "VERDICT_GATEWAY": UNREACHABLE_GATEWAY,
        }

    def execute(self) -> Run:
        self.before = home_snapshot.snapshot(self.home)
        self.work_before = home_snapshot.snapshot(self.work)
        self.proc = subprocess.run(
            [sys.executable, "-m", "verdict", *self.argv],
            env=self.env,
            cwd=self.work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.home_diff = home_snapshot.diff(self.before, home_snapshot.snapshot(self.home))
        self.work_diff = home_snapshot.diff(self.work_before, home_snapshot.snapshot(self.work))
        return self

    @property
    def output(self) -> str:
        return f"{self.proc.stdout}\n{self.proc.stderr}"

    def describe(self) -> str:
        return (
            f"argv={list(self.argv)} real_path={self.real_path} exit={self.proc.returncode}\n"
            f"home diff={self.home_diff.as_dict()}\n"
            f"stdout={self.proc.stdout[-600:]!r}\nstderr={self.proc.stderr[-600:]!r}"
        )


class TestEntriesReadOnly:
    """Task 3.2: Read-only proof per entry.

    Parametrised over the table: run `python -m verdict <entry>` as a real
    child with HOME and VERDICT_HOME in a temporary directory, the gateway
    setting from task 1.2 pinned to an unreachable address and the run
    bounded by a timeout (the home guard does not cover a child that
    reaches the local gateway), snapshot before and after (task 1.1's
    helper).  Each entry runs twice: with an empty ``PATH`` (Verdict's own
    code writes nothing) and with the real ``PATH`` (only the ``gh`` and
    ``opencode`` state folders may change).  Verify: same file
    ``::TestEntriesReadOnly`` with
    ``test_each_allowlist_entry_leaves_a_temporary_home_unchanged``;
    show it failing against a temporary entry that writes a file.
    """

    @pytest.mark.parametrize("real_path", [False, True], ids=["empty-path", "real-path"])
    @pytest.mark.parametrize(
        ("entry", "argv"), CASES, ids=[" ".join(argv) for _entry, argv in CASES]
    )
    def test_each_allowlist_entry_leaves_a_temporary_home_unchanged(
        self, entry: allowlist.Entry, argv: tuple[str, ...], real_path: bool, tmp_path: Path
    ) -> None:
        assert entry.words in HANDLER_EXIT_CODES, (
            f"{entry.words}: record the exit codes its handler documents in HANDLER_EXIT_CODES"
        )
        allowlist.match(list(argv))  # the argv under test is one the allowlist accepts

        run = Run(argv, tmp_path, real_path=real_path).execute()

        # The child really ran the handler ...
        assert run.proc.returncode in HANDLER_EXIT_CODES[entry.words], run.describe()
        assert run.output.strip(), run.describe()
        for marker in NOT_THE_HANDLER:
            assert marker not in run.output, f"{marker!r} in output\n{run.describe()}"
        if "--json" in argv:
            assert isinstance(json.loads(run.proc.stdout), dict), run.describe()
        if entry.words == ("doctor",) and "--json" in argv:
            assert "issues" in json.loads(run.proc.stdout), run.describe()

        # ... and nothing was added, changed or removed in the working directory, nor in the
        # home, except that the real-PATH run tolerates the two tool-state folders. The
        # empty-PATH run tolerates nothing: it proves Verdict's own code writes no file.
        assert not run.work_diff, f"the working directory changed: {run.work_diff.as_dict()}"
        if real_path:
            assert not _outside_tool_state(run.home_diff.as_dict()), run.describe()
        else:
            assert not run.home_diff, f"the home changed\n{run.describe()}"

    def test_every_entry_has_a_documented_exit_code_set(self) -> None:
        assert {entry.words for entry in allowlist.ENTRIES} <= set(HANDLER_EXIT_CODES)

    def test_the_test_fails_for_a_command_that_writes_into_home(self, tmp_path: Path) -> None:
        """Negative control: the same run and diff must see ``route`` write its decision log."""
        run = Run((*WRITING_ENTRY.words, *WRITING_ENTRY.optional), tmp_path).execute()

        assert "usage:" not in run.output and "Traceback" not in run.output, run.describe()
        assert ".verdict/verdict-decisions.jsonl" in run.home_diff.created, run.describe()

    def test_a_write_outside_the_tool_state_folders_is_not_tolerated(self, tmp_path: Path) -> None:
        """Negative control for the real-PATH case: ``route`` writes into ``.verdict/``, outside
        both accepted folders, so the filter the real-PATH run applies must still report it."""
        run = Run(
            (*WRITING_ENTRY.words, *WRITING_ENTRY.optional), tmp_path, real_path=True
        ).execute()

        assert "usage:" not in run.output and "Traceback" not in run.output, run.describe()
        assert "created: .verdict/verdict-decisions.jsonl" in _outside_tool_state(
            run.home_diff.as_dict()
        ), run.describe()

    def test_the_tolerance_is_exactly_the_tool_state_folders(self) -> None:
        tolerated = [
            ".local/state/gh/device-id",
            ".local/share/opencode/log/a.log",
            ".local/state/opencode/x",
            ".cache/opencode/bin",
            ".config/opencode/opencode.json",
            ".local/state/gh",
            ".cache/opencode",
            ".local",
            ".local/share",
            ".local/state",
            ".cache",
            ".config",
        ]
        refused = [
            ".local/state/ghost/x",
            ".local/share/opencode-cache/x",
            ".cache/opencode-cache/x",
            ".config/opencode2",
            ".local/share/other",
            ".local/share/gh/x",
            ".config/gh/hosts.yml",
            ".cache/other",
            ".verdict",
            ".verdict/receipts.db",
            "x",
        ]

        assert _outside_tool_state({"created": tolerated, "deleted": [tolerated[0]]}) == []
        assert _outside_tool_state({"created": refused[:5], "modified": refused[5:9]}) == sorted(
            [f"created: {path}" for path in refused[:5]]
            + [f"modified: {path}" for path in refused[5:9]]
        )
        assert _outside_tool_state({"deleted": refused[9:]}) == sorted(
            f"deleted: {path}" for path in refused[9:]
        )


def test_the_spec_names_exactly_the_tolerated_tool_state_folders() -> None:
    """The test's tolerance and the spec's accepted exception cannot drift apart."""
    spec = (
        Path(__file__).resolve().parents[1]
        / "openspec/changes/dod-closeout-command/specs/dod-closeout/spec.md"
    ).read_text(encoding="utf-8")
    named = set(re.findall(r"`(\.(?:local/(?:state|share)|cache|config)/[a-z]+)`", spec))
    assert named == set(TOOL_STATE_FOLDERS)
