"""The SPECIFY snapshot holds the code a story names, and what that code touches."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

from verdict.orchestration import spec_draft as sd
from verdict.orchestration.spec_evidence import named_code_evidence, named_symbols

FILES = {
    "verdict/checks.py": '''"""Checks."""


def classify_env_error(code: int) -> str | None:
    return "environment_error" if code == 127 else None
''',
    "verdict/runner.py": """from verdict.checks import classify_env_error as _classify
from verdict.model import WorkThing


class Runner:
    def drive(self, thing: WorkThing) -> None:
        self.attempt(thing)

    def attempt(self, thing: WorkThing) -> None:
        # GITHUB_TOKEN_LINE
        _classify(thing.code)

    def unrelated(self) -> None:
        return None
""",
    "verdict/model.py": """from dataclasses import dataclass


@dataclass(frozen=True)
class WorkThing:
    code: int
""",
    "verdict/elsewhere.py": """def other(runner):
    runner.attempt(None)
""",
    "tests/test_runner.py": """def test_missing_tool_blocks_first():
    assert True


def test_uses_classifier():
    classify_env_error(1)
""",
}
STORY = "Reuse `classify_env_error` (see `test_missing_tool_blocks_first`) before dispatch."


def _evidence(story: str = STORY, max_bytes: int = 50_000, files: dict[str, str] = FILES) -> str:
    def find(names: Iterable[str]) -> list[str]:
        wanted = list(names)
        return sorted(p for p, text in files.items() if any(name in text for name in wanted))

    return named_code_evidence(
        story, find=find, read=files.get, clean=lambda text: text, max_bytes=max_bytes
    )


def test_named_symbols_are_identifiers_not_prose() -> None:
    text = "Check that `WorkThing` and classify_env_error work. GitHub is not code; `x` is short."
    assert named_symbols(text) == ["classify_env_error", "WorkThing"]


def test_shows_named_code_its_users_and_the_types_they_need() -> None:
    out = _evidence()
    order = [
        "### verdict/checks.py classify_env_error (L4-5)",
        "### tests/test_runner.py test_missing_tool_blocks_first (L1-2)",
        "### verdict/runner.py Runner.attempt (L9-11)",
        "### verdict/runner.py Runner.drive (L6-7)",
        "### verdict/model.py WorkThing (L4-6)",
    ]
    positions = [out.index(header) for header in order]
    assert positions == sorted(positions)
    assert 'L5:     return "environment_error" if code == 127 else None' in out


def test_leaves_out_unnamed_tests_unrelated_code_and_distant_name_matches() -> None:
    out = _evidence()
    assert "test_uses_classifier" not in out
    assert "Runner.unrelated" not in out
    assert "verdict/elsewhere.py" not in out


@pytest.mark.parametrize("story", ["Make the dashboard faster.", "Rename `no_such_symbol`."])
def test_a_story_that_names_no_known_code_adds_nothing(story: str) -> None:
    assert _evidence(story) == ""


def test_long_code_is_outlined_and_the_total_is_bounded() -> None:
    body = "".join(f"    value_{n} = {n}\n    step_{n}(value_{n})\n" for n in range(900))
    files = {"verdict/long.py": f"def long_named_function():\n{body}"}
    out = _evidence("Split long_named_function.", 6_000, files)
    assert len(out.encode()) <= 6_000
    assert "[outline: some lines omitted]" in out
    assert "step_0(value_0)" in out and "value_0 = 0" not in out


def test_code_is_cleaned_before_it_is_shown_and_skipped_if_lines_move() -> None:
    def show(clean: object) -> str:
        return named_code_evidence(
            STORY,
            find=lambda _names: sorted(FILES),
            read=FILES.get,
            clean=clean,  # type: ignore[arg-type]
            max_bytes=50_000,
        )

    assert "GITHUB_TOKEN_LINE" not in show(lambda t: t.replace("GITHUB_TOKEN_LINE", "[redacted]"))
    assert show(lambda text: text.replace("\n", "")) == ""


def test_unparsable_source_is_ignored() -> None:
    assert _evidence(files={**FILES, "verdict/broken.py": "def classify_env_error(:\n"}) != ""


def test_snapshot_reads_named_code_from_the_pinned_commit_only(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    extra = {
        "tests/fixtures/sample.py": "def classify_env_error():\n    FIXTURE\n",
        "docs/notes.py": "def classify_env_error():\n    DOCS\n",
    }
    for name, text in {**FILES, **extra}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "base")
    sha = git("rev-parse", "HEAD")
    (tmp_path / "verdict/checks.py").write_text("def classify_env_error():\n    UNCOMMITTED\n")
    data = sd._DraftInput(
        title="Preflight", size="size:M", goal=STORY, outcome="", acceptance_check="It blocks."
    )
    out = sd._collect_repo_grounding(tmp_path, sha, data)
    assert "### verdict/checks.py classify_env_error (L4-5)" in out
    assert "### tests/test_runner.py test_missing_tool_blocks_first (L1-2)" in out
    assert not any(word in out for word in ("UNCOMMITTED", "FIXTURE", "DOCS"))
    assert len(sd._collect_repo_grounding(tmp_path, sha, data, max_bytes=900).encode()) <= 900
