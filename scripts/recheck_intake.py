"""Check one pinned acceptance for #1270 task 8.9 without starting any work."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from verdict.intake import IntakeExpectation, recheck_eligibility
from verdict.paths import verdict_home
from verdict.repository_identity import resolve_repository


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("issue", type=int)
    parser.add_argument("seq", type=int)
    parser.add_argument("digest")
    args = parser.parse_args(argv)
    if args.issue < 1:
        parser.error("issue must be positive")
    try:
        expected = IntakeExpectation(args.seq, args.digest)
        identity = resolve_repository(Path.cwd())
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    result = recheck_eligibility(
        identity.repository,
        args.issue,
        home=verdict_home(),
        root=identity.root,
        expected=expected,
        authorize=lambda _: None,
    )
    print(json.dumps({"status": result.status, "reason": result.reason}))
    return {"eligible": 0, "refused": 3, "failed": 4}[result.status]


if __name__ == "__main__":
    raise SystemExit(main())
