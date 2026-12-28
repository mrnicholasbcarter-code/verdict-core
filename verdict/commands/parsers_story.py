"""Argument registration for the durable story runner."""

from __future__ import annotations

from typing import Any


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "story",
        help="Advance or watch a durable story",
        description="Run or inspect the checked story intake through the durable lifecycle.",
    )
    commands = parser.add_subparsers(dest="story_command", required=True)
    run_parser = commands.add_parser("run", help="Advance one issue through the story lifecycle")
    run_parser.add_argument(
        "number", type=int, help="Issue number in the current GitHub repository"
    )
    run_parser.add_argument(
        "--capacity", default="", help="Optional live capacity filter (e.g. free,subscription)"
    )
    run_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    watch_parser = commands.add_parser("watch", help="Watch one issue without advancing it")
    watch_parser.add_argument(
        "number", type=int, help="Issue number in the current GitHub repository"
    )
    watch_parser.add_argument(
        "--no-motion", action="store_true", help="Disable decorative animation"
    )

    clear_parser = commands.add_parser(
        "clear-block", help="Clear a BLOCKED story back to INTAKE with an operator reason"
    )
    clear_parser.add_argument(
        "number", type=int, help="Issue number in the current GitHub repository"
    )
    clear_parser.add_argument("--reason", default=None, help="Operator reason for clearing BLOCKED")
    clear_parser.add_argument(
        "--replan", action="store_true", help="Authorize one replacement of a proven unused plan"
    )
    clear_parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
