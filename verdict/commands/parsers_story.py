"""Argument registration for the durable story runner."""

from __future__ import annotations

from typing import Any


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "story",
        help="Advance a durable story lifecycle",
        description="Run the checked story intake through the deterministic lifecycle controller.",
    )
    run = parser.add_subparsers(dest="story_command", required=True)
    run_parser = run.add_parser("run", help="Advance one issue through the story lifecycle")
    run_parser.add_argument(
        "number", type=int, help="Issue number in the current GitHub repository"
    )
    run_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    clear_parser = run.add_parser(
        "clear-block", help="Clear a BLOCKED story back to INTAKE with an operator reason"
    )
    clear_parser.add_argument(
        "number", type=int, help="Issue number in the current GitHub repository"
    )
    clear_parser.add_argument("--reason", default=None, help="Operator reason for clearing BLOCKED")
    clear_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
