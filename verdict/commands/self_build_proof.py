"""``verdict self-build-proof`` command handler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from verdict.orchestration.self_build_proof import (
    SelfBuildProof,
    SelfBuildProofError,
    production_ports,
)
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
    output = getattr(args, "output", None)
    output_dir = Path(output) if output else verdict_home() / "self-build-proof"
    runner = SelfBuildProof(
        ports=production_ports(),
        output_dir=output_dir,
        consecutive=consecutive,
        fault=getattr(args, "fault", None),
        merge_authorized=False,
        interventions_manual=0,
        interventions_authorized=0,
    )
    try:
        report = runner.run_proof(issue)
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
    return 0
