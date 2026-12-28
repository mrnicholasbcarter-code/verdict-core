"""``verdict closeout run|status|reset``: the command line over the closeout cycle.

Exit codes: 0 when every story progressed or waits, 1 for any other outcome, 2 for a refused
identity (D2), 3 when another invocation holds the lock. ``status`` reads the ledger and the
declarations only: no lock, no identity check, no process, no write.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from verdict.closeout import cycle, declaration, execute, identity, ledger, status

EXIT_OK = 0
EXIT_OTHER = 1
EXIT_REFUSED = 2
EXIT_BUSY = 3


@dataclass(frozen=True)
class Context:
    """What one invocation needs from outside: the runtime, the clock and the streams.

    ``runtime`` is called only by ``run`` and ``reset``; it is where the identity check lives.
    ``decl_dir`` overrides where declarations are read (default: ``proof/closeout`` of the
    installed main for ``run``/``reset``, of this package's root for ``status``).
    """

    runtime: Callable[[], cycle.Runtime]
    clock: Callable[[], datetime]
    out: TextIO
    err: TextIO
    decl_dir: Path | None = None


def _declaration_dir(ctx: Context, root: Path) -> Path:
    return ctx.decl_dir if ctx.decl_dir is not None else root / "proof" / "closeout"


def _stamp(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _entry_count(story: str) -> int:
    try:
        return len(ledger.replay(story))
    except ledger.LedgerCorruptError:
        return 0


def _new_skip_reasons(story: str, since: int) -> str | None:
    """The skip reasons this invocation recorded after the first ``since`` entries."""
    try:
        entries = ledger.replay(story)[since:]
    except ledger.LedgerCorruptError:
        return None
    seen: list[str] = []
    for entry in entries:
        reason = entry.fields.get("reason") if entry.kind == "skip" else None
        if reason and str(reason) not in seen:
            seen.append(str(reason))
    return ", ".join(seen) or None


def _line(result: cycle.StoryResult, reason: str | None) -> str:
    parts = [f"{result.story}: {result.state}"]
    if reason:
        parts.append(f"({reason})")
    if result.until is not None:
        parts.append(f"until {_stamp(result.until)}")
    if result.failed_cycles:
        parts.append(f"failed_cycles={result.failed_cycles}")
    if result.draft:
        parts.append(f"draft={result.draft}")
    return " ".join(parts)


def _selected(
    ctx: Context, results: list[declaration.LoadResult], story: str | None
) -> list[declaration.LoadResult] | None:
    if story is None:
        return results
    chosen = [r for r in results if r.story == story]
    if not chosen:
        print(f"closeout: no declaration for story {story!r}", file=ctx.err)
        return None
    return chosen


def _report_refused(ctx: Context, loaded: declaration.LoadResult) -> None:
    for refusal in loaded.refusals:
        print(f"{loaded.story}: refused ({refusal.field}: {refusal.reason})", file=ctx.out)


def _guarded(ctx: Context, body: Callable[[cycle.Runtime], int]) -> int:
    """Identity first (read-only), then the lock around ``body``."""
    try:
        runtime = ctx.runtime()
    except identity.IdentityRefusalError as exc:
        print(f"closeout: refused identity ({exc.reason}): {exc.detail}", file=ctx.err)
        return EXIT_REFUSED
    try:
        with ledger.lock():
            return body(runtime)
    except ledger.LockHeldError:
        print("closeout: another invocation holds the lock", file=ctx.err)
        return EXIT_BUSY


def run_command(ctx: Context, story: str | None = None) -> int:
    def body(runtime: cycle.Runtime) -> int:
        root = _declaration_dir(ctx, runtime.installed.root)
        chosen = _selected(ctx, declaration.load_declarations(root), story)
        if chosen is None:
            return EXIT_OTHER
        code = EXIT_OK
        for loaded in chosen:
            if loaded.declaration is None or not loaded.ok:
                _report_refused(ctx, loaded)
                code = EXIT_OTHER
                continue
            before = _entry_count(loaded.declaration.story)
            result = cycle.run_story(loaded.declaration, runtime)
            reason = result.reason or _new_skip_reasons(result.story, before)
            print(_line(result, reason), file=ctx.out)
            if result.exit_code != 0:
                code = EXIT_OTHER
        return code

    return _guarded(ctx, body)


def reset_command(ctx: Context, story: str) -> int:
    def body(runtime: cycle.Runtime) -> int:
        root = _declaration_dir(ctx, runtime.installed.root)
        chosen = _selected(ctx, declaration.load_declarations(root), story)
        if chosen is None:
            return EXIT_OTHER
        loaded = chosen[0]
        if loaded.declaration is None or not loaded.ok:
            _report_refused(ctx, loaded)
            return EXIT_OTHER
        result = cycle.reset_story(loaded.declaration, runtime)
        print(_line(result, result.reason), file=ctx.out)
        recorded = result.reason != "not_needs_person" and result.state != cycle.LEDGER_CORRUPT
        return EXIT_OK if recorded else EXIT_OTHER

    return _guarded(ctx, body)


def status_command(ctx: Context, *, as_json: bool = False) -> int:
    """Derive every story's state from its ledger and declaration. Never writes or spawns."""
    root = _declaration_dir(ctx, identity.package_root())
    rows: list[dict[str, Any]] = []
    for loaded in declaration.load_declarations(root):
        row: dict[str, Any] = {"story": loaded.story, "loaded": False, "refusals": []}
        if loaded.declaration is None or not loaded.ok:
            row.update(state="refused", reason=None, until=None, failed_cycles=0, seq=None)
            row["refusals"] = [{"field": r.field, "reason": r.reason} for r in loaded.refusals]
        else:
            result = status.story_status(loaded.declaration, ctx.clock)
            row.update(
                loaded=True,
                state=result.state,
                reason=result.reason,
                until=_stamp(result.until),
                failed_cycles=result.failed_cycles,
                seq=result.seq,
            )
            if result.draft:
                row["draft"] = result.draft
        rows.append(row)
    if as_json:
        print(json.dumps({"stories": rows}, indent=2, sort_keys=True), file=ctx.out)
        return EXIT_OK
    for row in rows:
        detail = f" ({row['reason']})" if row["reason"] else ""
        if row["until"]:
            detail += f" until {row['until']}"
        if row.get("draft"):
            detail += f" draft={row['draft']}"
        for refusal in row["refusals"]:
            detail += f" [{refusal['field']}: {refusal['reason']}]"
        print(f"{row['story']}: {row['state']}{detail}", file=ctx.out)
    return EXIT_OK


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _production_runtime() -> cycle.Runtime:
    root = identity.package_root()
    installed = identity.check_installed_main(execute.make_run(root), root=root)
    return cycle.production_runtime(installed)


def production_context() -> Context:
    return Context(_production_runtime, _utc_now, sys.stdout, sys.stderr)


def _proof_mode_measurements(args: argparse.Namespace) -> int:
    """Fail closed unless proof-mode closeout can read all ten S06 metrics."""
    from verdict.orchestration.s06_metrics import (
        METRIC_NAMES,
        S06MetricsError,
        require_complete_metrics,
        require_non_null_metrics,
    )

    path_value = getattr(args, "measurement_output", None)
    if not path_value:
        print("closeout: --proof-mode requires --measurement-output", file=sys.stderr)
        return EXIT_OTHER
    path = Path(path_value)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"closeout: measurement file unreadable: {exc}", file=sys.stderr)
        return EXIT_OTHER
    try:
        if isinstance(payload, dict) and "metrics" in payload:
            metrics = require_complete_metrics(payload)
        elif isinstance(payload, dict) and "aggregate" in payload:
            metrics = require_complete_metrics(payload["aggregate"])
        else:
            raise S06MetricsError("measurement file missing metrics")
    except S06MetricsError as exc:
        print(f"closeout: {exc}", file=sys.stderr)
        return EXIT_OTHER
    missing = [name for name in METRIC_NAMES if name not in metrics]
    if missing:
        print("closeout: missing metric fields: " + ", ".join(missing), file=sys.stderr)
        return EXIT_OTHER
    try:
        require_non_null_metrics(metrics)
    except S06MetricsError as exc:
        print(f"closeout: {exc}", file=sys.stderr)
        return EXIT_OTHER
    print(json.dumps({"proof_mode": True, "metrics": metrics}, sort_keys=True))
    return EXIT_OK


def main(args: argparse.Namespace) -> int:
    """Entry point for the parsed ``verdict closeout`` arguments."""
    ctx = production_context()
    action = args.closeout_action
    if action == "run":
        if getattr(args, "proof_mode", False):
            code = _proof_mode_measurements(args)
            if code != 0:
                return code
        return run_command(ctx, args.story)
    if action == "status":
        return status_command(ctx, as_json=args.json)
    return reset_command(ctx, args.story)
