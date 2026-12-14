"""Older process docs must not contradict the way-of-working guide (#1405)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "guides" / "way-of-working.md"
STANDARDS = ROOT / "docs" / "guides" / "operator-standards.md"
AGENTS = ROOT / "AGENTS.md"


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_operator_standards_defers_to_the_guide() -> None:
    text = _flat(STANDARDS)
    assert "Batch ready changes" not in text
    assert "Integrate ready reviewed PRs into one branch" not in text
    assert "Workers own delivery to merge" not in text
    assert "acts as its own controller" not in text
    assert "](way-of-working.md)" in text


def test_agents_release_train_merges_each_story_on_green() -> None:
    text = _flat(AGENTS)
    assert "run the full suite, vgate and the proof matrix on it" not in text
    assert "merges to `main` on green" in text
    assert "](docs/guides/way-of-working.md#3-slices)" in text


def test_guide_measures_state_units_and_baselines() -> None:
    text = _flat(GUIDE)
    section = text[text.index("## 9.") :]
    for fact in (
        "4 of 10 pull requests",
        "never pushed",
        "1.6 h",
        "before the first commit",
        "552 changed lines",
        "7 files",
    ):
        assert fact in section, fact
