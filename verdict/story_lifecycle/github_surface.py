"""Fixed GitHub write surface for the lifecycle. Merge and labels stay forbidden."""

from __future__ import annotations

from collections.abc import Sequence

ALLOWED_LABELS = frozenset({"wip"})
FORBIDDEN_TOKENS = frozenset({"merge", "merge:auto", "acceptance-red"})


def command_is_allowed(argv: Sequence[str]) -> bool:
    tokens = [str(part) for part in argv]
    lowered = [token.lower() for token in tokens]
    if any(token in FORBIDDEN_TOKENS or token.endswith(":auto") for token in lowered):
        return False
    if "merge" in lowered:
        return False
    if "--add-label" in lowered or "--remove-label" in lowered or "--label" in lowered:
        labels = []
        for index, token in enumerate(tokens):
            if token in {"--add-label", "--label", "-l"} and index + 1 < len(tokens):
                labels.append(tokens[index + 1])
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
