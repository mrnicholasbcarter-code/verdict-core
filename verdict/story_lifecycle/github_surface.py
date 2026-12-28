"""Fixed GitHub write surface for the lifecycle. Merge and labels stay forbidden."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

ALLOWED_LABELS = frozenset({"wip"})
FORBIDDEN_TOKENS = frozenset({"merge", "merge:auto", "acceptance-red"})
_LABEL_FLAGS = frozenset({"--add-label", "--remove-label", "--label", "-l"})
_ALLOWED_GH_PR_ACTIONS = frozenset(
    {"create", "edit", "view", "list", "checks", "ready", "comment", "diff"}
)
_ALLOWED_GH_RUN_ACTIONS = frozenset({"list", "view", "watch"})
_ALLOWED_EXECUTABLES = frozenset({"gh", "git"})
_CONTROL_CHARS = ("\x00", "\n", "\r")
_GIT_LONG_LABEL_FLAGS = frozenset({"--add-label", "--remove-label", "--label"})
_GIT_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C", "--git-dir", "--work-tree", "--namespace"})
_GIT_DENIED_OPTIONS = frozenset(
    {
        "-c",
        "--config-env",
        "--exec-path",
        "--upload-pack",
        "--receive-pack",
        "--exec",
        "--super-prefix",
    }
)
_GIT_READ_ONLY_VERBS = frozenset(
    {
        "blame",
        "branch",
        "cat-file",
        "check-attr",
        "check-ignore",
        "count-objects",
        "describe",
        "diff",
        "diff-files",
        "diff-tree",
        "for-each-ref",
        "grep",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "status",
        "symbolic-ref",
        "var",
        "version",
    }
)


def _extract_label_args(tokens: Sequence[str]) -> tuple[bool, bool, list[str]]:
    """Return (saw_label_flag, saw_remove_label, label_values)."""
    saw_flag = False
    saw_remove = False
    labels: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        low = token.lower()
        if "=" in token:
            flag, value = token.split("=", 1)
            flag_low = flag.lower()
            if flag_low in _LABEL_FLAGS:
                saw_flag = True
                if flag_low == "--remove-label":
                    saw_remove = True
                labels.append(value)
                index += 1
                continue
        if low in _LABEL_FLAGS:
            saw_flag = True
            if low == "--remove-label":
                saw_remove = True
            if index + 1 < len(tokens):
                labels.append(tokens[index + 1])
                index += 2
                continue
        index += 1
    return saw_flag, saw_remove, labels


def _gh_action_is_allowed(lowered: Sequence[str]) -> bool:
    if len(lowered) < 2:
        return False
    group = lowered[1]
    if group == "api" or group == "issue":
        return False
    if group == "label":
        return len(lowered) >= 3 and lowered[2] == "list"
    if group == "pr":
        return len(lowered) >= 3 and lowered[2] in _ALLOWED_GH_PR_ACTIONS
    if group == "run":
        return len(lowered) >= 3 and lowered[2] in _ALLOWED_GH_RUN_ACTIONS
    if group == "repo":
        return len(lowered) >= 3 and lowered[2] == "view"
    return False


def _git_read_is_allowed(tokens: Sequence[str]) -> bool:
    for token in tokens[1:]:
        name = token.split("=", 1)[0]
        if name in _GIT_DENIED_OPTIONS or (token.startswith("-c") and not token.startswith("--")):
            return False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("-"):
            name = token.split("=", 1)[0]
            if "=" not in token and name in _GIT_GLOBAL_OPTIONS_WITH_VALUE:
                index += 2
                continue
            index += 1
            continue
        return token.lower() in _GIT_READ_ONLY_VERBS
    return False


def command_is_allowed(argv: Sequence[str]) -> bool:
    tokens = [str(part) for part in argv]
    if not tokens:
        return False
    if any(any(bad in token for bad in _CONTROL_CHARS) for token in tokens):
        return False
    lowered = [token.lower() for token in tokens]
    if any(token in FORBIDDEN_TOKENS or token.endswith(":auto") for token in lowered):
        return False
    if "merge" in lowered:
        return False
    exe = Path(tokens[0]).name.lower()
    if exe not in _ALLOWED_EXECUTABLES:
        return False
    if exe == "gh":
        if not _gh_action_is_allowed(lowered):
            return False
        saw_flag, saw_remove, labels = _extract_label_args(tokens)
        if saw_flag:
            if saw_remove:
                return False
            return bool(labels) and all(label in ALLOWED_LABELS for label in labels)
        return True
    if any(token.split("=", 1)[0].lower() in _GIT_LONG_LABEL_FLAGS for token in tokens[1:]):
        return False
    return _git_read_is_allowed(tokens)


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
