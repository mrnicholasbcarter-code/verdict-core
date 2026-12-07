"""Shared fake "installed main" for the closeout tests (tasks.md conventions).

A temporary git repository holding a merge commit ``merge`` (M) and a later commit ``head`` (S),
with ``.venv`` ignored, a stub ``.venv/bin/python`` that prints canned output per argument list, a
``.venv/pyvenv.cfg`` and ``verdict/__main__.py``, so the virtualenv and package checks of D4 pass.
``diverged`` is a commit that exists in the repository but is not an ancestor of ``head``.

Later waves (cycle, draft, CLI) reuse this module::

    from tests.helpers.closeout_fixture import fake_installed_main  # noqa: F401

``FakeRun`` is the injected spawn function: ``git`` really runs (read-only, in the fixture) and
every other kind returns what the test configured, or fails the test as an unexpected spawn.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from verdict.closeout import cycle, ledger
from verdict.closeout.execute import SpawnResult
from verdict.closeout.identity import Completed
from verdict.metadata_service import _escape_path

UNIT_NAME = "verdict-acceptance.service"

REPO_ROOT = Path(__file__).resolve().parents[2]
#: The draft check in tests: the repository's real ``scripts/check_dod.py`` under this interpreter.
CHECK_DOD_ARGV = (sys.executable, str(REPO_ROOT / "scripts" / "check_dod.py"))

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "closeout fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": "2026-11-20T00:00:00Z",
    "GIT_COMMITTER_NAME": "closeout fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_DATE": "2026-11-20T00:00:00Z",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git_env() -> dict[str, str]:
    """Ambient ``GIT_*`` variables (a hook's ``GIT_DIR``, say) must not redirect the fixture."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(_GIT_ENV)
    return env


def git(root: Path, *args: str) -> str:
    """Run git in ``root`` for fixture setup and assertions; return stripped stdout."""
    done = subprocess.run(
        ["git", *args],
        cwd=root,
        env=_git_env(),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    return done.stdout.strip()


_STUB = """#!{python}
import json
import os
import sys

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, os.pardir, "canned.json"), encoding="utf-8") as handle:
    canned = json.load(handle)
entry = canned.get(json.dumps(sys.argv[1:]))
if entry is None:
    sys.stderr.write("no canned output for " + json.dumps(sys.argv[1:]) + "\\n")
    sys.exit(97)
sys.stdout.write(entry["stdout"])
sys.stderr.write(entry["stderr"])
sys.exit(entry["exit_code"])
"""


@dataclass
class FakeInstalledMain:
    """The fake installed main: its root, M, S and the canned outputs of its stub python."""

    root: Path
    merge: str
    head: str
    diverged: str
    _canned: dict[str, dict[str, object]] = field(default_factory=dict)

    @property
    def python(self) -> Path:
        return self.root / ".venv" / "bin" / "python"

    def set_output(
        self, argv: Sequence[str], stdout: str = "", *, stderr: str = "", exit_code: int = 0
    ) -> None:
        """Make ``.venv/bin/python <argv>`` print ``stdout`` and ``stderr`` and exit ``exit_code``."""
        self._canned[json.dumps(list(argv))] = {
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": exit_code,
        }
        (self.root / ".venv" / "canned.json").write_text(json.dumps(self._canned), encoding="utf-8")

    def write_unit(self, unit_dir: Path, working_directory: Path | str | None = None) -> Path:
        """Write the acceptance unit the way ``acceptance_service`` does, for this root by default."""
        target = str(self.root if working_directory is None else working_directory)
        unit_dir.mkdir(parents=True, exist_ok=True)
        path = unit_dir / UNIT_NAME
        path.write_text(
            "[Unit]\nDescription=Verdict live acceptance checks\n"
            "[Service]\nType=oneshot\n"
            f"WorkingDirectory={_escape_path(target)}\n"
            "ExecStart=/bin/true\n",
            encoding="utf-8",
        )
        return path


def build_fake_installed_main(root: Path) -> FakeInstalledMain:
    """Create the repository at ``root`` (which must not exist) and return its description."""
    (root / "verdict").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (root / "README.md").write_text("installed main\n", encoding="utf-8")
    (root / "verdict" / "__init__.py").write_text("", encoding="utf-8")
    (root / "verdict" / "__main__.py").write_text("print('stub')\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    base = git(root, "rev-parse", "HEAD")

    git(root, "checkout", "-q", "-b", "feature")
    (root / "feature.txt").write_text("feature\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "feature")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "-m", "Merge pull request #12 from feature", "feature")
    merge = git(root, "rev-parse", "HEAD")

    git(root, "checkout", "-q", "-b", "side", base)
    (root / "side.txt").write_text("side\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "side")
    diverged = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "main")

    (root / "later.txt").write_text("later\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "later")
    head = git(root, "rev-parse", "HEAD")

    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    stub = venv_bin / "python"
    stub.write_text(_STUB.format(python=sys.executable), encoding="utf-8")
    stub.chmod(0o755)
    (root / ".venv" / "pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix) / 'bin'}\n", encoding="utf-8"
    )
    (root / ".venv" / "canned.json").write_text("{}", encoding="utf-8")
    return FakeInstalledMain(root=root, merge=merge, head=head, diverged=diverged)


@pytest.fixture
def fake_real_home(tmp_path: Path) -> Path:
    """A stand-in for the operator's home (same shape as ``test_home_isolation``'s).

    The guard is told to protect its ``.verdict`` by the test that asks for it.
    """
    home = tmp_path / "fake-real-home"
    (home / ".verdict").mkdir(parents=True)
    (home / ".verdict" / "model-metadata.json").write_text('{"ratings": 1}')
    return home


@pytest.fixture
def fake_installed_main(tmp_path: Path) -> FakeInstalledMain:
    return build_fake_installed_main(tmp_path.resolve() / "installed-main")


@dataclass(frozen=True)
class Call:
    kind: str
    argv: tuple[str, ...]
    cwd: Path
    timeout: float


class FakeRun:
    """The injected spawn function. Records every call; never starts a story command.

    ``git`` runs for real in ``cwd`` unless ``answer("git", ...)`` replaced it. Any other kind
    needs ``answer(kind, ...)`` first; an unanswered kind fails the test.
    """

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self._answers: dict[str, Completed] = {}

    def answer(self, kind: str, completed: Completed) -> None:
        self._answers[kind] = completed

    @property
    def kinds(self) -> list[str]:
        return [call.kind for call in self.calls]

    def __call__(self, kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
        self.calls.append(Call(kind, tuple(argv), cwd, timeout))
        if kind in self._answers:
            return self._answers[kind]
        if kind != "git":
            raise AssertionError(f"unexpected spawn of kind {kind!r}: {list(argv)}")
        assert argv[0] == "git", argv
        done = subprocess.run(
            list(argv),
            cwd=cwd,
            env=_git_env(),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return Completed(exit_code=done.returncode, stdout=done.stdout)


class FakeGh:
    """The fake ``gh``: a table from the exact argument list to a canned answer.

    Any ``gh`` argument list that is not in the table raises (``gh pr checks``, a read of a
    pull request head, a changed flag). ``git`` is delegated to ``delegate`` (``FakeRun``:
    real git in the fixture). An answer given as a list is consumed one per call, the last
    repeating, so a story can be walked through ``OPEN`` then ``MERGED``.
    """

    def __init__(self, delegate: FakeRun | None = None) -> None:
        self.delegate = delegate if delegate is not None else FakeRun()
        self.calls: list[Call] = []
        self._table: dict[tuple[str, ...], list[Completed | BaseException]] = {}

    def answer(self, argv: Sequence[str], *answers: Completed | BaseException) -> None:
        self._table[tuple(argv)] = list(answers)

    @property
    def gh_calls(self) -> list[tuple[str, ...]]:
        return [c.argv for c in self.calls if c.kind in ("gh_api", "gh_pr_view")]

    def __call__(self, kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
        if kind == "git":
            return self.delegate(kind, argv, cwd=cwd, timeout=timeout)
        self.calls.append(Call(kind, tuple(argv), cwd, timeout))
        key = tuple(argv)
        if kind not in ("gh_api", "gh_pr_view") or key not in self._table:
            raise AssertionError(f"unexpected gh call {kind!r}: {list(argv)}")
        queue = self._table[key]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item


class FakeSpawn:
    """The injected ``spawn`` for story commands: scripted per ``(kind, argv)``, never a real process.

    ``script(kind, argv, *results)`` queues ``SpawnResult`` objects (or an exception to raise);
    the last one repeats. An unscripted call fails the test.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self._table: dict[tuple[str, tuple[str, ...]], list[SpawnResult | BaseException]] = {}

    def script(self, kind: str, argv: Sequence[str], *results: SpawnResult | BaseException) -> None:
        self._table[(kind, tuple(argv))] = list(results)

    def __call__(self, kind: str, argv: Sequence[str], **_: object) -> SpawnResult:
        key = (kind, tuple(argv))
        self.calls.append(key)
        if key not in self._table:
            raise AssertionError(f"unexpected spawn {kind!r}: {list(argv)}")
        queue = self._table[key]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item


def spawned(stdout: str = "", *, exit_code: int = 0, failure: str | None = None) -> SpawnResult:
    """A finished child: what ``execute.spawn`` would return."""
    return SpawnResult(("x",), exit_code, failure, stdout.encode(), b"", False)


class FakeClock:
    """The injected clock: a UTC instant the test moves; nothing else sets it."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start if start is not None else datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, hours: float = 0, minutes: float = 0) -> None:
        self.now += timedelta(hours=hours, minutes=minutes)


# --- wave 2: one story driven through ``cycle.run_story`` ---------------------------------------

ITEM_ONE = ("eligibility", "--no-refresh")
ITEM_TWO = ("eligibility", "--no-refresh", "--json")
DOCTOR = ("doctor", "--json")
PR = 1308
PROTECTION = ("gh", "api", "repos/{owner}/{repo}/branches/main/protection/required_status_checks")


def pr_view_argv(pr: int = PR) -> tuple[str, ...]:
    return ("gh", "pr", "view", str(pr), "--json", "state,mergeCommit")


def merged_answer(oid: str) -> Completed:
    return Completed(0, json.dumps({"state": "MERGED", "mergeCommit": {"oid": oid}}))


def protection_answer(*checks: tuple[str, int | None]) -> Completed:
    body = {"strict": True, "checks": [{"context": n, "app_id": a} for n, a in checks]}
    return Completed(0, json.dumps(body))


def run_line(
    run_id: int,
    name: str,
    *,
    head_sha: str,
    status: str = "completed",
    conclusion: str | None = "success",
    app_id: int | None = 15368,
) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": head_sha,
        "details_url": f"https://github.example/runs/{run_id}",
        "app_id": app_id,
    }


def runs_answer(*runs: dict[str, object]) -> Completed:
    return Completed(0, "".join(json.dumps(r) + "\n" for r in runs))


def check_runs_argv(merge: str) -> tuple[str, ...]:
    from verdict.closeout import onmain

    return onmain.check_runs_argv(merge)


class StoryHarness:
    """One story over the fake installed main, a fake ``gh``, a fake spawn and a fake clock.

    Defaults: two items (``ITEM_ONE``, ``ITEM_TWO``), ``doctor``, a merged pull request, and
    ``ci-ok`` green on the merge commit. ``invoke`` is one ``run_story`` call.
    """

    def __init__(
        self, main: FakeInstalledMain, *, hours: float = 1, story: str = "story-one"
    ) -> None:
        from verdict.closeout import declaration

        self.main = main
        self.log: list[str] = []
        self.build_drafts = False  # opt in: a passing fresh cycle then builds the draft
        self.check_dod_argv: tuple[str, ...] | None = CHECK_DOD_ARGV
        self.gh = FakeGh()
        self.spawn = FakeSpawn()
        self.clock = FakeClock()
        self.decl = declaration.Declaration(
            story=story,
            kind="product",
            author="verdict-builder",
            pr=PR,
            freshness_window_hours=hours,
            stays_true_job="verdict-acceptance",
            openspec_change="dod-closeout-command",
            openspec_not_applicable=None,
            live=False,
            acceptance=(
                declaration.AcceptanceItem(
                    "first thing holds", ITEM_ONE, "ok-one", 0, "mark-one", 60
                ),
                declaration.AcceptanceItem(
                    "second thing holds", ITEM_TWO, "ok-two", 0, "mark-two", 60
                ),
            ),
        )
        self.set_commands()
        self.gh.answer(pr_view_argv(), merged_answer(main.merge))
        self.set_protection(("ci-ok", None))
        self.set_runs(run_line(1, "ci-ok", head_sha=main.merge))

    def set_commands(self, *, doctor_exit: int = 0, item_one_exit: int = 0) -> None:
        self.spawn.script(
            "verdict", ITEM_ONE, spawned("ok-one mark-one\n", exit_code=item_one_exit)
        )
        self.spawn.script("verdict", ITEM_TWO, spawned("ok-two mark-two\n"))
        self.spawn.script("verdict", DOCTOR, spawned("doctor fine\n", exit_code=doctor_exit))

    def set_protection(self, *checks: tuple[str, int | None]) -> None:
        self.gh.answer(PROTECTION, protection_answer(*checks))

    def set_runs(self, *runs: dict[str, object], then: Completed | None = None) -> None:
        answers = [runs_answer(*runs)] + ([then] if then is not None else [])
        self.gh.answer(check_runs_argv(self.main.merge), *answers)

    def runtime(self) -> cycle.Runtime:
        from verdict.closeout import cycle
        from verdict.closeout.identity import InstalledMain

        def logged_run(kind: str, argv: Sequence[str], *, cwd: Path, timeout: float) -> Completed:
            if kind != "git":
                self.log.append(kind)
            return self.gh(kind, argv, cwd=cwd, timeout=timeout)

        def logged_spawn(kind: str, argv: Sequence[str], **kw: object) -> SpawnResult:
            self.log.append("verdict " + " ".join(argv))
            return self.spawn(kind, argv, **kw)

        return cycle.Runtime(
            installed=InstalledMain(self.main.root, self.main.head),
            run=logged_run,
            spawn=logged_spawn,
            clock=self.clock,
            build_drafts=self.build_drafts,
            check_dod_argv=self.check_dod_argv,
        )

    def invoke(self) -> cycle.StoryResult:
        from verdict.closeout import cycle

        return cycle.run_story(self.decl, self.runtime())

    def status(self) -> cycle.StoryResult:
        from verdict.closeout import cycle

        return cycle.story_status(self.decl, self.clock)

    def reset(self) -> cycle.StoryResult:
        from verdict.closeout import cycle

        return cycle.reset_story(self.decl, self.runtime())

    def entries(self) -> list[ledger.Entry]:
        from verdict.closeout import ledger

        return ledger.replay(self.decl.story)

    def step_entries(self) -> list[ledger.Entry]:
        return [e for e in self.entries() if "step" in e.fields and e.kind != "skip"]

    def steps(self) -> list[str]:
        return [e.fields["step"] for e in self.step_entries()]

    def mark(self) -> tuple[int, int]:
        return len(self.spawn.calls), len(self.gh.gh_calls)

    def spawned_since(self, mark: tuple[int, int]) -> tuple[int, int]:
        return len(self.spawn.calls) - mark[0], len(self.gh.gh_calls) - mark[1]

    def declaration_dict(self) -> dict[str, object]:
        """The story's declaration as the YAML mapping ``load_declarations`` reads."""
        decl = self.decl
        return {
            "story": decl.story,
            "kind": decl.kind,
            "author": decl.author,
            "pr": decl.pr,
            "freshness_window_hours": decl.freshness_window_hours,
            "stays_true_job": decl.stays_true_job,
            "openspec": {"change": decl.openspec_change},
            "live": decl.live,
            "acceptance": [
                {
                    "criterion": item.criterion,
                    "argv": list(item.argv),
                    "expect": item.expect,
                    "expect_exit_code": item.expect_exit_code,
                    "real_state_marker": item.real_state_marker,
                    "timeout_seconds": item.timeout_seconds,
                }
                for item in decl.acceptance
            ],
        }

    def write_declaration(self, directory: Path) -> Path:
        """Write the current declaration as ``<directory>/<story>.yaml`` and return the path."""
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.decl.story}.yaml"
        path.write_text(yaml.safe_dump(self.declaration_dict()), encoding="utf-8")
        return path
