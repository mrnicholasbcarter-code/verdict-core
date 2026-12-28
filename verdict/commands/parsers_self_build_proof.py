"""Argument registration for ``verdict self-build-proof``."""

from __future__ import annotations

from typing import Any

from verdict.orchestration.s06_faults import FAULT_TYPES


def register(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "self-build-proof",
        help="Run the S06 self-build proof: doctor, story lifecycle, metrics, labeled faults",
    )
    parser.add_argument(
        "--issue",
        type=int,
        default=None,
        help="GitHub issue number to prove (default: smallest eligible open story)",
    )
    parser.add_argument(
        "--consecutive",
        type=int,
        default=1,
        help="Number of eligible stories to run sequentially (default: 1)",
    )
    parser.add_argument(
        "--fault",
        choices=FAULT_TYPES,
        default=None,
        help="Inject one labeled S06 fault and record recovery",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Directory for the proof report, measurements and fault evidence",
    )
    parser.add_argument(
        "--interventions-manual",
        type=int,
        required=True,
        help="Count of manual implementation or coordination interventions",
    )
    parser.add_argument(
        "--interventions-authorized",
        type=int,
        required=True,
        help="Count of authorized approvals (ADR-052, risk tier, opt-in)",
    )
    parser.add_argument("--json", action="store_true", help="Print the proof result as JSON")
