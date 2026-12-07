"""Closeout identity: installed main (D2) and the merge commit (D3)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import closeout_fixture
from tests.helpers.closeout_fixture import FakeInstalledMain, FakeRun, git
from verdict.closeout import identity
from verdict.closeout.identity import Completed, IdentityRefusalError, MergeIdentity, Skip

fake_installed_main = closeout_fixture.fake_installed_main  # the shared pytest fixture


@pytest.fixture
def unit_dir(tmp_path: Path) -> Path:
    return tmp_path / "units"


@pytest.fixture
def run() -> FakeRun:
    return FakeRun()


def _refusal(
    main: FakeInstalledMain, run: FakeRun, unit_dir: Path, *, root: Path | None = None
) -> IdentityRefusalError:
    with pytest.raises(IdentityRefusalError) as excinfo:
        identity.check_installed_main(run, root=root or main.root, unit_dir=unit_dir)
    return excinfo.value


class TestInstalledMain:
    def test_development_checkout_is_refused(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, unit_dir: Path, tmp_path: Path
    ) -> None:
        fake_installed_main.write_unit(unit_dir)
        checkout = tmp_path / "development-checkout"
        checkout.mkdir()
        refusal = _refusal(fake_installed_main, run, unit_dir, root=checkout)
        assert refusal.reason == "not_installed_main"
        assert run.calls == []

    @pytest.mark.parametrize(
        "case", ["absent", "unreadable", "no_line", "empty", "relative", "other_section"]
    )
    def test_unit_file_missing_or_without_a_working_directory_is_refused(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, unit_dir: Path, case: str
    ) -> None:
        unit_dir.mkdir()
        unit = unit_dir / "verdict-acceptance.service"
        if case == "unreadable":
            unit.mkdir()  # reading a directory raises OSError whoever runs the test
        elif case == "no_line":
            unit.write_text("[Service]\nType=oneshot\n", encoding="utf-8")
        elif case == "empty":
            unit.write_text("[Service]\nWorkingDirectory=\n", encoding="utf-8")
        elif case == "relative":
            unit.write_text("[Service]\nWorkingDirectory=installed-main\n", encoding="utf-8")
        elif case == "other_section":
            unit.write_text(
                f"[Unit]\nWorkingDirectory={fake_installed_main.root}\n", encoding="utf-8"
            )
        refusal = _refusal(fake_installed_main, run, unit_dir)
        assert refusal.reason == "installed_main_unknown"
        assert run.calls == []

    @pytest.mark.parametrize("case", ["modified_tracked", "untracked", "staged"])
    def test_dirty_installed_main_is_refused(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, unit_dir: Path, case: str
    ) -> None:
        root = fake_installed_main.root
        fake_installed_main.write_unit(unit_dir)
        if case == "modified_tracked":
            (root / "README.md").write_text("edited\n", encoding="utf-8")
        elif case == "untracked":
            (root / "stray.txt").write_text("stray\n", encoding="utf-8")
        else:
            (root / "README.md").write_text("staged\n", encoding="utf-8")
            git(root, "add", "README.md")
        refusal = _refusal(fake_installed_main, run, unit_dir)
        assert refusal.reason == "installed_main_dirty"
        assert run.kinds and set(run.kinds) == {"git"}

    @pytest.mark.parametrize(
        "answer",
        [
            Completed(exit_code=128, stdout=""),
            Completed(exit_code=0, stdout="not-a-sha\n"),
            Completed(exit_code=0, stdout="abc123\n"),
            Completed(exit_code=0, stdout="A" * 40 + "\n"),
            Completed(exit_code=0, stdout="a" * 41 + "\n"),
            Completed(exit_code=0, stdout="", timed_out=True),
        ],
        ids=["git_failed", "garbage", "short", "uppercase", "long", "timeout"],
    )
    def test_unrecorded_build_is_refused(
        self,
        fake_installed_main: FakeInstalledMain,
        run: FakeRun,
        unit_dir: Path,
        answer: Completed,
    ) -> None:
        fake_installed_main.write_unit(unit_dir)
        run.answer("git", answer)
        refusal = _refusal(fake_installed_main, run, unit_dir)
        assert refusal.reason == "installed_sha_unrecorded"

    def test_identity_checks_leave_the_installed_index_untouched(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, unit_dir: Path
    ) -> None:
        root = fake_installed_main.root
        fake_installed_main.write_unit(unit_dir)
        # A stale stat time: the content is unchanged, the mtime is not what the index recorded.
        os.utime(root / "README.md", (1_000_000_000, 1_000_000_000))
        index = root / ".git" / "index"
        before = index.read_bytes()

        main = identity.check_installed_main(run, root=root, unit_dir=unit_dir)

        assert main.sha == fake_installed_main.head
        assert index.read_bytes() == before
        assert run.calls
        assert all(call.argv[:2] == ("git", "--no-optional-locks") for call in run.calls)
        # The control: a plain `git status` does rewrite this index, so the assertion above can fail.
        git(root, "status", "--porcelain")
        assert index.read_bytes() != before


class TestInstalledMainAccepted:
    def test_clean_installed_main_yields_its_full_head(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, unit_dir: Path
    ) -> None:
        fake_installed_main.write_unit(unit_dir)
        (fake_installed_main.root / ".venv" / "ignored.txt").write_text("x", encoding="utf-8")
        main = identity.check_installed_main(run, root=fake_installed_main.root, unit_dir=unit_dir)
        assert main.root == fake_installed_main.root
        assert main.sha == fake_installed_main.head != fake_installed_main.merge
        assert len(main.sha) == 40

    def test_unit_directory_with_a_space_and_escapes_round_trips(
        self, tmp_path: Path, unit_dir: Path
    ) -> None:
        from tests.helpers.closeout_fixture import build_fake_installed_main

        main = build_fake_installed_main(tmp_path.resolve() / "dir with 100%" / "main")
        main.write_unit(unit_dir)
        assert identity.read_unit_working_directory(unit_dir) == main.root

    @pytest.mark.parametrize("raw", ["/a b/c", "/100%/x", "/a\\x20b", "/a\\b", "/%%/\\\\ \\x20"])
    def test_unescape_inverts_the_unit_writer(self, raw: str) -> None:
        from verdict.metadata_service import _escape_path

        assert identity.unescape_path(_escape_path(raw)) == raw

    def test_default_root_is_the_running_package_checkout(self) -> None:
        import verdict

        assert identity.package_root() == Path(verdict.__file__).resolve().parent.parent

    def test_default_unit_directory_follows_xdg_config_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        assert identity.default_unit_dir() == tmp_path / "xdg" / "systemd" / "user"


def _gh(payload: Any = None, *, raw: str | None = None, exit_code: int = 0) -> Completed:
    return Completed(exit_code=exit_code, stdout=raw if raw is not None else json.dumps(payload))


def _merged(oid: str) -> Completed:
    return _gh({"state": "MERGED", "mergeCommit": {"oid": oid}})


class TestMergeCommit:
    def test_merged_ancestor_proceeds(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun
    ) -> None:
        main = fake_installed_main
        run.answer("gh_pr_view", _merged(main.merge))
        found = identity.lookup_merge(12, run, cwd=main.root)
        assert found == MergeIdentity(pr=12, oid=main.merge)
        assert run.calls[0].kind == "gh_pr_view"
        assert run.calls[0].argv == ("gh", "pr", "view", "12", "--json", "state,mergeCommit")
        assert run.calls[0].timeout == 30
        assert identity.check_merge_installed(found.oid, main.head, run, cwd=main.root) is None

    @pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
    def test_unmerged_pull_request_waits(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, state: str
    ) -> None:
        run.answer("gh_pr_view", _gh({"state": state, "mergeCommit": None}))
        found = identity.lookup_merge(12, run, cwd=fake_installed_main.root)
        assert found == Skip(reason="pr_not_merged")
        assert found.cacheable is False

    def test_merge_commit_absent_from_installed_main_waits(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun
    ) -> None:
        main = fake_installed_main
        skip = identity.check_merge_installed("1" * 40, main.head, run, cwd=main.root)
        assert skip == Skip(reason="merge_commit_not_installed")
        assert [c.kind for c in run.calls] == ["git"]

    def test_merge_commit_that_is_not_an_ancestor_is_refused(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun
    ) -> None:
        main = fake_installed_main
        assert git(main.root, "cat-file", "-t", main.diverged) == "commit"
        skip = identity.check_merge_installed(main.diverged, main.head, run, cwd=main.root)
        assert skip == Skip(reason="merge_commit_not_ancestor")
        assert all(c.argv[:2] == ("git", "--no-optional-locks") for c in run.calls)

    @pytest.mark.parametrize(
        ("answer", "field"),
        [
            (_gh(raw="not json {"), "output"),
            (_gh({"mergeCommit": {"oid": "a" * 40}}), "state"),
            (_gh({"state": "MERGED"}), "mergeCommit"),
            (_gh({"state": "MERGED", "mergeCommit": None}), "mergeCommit"),
            (_gh({"state": "MERGED", "mergeCommit": {}}), "mergeCommit.oid"),
            (_gh({"state": 5, "mergeCommit": {"oid": "a" * 40}}), "state"),
            (_gh({"state": "MERGED", "mergeCommit": "a" * 40}), "mergeCommit"),
            (_gh({"state": "MERGED", "mergeCommit": {"oid": 7}}), "mergeCommit.oid"),
            (_gh({"state": "MERGED", "mergeCommit": {"oid": "g" * 40}}), "mergeCommit.oid"),
            (_gh({"state": "MERGED", "mergeCommit": {"oid": "a" * 39}}), "mergeCommit.oid"),
            (_gh({"state": "MERGED", "mergeCommit": {"oid": "A" * 40}}), "mergeCommit.oid"),
            (
                _gh({"state": "MERGED", "mergeCommit": {"oid": "--upload-pack=x" + "a" * 25}}),
                "mergeCommit.oid",
            ),
            (_gh(["MERGED"]), "output"),
            (_gh({"state": "SURPRISE", "mergeCommit": None}), "state"),
            (Completed(exit_code=-9, stdout="", timed_out=True), None),
        ],
        ids=[
            "not_json",
            "missing_state",
            "missing_merge_commit",
            "null",
            "missing_oid",
            "state_wrong_type",
            "commit_wrong_type",
            "oid_wrong_type",
            "non_hex_oid",
            "short_oid",
            "uppercase_oid",
            "option_like_oid",
            "not_an_object",
            "unknown_state",
            "timeout",
        ],
    )
    def test_malformed_lookup_result_is_refused(
        self,
        fake_installed_main: FakeInstalledMain,
        run: FakeRun,
        answer: Completed,
        field: str | None,
    ) -> None:
        run.answer("gh_pr_view", answer)
        found = identity.lookup_merge(12, run, cwd=fake_installed_main.root)
        if field is None:
            assert found == Skip(reason="lookup_timeout")
        else:
            assert found == Skip(reason="lookup_malformed", field=field)
        assert found.cacheable is False
        assert run.kinds == ["gh_pr_view"]  # no story command was spawned


class TestMergeLookupEdges:
    def test_raised_timeout_and_command_failure_are_refused(
        self, fake_installed_main: FakeInstalledMain
    ) -> None:
        def raises(*_a: Any, **_k: Any) -> Completed:
            raise TimeoutError

        assert identity.lookup_merge(12, raises, cwd=fake_installed_main.root) == Skip(
            reason="lookup_timeout"
        )
        failing = FakeRun()
        failing.answer("gh_pr_view", _gh(raw="boom", exit_code=1))
        assert identity.lookup_merge(12, failing, cwd=fake_installed_main.root) == Skip(
            reason="lookup_failed"
        )

    @pytest.mark.parametrize("pr", [0, -3, True, "12", 12.0, None, 2**63])
    def test_pull_request_must_be_a_positive_integer(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun, pr: Any
    ) -> None:
        found = identity.lookup_merge(pr, run, cwd=fake_installed_main.root)
        assert found == Skip(reason="lookup_malformed", field="pr")
        assert run.calls == []

    def test_a_non_commit_oid_is_never_passed_to_git(
        self, fake_installed_main: FakeInstalledMain, run: FakeRun
    ) -> None:
        skip = identity.check_merge_installed(
            "--output=/tmp/x", fake_installed_main.head, run, cwd=fake_installed_main.root
        )
        assert skip == Skip(reason="lookup_malformed", field="mergeCommit.oid")
        assert run.calls == []
