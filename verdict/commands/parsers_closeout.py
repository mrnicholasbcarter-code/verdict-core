"""Argument registration for ``verdict closeout``."""

from typing import Any


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "closeout", help="Run the post-merge closeout cycle for declared stories"
    )
    actions = parser.add_subparsers(dest="closeout_action", required=True)
    run = actions.add_parser("run", help="Run one cycle step for each story (or one story)")
    run.add_argument("--story", default=None, help="Only this story")
    run.add_argument(
        "--proof-mode",
        action="store_true",
        help="Require S06 measurement data and include it in the closeout output",
    )
    run.add_argument(
        "--measurement-output",
        default=None,
        metavar="PATH",
        help="S06 measurements JSON written by a proof run",
    )
    status = actions.add_parser(
        "status", help="Show every story's state; spawns and writes nothing"
    )
    status.add_argument("--json", action="store_true", help="Machine-readable output")
    reset = actions.add_parser("reset", help="Restart a story that needs a person")
    reset.add_argument("story", help="The story to reset")
