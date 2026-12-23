"""Argument registration for the read-only GitHub build-issue intake."""

from __future__ import annotations

from typing import Any


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "build-issue",
        help="Check a GitHub issue and record a safe intake decision",
        description=(
            "Read one issue through staged GitHub checks and record its decision. "
            "This command never builds, edits, or opens a pull request."
        ),
    )
    parser.add_argument("number", type=int, help="Issue number in the current GitHub repository")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
