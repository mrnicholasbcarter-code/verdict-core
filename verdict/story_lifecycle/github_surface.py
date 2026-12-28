"""Fixed GitHub write surface for the lifecycle. Merge and labels stay forbidden."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

ALLOWED_LABELS = frozenset({"wip"})
FORBIDDEN_TOKENS = frozenset({"merge", "merge:auto", "acceptance-red"})
_LABEL_FLAGS = frozenset({"--add-label", "--remove-label", "--label", "-l"})


def command_is_allowed(argv: Sequence[str]) -> bool:
    tokens = [str(part) for part in argv]
    lowered = [token.lower() for token in tokens]
    if any(token in FORBIDDEN_TOKENS or token.endswith(":auto") for token in lowered):
        return False
    if "merge" in lowered:
        return False
    if any(flag in lowered or flag in tokens for flag in _LABEL_FLAGS):
        labels = []
        for index, token in enumerate(tokens):
            if token in _LABEL_FLAGS and index + 1 < len(tokens):
                labels.append(tokens[index + 1])
        if "--remove-label" in tokens or "--remove-label" in lowered:
            return False
        return bool(labels) and all(label in ALLOWED_LABELS for label in labels)
    if len(tokens) >= 2 and tokens[0] == "gh" and tokens[1] == "issue":
        return False
    if len(tokens) >= 2 and tokens[0] == "gh" and tokens[1] == "label":
        return len(tokens) >= 3 and tokens[2] == "list"
    return True


def assert_lifecycle_surface(commands: Sequence[Sequence[str]]) -> None:
    for argv in commands:
        if not command_is_allowed(argv):
            raise ValueError("github_surface_violation")


class RecordingRunner:
    """Record every argv a lifecycle runner executes, then validate the write surface."""

    def __init__(self, inner: Callable[..., Any]) -> None:
        self.inner = inner
        self.commands: list[list[str]] = []

    def __call__(self, argv: Sequence[str], cwd: Any = None, **kwargs: Any) -> Any:
        recorded = [str(part) for part in argv]
        self.commands.append(recorded)
        assert_lifecycle_surface([recorded])
        return self.inner(argv, cwd, **kwargs)
