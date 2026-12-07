"""The closed allowlist of commands closeout may run (D5).

A table in code, never declaration data: a new entry is a reviewed change. Every
token of ``argv`` must equal a subcommand word or a flag exactly, so argparse's
unambiguous-prefix matching cannot widen what runs (``--no-ref`` would parse as
``--no-refresh``). No ``=value``, no value flag, no positional. Live and mutating
commands are refused by name.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


class RefusalError(Exception):
    """A named refusal: the message names the token that was refused."""


@dataclass(frozen=True)
class Entry:
    """One allowlisted command: its subcommand words and its flags."""

    words: tuple[str, ...]
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


#: Initial entries [P], fixed by task 1.2 after reading each handler.
ENTRIES: tuple[Entry, ...] = (
    Entry(words=("doctor",), optional=("--json",)),
    Entry(
        words=("eligibility",),
        required=("--no-refresh",),
        optional=("--json", "--no-pager", "--verified", "--frontier", "--reasoning"),
    ),
)

_DENIED_WORDS = frozenset({"orchestrate", "autodev", "bench", "setup", "serve", "acceptance"})
_DENIED_FLAGS = ("--fix", "--allow-live")


def _is_denied(token: str) -> bool:
    return token in _DENIED_WORDS or any(token.startswith(flag) for flag in _DENIED_FLAGS)


def match(argv: Sequence[str]) -> Entry:
    """Return the entry ``argv`` names, or raise a refusal naming the token."""
    tokens = list(argv)
    if not tokens:
        raise RefusalError("refused: no command")
    for token in tokens:
        if _is_denied(token):
            raise RefusalError(f"refused: {token}")
    for entry in ENTRIES:
        words = entry.words
        if tuple(tokens[: len(words)]) != words:
            continue
        flags = set(entry.required) | set(entry.optional)
        for token in tokens[len(words) :]:
            if not token.startswith("-") or "=" in token or token not in flags:
                raise RefusalError(f"refused: {token}")
        for flag in entry.required:
            if flag not in tokens:
                raise RefusalError(f"refused: missing {flag}")
        return entry
    raise RefusalError(f"refused: {tokens[0]}")
