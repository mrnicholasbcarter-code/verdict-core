"""The closeout package stays inside the structural-risk line budget (no baseline entry)."""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "verdict" / "closeout"
MAX_LINES = 500  # scripts/check_structural_risk.py DEFAULT_MAX_LINES


@pytest.mark.parametrize("path", sorted(PACKAGE.glob("*.py")), ids=lambda p: p.name)
def test_closeout_module_is_within_the_line_budget(path: Path) -> None:
    lines = len(path.read_text(encoding="utf-8").splitlines())
    assert lines <= MAX_LINES, f"{path.name}: {lines} lines exceeds {MAX_LINES}"
