"""``verdict closeout run|status|reset``: exit codes, the lock, a read-only ``status``, and the
boundary proofs (D8, D10): what a full cycle writes, which processes it starts, and the home guard.

The command is driven through ``verdict.closeout.cli`` with the fakes of ``closeout_fixture``;
no test starts a real story command, a real ``gh`` or touches the operator's home.
"""

from __future__ import annotations

import dataclasses
import io
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.helpers import closeout_fixture
from tests.helpers.closeout_fixture import (
    DOCTOR,
    ITEM_ONE,
    ITEM_TWO,
    FakeInstalledMain,
    StoryHarness,
    check_runs_argv,
    merged_answer,
    pr_view_argv,
    run_line,
    spawned,
)
from tests.helpers.home_guard import GUARD
from tests.helpers.home_snapshot import diff, snapshot
from verdict.closeout import cli as closeout_cli
from verdict.closeout import cycle, ledger
from verdict.closeout.execute import InstalledRootRefusalError
from verdict.closeout.identity import Completed, IdentityRefusalError

fake_installed_main = closeout_fixture.fake_installed_main  # the shared pytest fixture
fake_real_home = closeout_fixture.fake_real_home  # the shared stand-in for the operator's home

FIVE_KINDS = ("git", "gh_pr_view", "gh_api", "verdict", "check_dod")


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temporary home; the closeout home is ``<home>/.verdict/closeout``."""
    base = tmp_path / "home"
    base.mkdir()
    monkeypatch.setenv("HOME", str(base))
    monkeypatch.setenv("VERDICT_HOME", str(base / ".verdict"))
    return base


@pytest.fixture
def h(fake_installed_main: FakeInstalledMain) -> StoryHarness:
    return StoryHarness(fake_installed_main)


class Cli:
    """The command over one harness: declarations in ``decls/``, output captured."""

    def __init__(self, h: StoryHarness, tmp_path: Path) -> None:
        self.h = h
        self.decls = tmp_path / "decls"
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.runtime_calls = 0
        self.runtime_override: Callable[[], cycle.Runtime] | None = None
        h.write_declaration(self.decls)

    def _runtime(self) -> cycle.Runtime:
        self.runtime_calls += 1
        if self.runtime_override is not None:
            return self.runtime_override()
        return self.h.runtime()

    def context(self) -> closeout_cli.Context:
        self.out = io.StringIO()
        self.err = io.StringIO()
        return closeout_cli.Context(
            runtime=self._runtime,
            clock=self.h.clock,
            out=self.out,
            err=self.err,
            decl_dir=self.decls,
        )

    def run(self, story: str | None = None) -> int:
        return closeout_cli.run_command(self.context(), story)

    def status(self, *, as_json: bool = True) -> int:
        return closeout_cli.status_command(self.context(), as_json=as_json)

    def reset(self, story: str) -> int:
        return closeout_cli.reset_command(self.context(), story)

    def stories(self) -> dict[str, dict[str, Any]]:
        data = json.loads(self.out.getvalue())
        return {row["story"]: row for row in data["stories"]}


@pytest.fixture
def cli(h: StoryHarness, tmp_path: Path) -> Cli:
    return Cli(h, tmp_path)


def _forbid_runtime() -> cycle.Runtime:
    raise AssertionError("status must not build a runtime or check the installed main")


def _write_story(cli: Cli, story: str, **changes: object) -> None:
    data = cli.h.declaration_dict()
    data["story"] = story
    data.update(changes)
    (cli.decls / f"{story}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _closeout_home() -> Path:
    return ledger.closeout_home()


# --- TestCli -------------------------------------------------------------------------------


def _bad_answer(kind: str) -> Completed:
    return {
        "OPEN": Completed(0, json.dumps({"state": "OPEN", "mergeCommit": None})),
        "failing": Completed(1, ""),
        "timeout": Completed(1, "", timed_out=True),
        "malformed": Completed(0, "not json"),
    }[kind]


def _venv_refused(h: StoryHarness) -> None:
    for argv in (ITEM_ONE, ITEM_TWO, DOCTOR):
        h.spawn.script(
            "verdict",
            argv,
            InstalledRootRefusalError(
                "venv_unusable", "refused: .venv is missing or resolves outside the installed root"
            ),
        )


def _package_refused(h: StoryHarness) -> None:
    for argv in (ITEM_ONE, ITEM_TWO, DOCTOR):
        h.spawn.script(
            "verdict",
            argv,
            InstalledRootRefusalError(
                "package_not_in_installed_main",
                "refused: verdict/__main__.py is not a regular file inside the root",
            ),
        )


def _spawn_fails(h: StoryHarness) -> None:
    for argv in (ITEM_ONE, ITEM_TWO, DOCTOR):
        h.spawn.script("verdict", argv, OSError("cannot start"))


def _pending_checks(h: StoryHarness) -> None:
    h.set_runs(run_line(1, "ci-ok", head_sha=h.main.merge, status="queued", conclusion=None))


def _on_main_unreported(h: StoryHarness) -> None:
    h.gh.answer(check_runs_argv(h.main.merge), Completed(0, ""))


# name -> (setup, expected exit, text the story line must carry)
CONDITIONS: dict[str, tuple[Callable[[StoryHarness], None], int, str]] = {
    "pr_not_merged": (
        lambda h: h.gh.answer(pr_view_argv(), _bad_answer("OPEN")),
        0,
        "pr_not_merged",
    ),
    "merge_commit_not_installed": (
        lambda h: h.gh.answer(pr_view_argv(), merged_answer("1" * 40)),
        0,
        "merge_commit_not_installed",
    ),
    "window_open": (lambda h: None, 0, "waiting_window"),
    "checks_pending": (_pending_checks, 0, "waiting_checks"),
    "on_main_pending_unreported": (_on_main_unreported, 0, "waiting_checks"),
    "lookup_failed": (
        lambda h: h.gh.answer(pr_view_argv(), _bad_answer("failing")),
        1,
        "lookup_failed",
    ),
    "lookup_timeout": (
        lambda h: h.gh.answer(pr_view_argv(), _bad_answer("timeout")),
        1,
        "lookup_timeout",
    ),
    "lookup_malformed": (
        lambda h: h.gh.answer(pr_view_argv(), _bad_answer("malformed")),
        1,
        "lookup_malformed",
    ),
    "venv_unusable": (_venv_refused, 1, "venv_unusable"),
    "package_not_in_installed_main": (_package_refused, 1, "package_not_in_installed_main"),
    "spawn_error": (_spawn_fails, 1, "spawn_error"),
}


class TestCli:
    def test_status_shows_an_empty_ledger_as_not_started(self, cli: Cli) -> None:
        cli.runtime_override = _forbid_runtime
        before = snapshot(_closeout_home().parent)
        assert cli.status() == 0
        row = cli.stories()["story-one"]
        assert row["state"] == "not_started" and row["loaded"] is True
        assert cli.runtime_calls == 0 and not cli.h.spawn.calls and not cli.h.gh.calls
        assert not diff(before, snapshot(_closeout_home().parent))
        assert not _closeout_home().exists()

    def test_status_spawns_nothing_and_writes_nothing(self, cli: Cli, home: Path) -> None:
        assert cli.run() == 0  # a first cycle, so there is a ledger to read
        assert ledger.replay("story-one")
        cli.runtime_override = _forbid_runtime
        mark = cli.h.mark()
        calls = cli.runtime_calls
        before_home = snapshot(home)
        before_main = snapshot(cli.h.main.root)
        for as_json in (True, False):
            assert cli.status(as_json=as_json) == 0
        assert cli.status() == 0
        assert cli.stories()["story-one"]["state"] == "waiting_window"
        assert cli.h.spawned_since(mark) == (0, 0)
        assert cli.runtime_calls == calls  # no runtime, so no identity check
        assert not diff(before_home, snapshot(home))
        assert not diff(before_main, snapshot(cli.h.main.root))

    def test_second_invocation_exits_busy(self, cli: Cli, home: Path) -> None:
        with ledger.lock():
            before = snapshot(home)
            mark = cli.h.mark()
            assert cli.run() == 3
            assert cli.h.spawned_since(mark) == (0, 0)
            assert not diff(before, snapshot(home))
            assert "lock" in cli.err.getvalue()
            assert cli.reset("story-one") == 3
        assert cli.run() == 0  # released: the next invocation runs
        assert cli.h.steps()

    @pytest.mark.parametrize("name", sorted(CONDITIONS))
    def test_waiting_exits_zero_and_any_other_skip_exits_one(
        self, name: str, h: StoryHarness, tmp_path: Path
    ) -> None:
        setup, expected, text = CONDITIONS[name]
        setup(h)
        cli = Cli(h, tmp_path)
        assert cli.run() == expected, (name, cli.out.getvalue(), cli.err.getvalue())
        assert text in cli.out.getvalue(), cli.out.getvalue()

    def test_status_does_not_offer_a_draft_under_a_changed_declaration(
        self, h: StoryHarness, tmp_path: Path
    ) -> None:
        h.build_drafts = True
        cli = Cli(h, tmp_path)
        assert cli.run() == 0 and h.status().state == "waiting_window"
        h.clock.advance(minutes=61)
        assert cli.run() == 0
        assert h.status().state == "awaiting_confirmation"
        draft_dir = _closeout_home() / "story-one" / "draft"
        assert draft_dir.is_dir()
        # One field the fingerprint covers changes; nothing has run since.
        h.decl = dataclasses.replace(h.decl, freshness_window_hours=2)
        h.write_declaration(cli.decls)
        cli.runtime_override = _forbid_runtime
        before = snapshot(_closeout_home())
        mark = h.mark()
        assert cli.status() == 0
        row = cli.stories()["story-one"]
        assert row["state"] == "needs_first" and row["draft"] == "stale"
        assert h.spawned_since(mark) == (0, 0)
        assert not diff(before, snapshot(_closeout_home()))
        assert draft_dir.is_dir()  # status withdraws nothing; only a run does

    def test_identity_refusal_exits_two_and_writes_nothing(self, cli: Cli, home: Path) -> None:
        def refused() -> cycle.Runtime:
            raise IdentityRefusalError("not_installed_main", "running root is not the unit's")

        cli.runtime_override = refused
        before = snapshot(home)
        assert cli.run() == 2
        assert "not_installed_main" in cli.err.getvalue()
        assert cli.reset("story-one") == 2
        assert not diff(before, snapshot(home))
        assert not cli.h.spawn.calls and not cli.h.gh.calls

    def test_story_option_runs_only_that_story(self, cli: Cli) -> None:
        _write_story(cli, "story-two")
        assert cli.run("story-two") == 0
        assert ledger.replay("story-two") and not ledger.replay("story-one")
        assert cli.run("no-such-story") == 1
        assert "no-such-story" in cli.err.getvalue()

    def test_a_refused_declaration_stops_only_its_story(self, cli: Cli) -> None:
        _write_story(cli, "story-two", live=True)
        assert cli.run() == 1
        assert ledger.replay("story-one") and not ledger.replay("story-two")
        assert "live" in cli.out.getvalue() + cli.err.getvalue()
        assert cli.status() == 0
        rows = cli.stories()
        assert rows["story-two"]["loaded"] is False
        assert rows["story-two"]["refusals"][0]["field"] == "live"
        assert rows["story-one"]["loaded"] is True

    @pytest.mark.parametrize(
        ("error", "state", "text"),
        [
            (lambda: ledger.LedgerCorruptError("story-one", 7, "bad"), "ledger_corrupt", "entry 7"),
            (lambda: ledger.PathRefusedError("link on path"), "refused", "path_refused"),
            (lambda: OSError("disk full"), "refused", "io_error"),
        ],
        ids=["corrupt", "path_refused", "os_error"],
    )
    def test_an_error_in_one_story_does_not_stop_the_next(
        self,
        cli: Cli,
        monkeypatch: pytest.MonkeyPatch,
        error: Callable[[], Exception],
        state: str,
        text: str,
    ) -> None:
        _write_story(cli, "story-two")
        real_append = ledger.append

        def failing(story: str, kind: str, fields: dict[str, Any], **kw: Any) -> ledger.Entry:
            if story == "story-one":
                raise error()
            return real_append(story, kind, fields, **kw)

        monkeypatch.setattr(ledger, "append", failing)
        assert cli.run() == 1
        lines = cli.out.getvalue().splitlines()
        assert len(lines) == 2
        assert lines[0].startswith(f"story-one: {state}") and text in lines[0]
        assert lines[1].startswith("story-two: ") and "refused" not in lines[1]
        assert ledger.replay("story-two") and not ledger.replay("story-one")

    def test_reset_restarts_a_story_that_needs_a_person(self, cli: Cli) -> None:
        h = cli.h
        h.set_commands(item_one_exit=1)
        for _ in range(3):
            assert cli.run() == 1
        assert h.status().state == "needs_person"
        assert cli.reset("story-one") == 0
        assert [e.kind for e in h.entries()].count("reset") == 1
        assert h.status().state != "needs_person"
        assert cli.reset("story-one") == 1  # nothing left to reset
        assert cli.reset("no-such-story") == 1


# --- TestBoundary --------------------------------------------------------------------------


def _git_read_only(verb: str) -> bool:
    return verb not in {
        "add", "am", "apply", "branch", "checkout", "cherry-pick", "clean", "clone", "commit",
        "config", "fetch", "gc", "init", "merge", "mv", "pull", "push", "rebase", "remote",
        "reset", "restore", "revert", "rm", "stash", "submodule", "switch", "symbolic-ref",
        "tag", "update-index", "update-ref", "worktree",
    }  # fmt: skip


_GIT_OPTIONS_WITH_ARGUMENT = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path")


def _git_verb(words: Sequence[str]) -> str:
    """The verb of a ``git`` call: every leading option is skipped, with its argument if it takes one."""
    rest = list(words[1:])
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in _GIT_OPTIONS_WITH_ARGUMENT else rest[1:]
    return rest[0] if rest else ""


_GH_API_WRITE_FLAGS = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")


def classify(kind: str, argv: Sequence[str]) -> str | None:
    """Why this recorded call is outside the boundary, or ``None`` when it is one of the five."""
    if kind not in FIVE_KINDS:
        return f"sixth kind {kind!r}"
    words = list(argv)
    if kind == "git":
        if not words or words[0] != "git":
            return "git kind that is not git"
        verb = _git_verb(words)
        return None if _git_read_only(verb) else f"git write verb {verb!r}"
    if kind == "gh_pr_view":
        ok = words[:3] == ["gh", "pr", "view"]
        return None if ok else f"gh_pr_view that is not `gh pr view`: {words}"
    if kind == "gh_api":
        if words[:2] != ["gh", "api"]:
            return f"gh_api that is not `gh api`: {words}"
        for word in words[2:]:
            for flag in _GH_API_WRITE_FLAGS:
                if (
                    word == flag
                    or (word.startswith(flag) and flag.startswith("--"))
                    or (len(flag) == 2 and word.startswith(flag) and flag != "-f" and flag != "-F")
                ):
                    return f"gh api with {flag}"
            if word.startswith(("-f", "-F")) and len(word) > 2 and not word.startswith("--"):
                return f"gh api with {word[:2]}"
        return None
    # verdict / check_dod: only the story's own command and the repository's draft check
    if words and words[0] in ("gh", "git"):
        return f"{kind} spawning {words[0]}"
    return None


def test_the_classifier_catches_what_the_boundary_forbids() -> None:
    bad = [
        ("curl", ["curl", "https://example.invalid"]),
        ("gh_pr_view", ["gh", "pr", "checks", "1"]),
        ("gh_pr_view", ["gh", "pr", "merge", "1"]),
        ("gh_api", ["gh", "api", "-X", "POST", "repos/o/r/issues"]),
        ("gh_api", ["gh", "api", "--method", "DELETE", "repos/o/r"]),
        ("gh_api", ["gh", "api", "repos/o/r/issues", "-f", "title=x"]),
        ("gh_api", ["gh", "api", "repos/o/r/issues", "--field", "title=x"]),
        ("gh_api", ["gh", "api", "repos/o/r/issues", "-Fbody=@x"]),
        ("gh_api", ["gh", "api", "repos/o/r/issues", "--input", "body.json"]),
        ("gh_api", ["gh", "pr", "checks", "1"]),
        ("git", ["git", "push", "origin", "main"]),
        ("git", ["git", "-C", "/x", "commit", "-m", "m"]),
        ("git", ["git", "checkout", "main"]),
        ("git", ["git", "--no-optional-locks", "push", "origin", "main"]),
        ("git", ["git", "--no-optional-locks", "commit", "-m", "m"]),
        ("git", ["git", "--no-optional-locks", "-C", "/x", "tag", "v1"]),
        ("verdict", ["gh", "pr", "merge", "1"]),
    ]
    for kind, argv in bad:
        assert classify(kind, argv) is not None, (kind, argv)
    good = [
        ("git", ["git", "rev-parse", "HEAD"]),
        ("git", ["git", "status", "--porcelain", "--untracked-files=all"]),
        ("git", ["git", "merge-base", "--is-ancestor", "a", "b"]),
        ("git", ["git", "--no-optional-locks", "-C", "/x", "rev-parse", "HEAD"]),
        ("gh_pr_view", list(pr_view_argv())),
        ("gh_api", list(check_runs_argv("a" * 40))),
        ("verdict", ["doctor", "--json"]),
        ("check_dod", ["--draft"]),
    ]
    for kind, argv in good:
        assert classify(kind, argv) is None, (kind, argv)


class TestBoundary:
    def test_a_full_cycle_writes_only_under_the_closeout_home(
        self, h: StoryHarness, tmp_path: Path, home: Path
    ) -> None:
        h.build_drafts = True
        cli = Cli(h, tmp_path)
        index = h.main.root / ".git" / "index"
        index_before = index.read_bytes()
        home_before = snapshot(home)
        main_before = snapshot(h.main.root)

        assert cli.run() == 0  # first
        h.clock.advance(minutes=61)
        assert cli.run() == 0  # fresh, and the draft
        assert h.status().state == "awaiting_confirmation"

        changed = diff(home_before, snapshot(home)).paths()
        assert changed, "a full cycle must write its ledger"
        outside = [p for p in changed if p != ".verdict" and not p.startswith(".verdict/closeout")]
        assert outside == [], outside
        assert not diff(main_before, snapshot(h.main.root))
        assert index.read_bytes() == index_before

        closeout = _closeout_home()
        files = [p for p in closeout.rglob("*") if p.is_file()]
        assert files
        for path in files:
            data = path.read_bytes()
            assert str(home).encode() not in data, path
            assert b"/home/" not in data, path

    def test_only_the_five_process_kinds_are_spawned(self, h: StoryHarness, tmp_path: Path) -> None:
        h.build_drafts = True
        h.check_dod_argv = None  # the draft check goes through the ``check_dod`` kind
        recorded: list[tuple[str, tuple[str, ...]]] = []
        delegate = h.runtime

        def recording() -> cycle.Runtime:
            inner = delegate()

            def run(kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
                recorded.append((kind, tuple(argv)))
                try:
                    return inner.run(kind, argv, cwd=cwd, timeout=timeout)
                except AssertionError:
                    return Completed(1, "")  # the classifier below is the judge

            def spawn(kind: str, argv: Sequence[str], **kw: Any) -> Any:
                recorded.append((kind, tuple(argv)))
                if kind == "check_dod":
                    return spawned("ok\n")
                try:
                    return inner.spawn(kind, argv, **kw)
                except AssertionError:
                    return spawned("", exit_code=1)

            return dataclasses.replace(inner, run=run, spawn=spawn)

        cli = Cli(h, tmp_path)
        cli.runtime_override = recording
        assert cli.run() == 0
        h.clock.advance(minutes=61)
        assert cli.run() == 0
        cli.runtime_override = _forbid_runtime
        assert cli.status() == 0

        assert recorded
        kinds = {kind for kind, _ in recorded}
        assert kinds == set(FIVE_KINDS), kinds  # all five are used, and nothing else
        violations = [(k, a, classify(k, a)) for k, a in recorded if classify(k, a)]
        assert violations == []
        verbs = {_git_verb(a) for k, a in recorded if k == "git"}
        assert verbs and all(_git_read_only(v) for v in verbs)

    def test_real_home_is_refused_by_the_test_guard(
        self, h: StoryHarness, tmp_path: Path, fake_real_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(fake_real_home))
        monkeypatch.delenv("VERDICT_HOME", raising=False)
        real_state = fake_real_home / ".verdict"
        assert _closeout_home() == real_state / "closeout"
        cli = Cli(h, tmp_path)
        before = snapshot(fake_real_home)
        with GUARD.protect(real_state):
            with pytest.raises(PermissionError):
                cli.run()
            with pytest.raises(PermissionError):
                cli.reset("story-one")
            found = GUARD.drain()
        assert found, "the guard must have recorded the refused writes"
        assert not diff(before, snapshot(fake_real_home))
        assert not (real_state / "closeout").exists()
        assert not h.spawn.calls
