"""Event logs of a finished story run, in the order the runtime writes them."""

from __future__ import annotations

import json
from typing import Any


def run_event(seq: int, kind: str, **data: Any) -> str:
    return json.dumps({"seq": seq, "at": "t", "type": kind, "data": data}) + "\n"


def reviewed_events(seq: int, commit: Any) -> str:
    """The integration of ``commit``, its passing barrier and its passing review (3 events)."""
    return (
        run_event(seq, "integrate", ok=True, commit=commit)
        + run_event(seq + 1, "barrier", name="integration", ok=True)
        + run_event(seq + 2, "review", status="PASS", route_id="cx/reviewer", blocking=0)
    )


def completed_events(commit: str) -> str:
    return reviewed_events(1, commit) + run_event(
        4, "run_finished", outcome="COMPLETE", integration_ref=commit
    )
