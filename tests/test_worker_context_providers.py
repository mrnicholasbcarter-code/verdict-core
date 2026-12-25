"""Optional external context providers in worker packs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from verdict.orchestration import worker_context
from verdict.orchestration.contracts import WorkNode
from verdict.orchestration.worker_context import build_worker_context

_PROVIDERS = ("code-review-graph", "serena", "hindsight")


def _node(tmp_path: Path) -> WorkNode:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "pkg/widget.py").write_text(
        "def compute_widget(value: int) -> int:\n    return value + 1\n"
    )
    (tmp_path / "docs/design.md").write_text(
        "REQUIRED_CONTRACT_CANARY compute_widget keeps its integer contract.\n"
    )
    return WorkNode(
        "widget",
        "Update compute_widget without changing its contract",
        owned_files=("pkg/widget.py",),
        required_context=("docs/design.md",),
        verification_command=("true",),
        acceptance=("compute_widget integer contract remains valid",),
    )


def test_present_provider_text_is_included(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = _node(tmp_path)
    for index, name in enumerate(_PROVIDERS):
        expected = f"PROVIDER_TEXT_CANARY_{index}"
        monkeypatch.setattr(
            worker_context,
            f"_provide_{name.replace('-', '_')}",
            lambda *args, _text=expected, **kwargs: _text,
        )

    context = build_worker_context(node, repo=tmp_path)

    for index, name in enumerate(_PROVIDERS):
        assert f"PROVIDER_TEXT_CANARY_{index}" in context.text
        assert f"provider://{name}" in context.text
        assert f"{name}:provider_unavailable" not in context.omissions


def test_missing_providers_record_named_omissions(tmp_path: Path) -> None:
    context = build_worker_context(_node(tmp_path), repo=tmp_path)

    for name in _PROVIDERS:
        assert f"{name}:provider_unavailable" in context.omissions
        assert f"{name}:provider_unavailable" in context.text


def test_required_context_wins_when_budget_is_tight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _node(tmp_path)
    huge = "PROVIDER_EXTRA_CANARY " * 400
    for name in _PROVIDERS:
        monkeypatch.setattr(
            worker_context, f"_provide_{name.replace('-', '_')}", lambda *args, **kwargs: huge
        )

    context = build_worker_context(node, repo=tmp_path, max_context_bytes=1600)

    assert "REQUIRED_CONTRACT_CANARY" in context.text
    assert "PROVIDER_EXTRA_CANARY" not in context.text


def test_provider_failure_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = _node(tmp_path)

    def explode(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("PROVIDER_FAILURE_CANARY backend exploded")

    for name in _PROVIDERS:
        monkeypatch.setattr(worker_context, f"_provide_{name.replace('-', '_')}", explode)

    context = build_worker_context(node, repo=tmp_path)

    assert "REQUIRED_CONTRACT_CANARY" in context.text
    assert "PROVIDER_FAILURE_CANARY" not in context.text
    for name in _PROVIDERS:
        assert f"{name}:provider_error" in context.omissions
