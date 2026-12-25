"""Argument registration for ``verdict deliver``."""

from __future__ import annotations

import argparse
import math
from typing import Any

from verdict.orchestration.deliver_publish import DEFAULT_PUSH_TIMEOUT_S

EXIT_REFUSED = 3
EXIT_FAILED = 4
#: Minutes the ready gate waits for checks by default; ``ready_gate.DEFAULT_CI_DEADLINE_S``
#: is the same value in seconds (pinned by ``tests/test_deliver_ready_wiring.py``).
DEFAULT_CI_DEADLINE_MINUTES = 60.0


def finite_positive_minutes(value: str) -> float:
    """argparse type for ``--ci-deadline``: a finite number of minutes greater than zero.

    ``float`` alone accepts ``nan``, ``inf`` and negatives, which would make the wait
    unbounded (``remaining <= 0`` never holds) or zero. A value whose conversion to
    seconds is not finite (for example ``1e308``) is rejected too.
    """
    try:
        minutes = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of minutes") from None
    if not math.isfinite(minutes) or not math.isfinite(minutes * 60) or minutes <= 0:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a finite number of minutes greater than zero"
        )
    return minutes


def repair_attempt_cap(value: str) -> int:
    """argparse type for ``--ci-repair-attempts``: an integer from 0 through 2."""
    try:
        attempts = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an attempt count") from None
    if attempts < 0 or attempts > 2:
        raise argparse.ArgumentTypeError(f"{value!r} is outside the repair attempt bound of 2")
    return attempts


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "deliver",
        help="Deliver a verified COMPLETE run as a draft pull request",
        description=(
            "Turn a verified COMPLETE orchestrate run into a draft pull request. "
            f"Exit codes: 0 delivered, reused or dry-run; {EXIT_REFUSED} refused "
            f"(the run is not eligible); {EXIT_FAILED} publish failed."
        ),
    )
    parser.add_argument("run", help="Run id (under --runs-dir) or path to a run directory")
    parser.add_argument(
        "--issue", type=int, required=True, help="GitHub issue number the pull request refers to"
    )
    parser.add_argument(
        "--issue-title", default="", help="Issue title; only used to build the branch slug"
    )
    parser.add_argument(
        "--base", default="main", help="Base branch for the pull request (default: main)"
    )
    parser.add_argument("--runs-dir", default=".verdict/runs", help="Orchestration runs directory")
    parser.add_argument(
        "--repo",
        default=None,
        metavar="DIR",
        help="Checkout used to resolve the target origin repository (default: git top-level of cwd)",
    )
    parser.add_argument(
        "--push-from",
        default=None,
        metavar="DIR",
        help="Push from exactly this clean directory at the integration commit instead of a push worktree",
    )
    parser.add_argument(
        "--manual-unbound",
        action="store_true",
        help="Explicit operator manual delivery of an unbound run (confirmed missing binding)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned branch, title and body; push and create nothing",
    )
    parser.add_argument(
        "--ci-deadline",
        type=finite_positive_minutes,
        default=DEFAULT_CI_DEADLINE_MINUTES,
        metavar="MINUTES",
        help=(
            "Minutes (finite, greater than zero) to wait for checks before the ready gate "
            "stops (default: 60)"
        ),
    )
    parser.add_argument(
        "--push-timeout",
        type=finite_positive_minutes,
        default=DEFAULT_PUSH_TIMEOUT_S / 60.0,
        metavar="MINUTES",
        help=(
            "Minutes (finite, greater than zero) allowed for git push, including the "
            "repository's pre-push hook (default: 30)"
        ),
    )
    parser.add_argument(
        "--no-ready",
        action="store_true",
        help="Skip the ready gate; the pull request stays a draft",
    )
    parser.add_argument(
        "--ci-repair-attempts",
        type=repair_attempt_cap,
        default=2,
        metavar="N",
        help="Repair attempt cap, from 0 through 2 (default: 2). Does not enable repair writes.",
    )
    parser.add_argument("--json", action="store_true", help="Output the outcome as JSON")
