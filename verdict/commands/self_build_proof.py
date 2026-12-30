"""``verdict self-build-proof`` command handler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from verdict.orchestration.self_build_proof import SelfBuildProofError, run_proof_entry
from verdict.paths import verdict_home


def main(args: argparse.Namespace) -> int:
    consecutive = int(getattr(args, "consecutive", 1) or 1)
    if consecutive < 1:
        print("self-build-proof: --consecutive must be a positive integer", file=sys.stderr)
        return 2
    issue = getattr(args, "issue", None)
    if issue is not None and int(issue) <= 0:
        print("self-build-proof: --issue must be a positive integer", file=sys.stderr)
        return 2
    manual = getattr(args, "interventions_manual", None)
    authorized = getattr(args, "interventions_authorized", None)
    if manual is None or authorized is None:
        print(
            "self-build-proof: --interventions-manual and --interventions-authorized are required",
            file=sys.stderr,
        )
        return 2
    output = getattr(args, "output", None)
    output_dir = Path(output) if output else verdict_home() / "self-build-proof"
    try:
        report = run_proof_entry(
            issue,
            output_dir=output_dir,
            consecutive=consecutive,
            fault=getattr(args, "fault", None),
            interventions_manual=int(manual),
            interventions_authorized=int(authorized),
        )
    except SelfBuildProofError as exc:
        print(f"self-build-proof: {exc}", file=sys.stderr)
        return 2
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(f"self-build-proof: wrote {output_dir / 'SELF_BUILD_PROOF.md'}")
        print(f"runs: {len(report['runs'])} repeatability={report['repeatability']}")
        for run in report["runs"]:
            print(f"- #{run['issue']} claim={run['claim']} state={run['story'].get('state')}")
    if report.get("proof_ok") is not True:
        return 2
    return 0
