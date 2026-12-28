"""``verdict orchestrate | watch | receipt | eligibility`` — the orchestration CLI surface.

All four commands are thin: they wire live OmniRoute discovery into the
orchestration components and render with ``verdict.orchestration.tui``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from verdict.orchestration.executors import FaultInjectionState

from verdict.orchestration.contracts import CapacityClass, WorkerExecutor
from verdict.orchestration.eligibility_report import build_selector, prime_visibility_report
from verdict.orchestration.harness import DEFAULT_REGISTRY, ExecutionTarget
from verdict.orchestration.runtime import DispatchAuthority, RuntimePolicy

DEFAULT_RUNS = Path(".verdict") / "runs"


class _ExplicitPrefer(argparse.Action):
    """Keep the legacy default while detecting an explicit eligibility preference."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        namespace._prefer_explicit = True


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _capacity_filter(raw: str) -> tuple[str, ...]:
    values = tuple(part.strip() for part in raw.split(","))
    if not values or any(v not in {"free", "subscription", "metered", "unknown"} for v in values):
        raise argparse.ArgumentTypeError("expected comma-separated economic classes")
    return tuple(dict.fromkeys(values))


# METERED and UNKNOWN capacity can never be in the tier-0 escalation set.
_ESCALATION_TIER0_BASE = frozenset({CapacityClass.SUBSCRIPTION, CapacityClass.FREE})


def _attempts_for_pool(discovered_count: int, explicit: int | None) -> int:
    """Size the dispatch attempt ceiling from discovery, not from admissible supply."""
    if explicit is not None:
        return explicit
    if discovered_count >= 500:
        return 12
    if discovered_count >= 50:
        return 8
    return 4


def _escalation_tier0_cap(capacity_filter: tuple[str, ...]) -> frozenset[CapacityClass]:
    """Derive the tier-0 escalation capacity class restriction from --capacity.

    The escalation set is always a subset of {SUBSCRIPTION, FREE}; METERED and
    UNKNOWN routes are never selected through escalation regardless of the
    operator's --capacity flag.

    - No --capacity flag (empty tuple)  → {SUBSCRIPTION, FREE}  (full default)
    - --capacity free                   → {FREE}
    - --capacity subscription           → {SUBSCRIPTION}
    - --capacity free,subscription      → {SUBSCRIPTION, FREE}
    - --capacity metered                → frozenset()  (no tier-0 escalation)

    An empty return value means "no tier-0 escalation is possible": the runtime
    will emit 'escalation_exhausted' rather than selecting a subscription/free
    tier-0 route.  This respects the operator's intent — if they filtered to
    metered-only, escalation must not silently pick a subscription route.
    """
    if not capacity_filter:
        return _ESCALATION_TIER0_BASE
    allowed = frozenset(CapacityClass(v) for v in capacity_filter)
    return _ESCALATION_TIER0_BASE & allowed


# Planner constraints are prompt text; keep them a small, reviewable input.
MAX_CONSTRAINTS_BYTES = 8 * 1024


def add_parsers(subparsers: Any) -> None:
    orch = subparsers.add_parser(
        "orchestrate", help="Goal -> frontier plan -> DAG -> parallel workers -> review -> receipt"
    )
    orch.add_argument("goal", nargs="?", help="High-level goal (omit with --resume)")
    orch.add_argument("--repo", default=".", help="Git repository to change (default: .)")
    orch.add_argument("--graph", help="Use a pre-built WorkGraph JSON instead of frontier planning")
    orch.add_argument("--resume", metavar="RUN_ID", help="Resume a run from its durable state")
    orch.add_argument(
        "--openspec-change", metavar="ID", help="OpenSpec change id under repo/openspec/changes"
    )
    orch.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    orch.add_argument(
        "--constraints-file",
        metavar="PATH",
        help=(
            "UTF-8 text the planner must follow (CONSTRAINTS: section), e.g. lessons "
            f"from an earlier run; at most {MAX_CONSTRAINTS_BYTES} bytes, digest recorded"
        ),
    )
    orch.add_argument(
        "--gateway", default=os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128")
    )
    orch.add_argument(
        "--serve-url",
        default=None,
        metavar="URL",
        help=(
            "verdict serve address for workers that route through it (the opencode executor); "
            "default: VERDICT_SERVE_URL, else http://127.0.0.1:8000"
        ),
    )
    orch.add_argument(
        "--allow-reroute-confirmations",
        action="store_true",
        help=(
            "Consent to one bounded batch (8 one-token confirmations, 1 MiB, 120 s) "
            "for worker routes deferred by the first-pass cap on a reroute; never "
            "widens admission, metered or unknown-cost routes are excluded"
        ),
    )
    orch.add_argument("--max-parallel", type=int, default=3)
    orch.add_argument(
        "--max-attempts-per-node",
        type=_positive_int,
        default=None,
        help="Per-node attempts before BLOCKED (default: scales with the discovered pool)",
    )
    orch.add_argument(
        "--capacity",
        type=_capacity_filter,
        default=(),
        help="Hard economic-class filter, e.g. free,subscription (default: unchanged)",
    )
    orch.add_argument(
        "--attempt-timeout",
        type=float,
        default=900,
        help="Seconds per worker attempt (default and maximum: 900)",
    )
    orch.add_argument("--run-deadline", type=float, default=3600)
    orch.add_argument(
        "--prefer",
        default="claude",
        help="Comma-separated provider preference among SUBSCRIPTION capacity "
        "(ranking policy, not a fallback chain)",
    )
    orch.add_argument(
        "--scope",
        default="",
        help="Comma-separated route prefixes allowed (e.g. cc/,cx/); empty = all",
    )
    orch.add_argument("--no-review", action="store_true", help="Skip OCR review (run ends BLOCKED)")
    orch.add_argument(
        "--review-token-budget",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "OCR token budget (positive integer, max 4000000). "
            "Overrides auto-scaling and VERDICT_REVIEW_TOKEN_BUDGET. "
            "Default: auto-scaled from changed-file total bytes."
        ),
    )
    orch.add_argument(
        "--inject",
        action="append",
        default=[],
        metavar="ROUTE=FAULT[,FAULT]",
        help="Chaos: inject faults for a route (quota, rate_limit, auth, payment, "
        "forbidden, server, timeout, transport, empty, no_final, malformed, "
        "hang, mismatch); ROUTE may be an exact route, a provider 'cc/*', "
        "a node '@node_id', the N-th executor call '#N' (planning is #1), "
        "the N-th worker dispatch 'worker#N' (planner calls do not count), or '*'",
    )
    orch.add_argument(
        "--state-file",
        help="Health/cooldown state file (default ~/.verdict/"
        "orchestration-health.json); chaos runs use a per-run file so injected "
        "faults never cool down real capacity for later runs",
    )
    orch.add_argument("--plain", action="store_true", help="ASCII narrative instead of live view")
    orch.add_argument("--json", action="store_true", help="Print the final receipt JSON")
    orch.add_argument(
        "--executor",
        choices=tuple(DEFAULT_REGISTRY.names()),
        default=DEFAULT_REGISTRY.default_name(),
        help=f"Worker executor backend (default: {DEFAULT_REGISTRY.default_name()}). "
        "Backends are the registered HarnessAdapter names. OpenCode, the default, runs each "
        "coding node as a full edit-test-fix loop through 'verdict serve'; it needs the "
        "pinned opencode binary, a running 'verdict serve' and the worker signing key "
        "('verdict setup --apply --allow host.serve' creates it). A machine without them "
        "ends the run in a harness_configuration block that says so; it never falls back "
        "to another executor. --executor direct-gateway selects the previous default (one "
        "gateway call per node, no agent harness). Prime Agent is an optional harness: "
        "select it with --executor prime-headless (the legacy alias 'prime' resolves to "
        "prime-headless).",
    )
    orch.add_argument(
        "--planner-executor",
        choices=("direct-gateway",),
        default="direct-gateway",
        help="Planner executor backend (answer-only; default: direct-gateway)",
    )
    orch.add_argument(
        "--executor-map",
        metavar="NODE=BACKEND[,NODE=BACKEND,...]",
        default="",
        help=(
            "Route specific nodes to a named executor backend; unmapped nodes use "
            "--executor as the default.  Format: comma-separated node_id=backend pairs "
            "where backend is a registered HarnessAdapter name "
            f"({', '.join(DEFAULT_REGISTRY.names())}). "
            "Example: --executor-map node-1=prime-headless,node-2=direct-gateway. "
            "When any mapping is provided the run automatically uses MixedExecutor; "
            "--executor sets the fallback for unmapped nodes."
        ),
    )
    orch.add_argument(
        "--proof-mode",
        action="store_true",
        help="Enable S06 proof hooks: labeled fault injection and measurement emission",
    )
    orch.add_argument(
        "--fault",
        choices=("planner_timeout", "worker_crash", "ci_failure", "network_partition"),
        default=None,
        help="S06 labeled fault; requires --proof-mode",
    )
    orch.add_argument(
        "--measurement-output",
        default=None,
        metavar="PATH",
        help="Write S06 measurements JSON after the run; requires --proof-mode",
    )
    orch.add_argument(
        "--issue-created-at",
        default=None,
        metavar="TIMESTAMP",
        help="GitHub issue created_at for S06 metrics; required with --measurement-output",
    )
    orch.add_argument(
        "--interventions-manual",
        type=int,
        default=None,
        help="Manual intervention count for S06 metrics; required with --measurement-output",
    )
    orch.add_argument(
        "--interventions-authorized",
        type=int,
        default=None,
        help="Authorized approval count for S06 metrics; required with --measurement-output",
    )

    watch = subparsers.add_parser("watch", help="Live view of a Verdict orchestration run")
    watch.add_argument("run", help="Run id or run directory")
    watch.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    watch.add_argument("--once", action="store_true", help="Render the current state and exit")
    watch.add_argument("--node", metavar="N", help="Select a recorded worker node")
    watch.add_argument(
        "--panel",
        choices=("routing", "context", "receipt", "health"),
        help="Open an inspection panel",
    )
    watch.add_argument(
        "--replay",
        action="store_true",
        help="Replay mode: drive TUI from completed run's events.jsonl with timing",
    )
    watch.add_argument(
        "--speed", type=float, default=1.0, help="Replay speed multiplier (default: 1.0)"
    )

    rec = subparsers.add_parser("run-receipt", help="Show and verify an orchestration run receipt")
    rec.add_argument("run", help="Run id or run directory")
    rec.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    rec.add_argument("--json", action="store_true")

    met = subparsers.add_parser("metrics", help="Compute efficiency metrics from verified receipts")
    met.add_argument(
        "path",
        nargs="?",
        help="Run directory, runs directory root or run id (wins over --runs-dir)",
    )
    met.add_argument(
        "--runs-dir",
        default=str(DEFAULT_RUNS),
        help="Runs directory root (used when no path is given, or path is a run id)",
    )
    met.add_argument("--json", action="store_true", help="Print JSON output")
    met.add_argument(
        "--daily",
        action="store_true",
        help="Show M0 headline metric report (accepted/paid share) across all runs",
    )
    met.add_argument(
        "--since",
        default=None,
        metavar="DATE",
        help="Filter to runs started on or after DATE (YYYY-MM-DD)",
    )

    from verdict.orchestration import supervisor

    supervisor.add_parser(subparsers)

    improve = subparsers.add_parser(
        "improve",
        help="Run one improvement cycle: supervised run, measure, learn a lesson for the next",
    )
    improve.add_argument("goal", nargs="?", help="Goal for the supervised orchestrate run")
    count = improve.add_mutually_exclusive_group(required=True)
    count.add_argument("--once", action="store_true", help="Run exactly one cycle")
    count.add_argument(
        "--verify",
        action="store_true",
        help="Recompute every measured cycle from its run receipt; runs nothing",
    )
    count.add_argument(
        "--cycles",
        type=int,
        metavar="N",
        help="Run up to N cycles (at most 5); stop at MET, a refused relaunch, or a lesson "
        "that needs the operator",
    )
    improve.add_argument("--repo", default=".", help="Git repository to change (default: .)")
    improve.add_argument("--runs-dir", required=True, help="Directory for run directories")
    improve.add_argument(
        "--cycles-dir", required=True, help="Directory for the cycle log and lessons"
    )
    improve.add_argument("--cgroup-root", default=None, help="As for verdict supervise")
    improve.add_argument("--total-deadline-seconds", type=float, default=7200.0)
    improve.add_argument("orchestrate_args", nargs=argparse.REMAINDER, help="Args after `--`")

    elig = subparsers.add_parser(
        "eligibility",
        help="Show DISCOVERED -> ENTITLED -> HEALTHY -> AVAILABLE -> TASK_ELIGIBLE -> SELECTED",
    )
    elig.add_argument(
        "--gateway", default=os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128")
    )
    elig.add_argument("--scope", default="")
    elig.set_defaults(_prefer_explicit=False)
    elig.add_argument("--prefer", default="claude", action=_ExplicitPrefer)
    elig.add_argument("--probe", action="store_true", help="Probe lazily to reach SELECTED")
    elig.add_argument(
        "--sync-visibility",
        action="store_true",
        help="Write Prime's visibility registry from this live catalog before "
        "evaluating (default: off, read-only). Prefer the explicit "
        "'verdict harness prime sync-models [--dry-run]' surface instead.",
    )
    elig.add_argument("--reasoning", action="store_true")
    elig.add_argument("--frontier", action="store_true")
    elig.add_argument(
        "--provider-family",
        action="append",
        default=[],
        metavar="FAMILY[,FAMILY]",
        help="Only evaluate routes whose id prefix (before '/') is one of these "
        "families, e.g. cc,kr; repeatable. Listed in output metadata.",
    )
    elig.add_argument(
        "--verified", action="store_true", help="Show verified model evidence after bounded refresh"
    )
    elig.add_argument("--status", default=None, help="Verified model status filter")
    elig.add_argument("--provider", default=None, help="Verified model provider filter")
    elig.add_argument("--search", default=None, help="Case-insensitive verified model text filter")
    elig.add_argument("--page", type=int, default=1, help="Verified model page (one-based)")
    elig.add_argument(
        "--page-size", type=int, default=50, help="Verified model page size (max 200)"
    )
    refresh = elig.add_mutually_exclusive_group()
    refresh.add_argument(
        "--no-refresh", action="store_true", help="Read verified evidence without automatic refresh"
    )
    refresh.add_argument(
        "--refresh",
        action="store_true",
        help="Plan a manual refresh of the verified page and approve each capacity class; "
        "without a terminal only FREE and SUBSCRIPTION run",
    )
    elig.add_argument(
        "--include-unknown",
        action="store_true",
        help="With --refresh and no terminal, also probe UNKNOWN-capacity routes (may cost money)",
    )
    elig.add_argument(
        "--allow-metered",
        action="store_true",
        help="With --refresh and no terminal, also probe METERED routes (billed usage)",
    )
    elig.add_argument("--json", action="store_true")
    elig.add_argument(
        "--no-pager", action="store_true", help="Never pipe human output through a pager"
    )

    routing = subparsers.add_parser("routing", help="Show the recorded routing explorer for a run")
    routing.add_argument("run", nargs="?", help="Run id or run directory")
    routing.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    routing.add_argument("--node", default=None, help="Show one node id only")
    routing.add_argument("--json", action="store_true")
    routing.add_argument("--state", default=None, help="Candidate state filter")
    routing.add_argument("--provider", default=None, help="Provider filter")
    routing.add_argument("--search", default=None, help="Case-insensitive text filter")
    routing.add_argument("--page", type=int, default=0)
    routing.add_argument("--page-size", type=int, default=25)
    routing.add_argument(
        "--inventory", action="store_true", help="Read-only inventory view; never runs live probes"
    )

    context = subparsers.add_parser(
        "context", help="Show recorded context budget and provenance for a run"
    )
    context.add_argument("run", nargs="?", help="Run id or run directory")
    context.add_argument("--runs-dir", default=str(DEFAULT_RUNS))
    context.add_argument("--node", default=None, help="Show one node id only")
    context.add_argument("--json", action="store_true")

    _add_prime_sync_models(subparsers)


def _add_prime_sync_models(subparsers: Any) -> None:
    """Attach ``verdict harness prime sync-models`` to the existing harness parser.

    ``harness prime`` is registered by ``verdict.commands.parsers_harness``
    before this module runs; this only adds one leaf subcommand to it.
    """
    harness = getattr(subparsers, "choices", {}).get("harness")
    prime = _subcommand(harness, "prime")
    prime_sub = _subparsers_action(prime)
    if prime_sub is None or "sync-models" in prime_sub.choices:
        return
    sync = prime_sub.add_parser(
        "sync-models",
        help="Rewrite providers.omniroute.models in ~/.prime/agent/models.json "
        "from the live gateway /v1/models (backup first)",
    )
    sync.add_argument(
        "--gateway",
        default=os.environ.get("OMNIROUTE_BASE_URL")
        or os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128"),
        help="OmniRoute gateway base URL (default: $OMNIROUTE_BASE_URL or :20128)",
    )
    sync.add_argument(
        "--dry-run", action="store_true", help="Print added/removed ids; write nothing"
    )
    vis = prime_sub.add_parser(
        "visibility",
        help="Read-only drift report: live gateway models vs Prime-visible models, "
        "with the last refresh timestamp/digest and last failure",
    )
    vis.add_argument(
        "--gateway",
        default=os.environ.get("OMNIROUTE_BASE_URL")
        or os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128"),
        help="OmniRoute gateway base URL (default: $OMNIROUTE_BASE_URL or :20128)",
    )
    vis.add_argument("--json", action="store_true", help="Print the report as JSON")


def _subparsers_action(parser: Any) -> Any:
    for action in getattr(parser, "_actions", []):
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _subcommand(parser: Any, name: str) -> Any:
    action = _subparsers_action(parser)
    return action.choices.get(name) if action is not None else None


def dispatch(args: argparse.Namespace) -> int | None:
    from verdict.orchestration import supervisor

    handlers = {
        "supervise": supervisor.dispatch,
        "improve": _improve,
        "orchestrate": _orchestrate,
        "watch": _watch,
        "run-receipt": _receipt,
        "metrics": _metrics,
        "eligibility": _eligibility,
        "routing": _routing,
        "context": _context,
    }
    if (
        getattr(args, "command", "") == "harness"
        and getattr(args, "harness_target", "") == "prime"
        and getattr(args, "harness_prime_command", "") == "sync-models"
    ):
        return _prime_sync_models(args)
    if (
        getattr(args, "command", "") == "harness"
        and getattr(args, "harness_target", "") == "prime"
        and getattr(args, "harness_prime_command", "") == "visibility"
    ):
        return _prime_visibility(args)
    handler = handlers.get(getattr(args, "command", ""))
    return handler(args) if handler else None


def _prime_sync_models(args: argparse.Namespace) -> int:
    from verdict.harness_prime import HarnessPrimeError, format_sync_models, sync_models
    from verdict.orchestration.run import fetch_inventory, resolve_api_key

    gateway = str(args.gateway).rstrip("/")
    if gateway.endswith("/v1"):
        gateway = gateway[: -len("/v1")]
    try:
        rows = fetch_inventory(gateway, api_key=resolve_api_key())
    except Exception as exc:  # network/shape failure: report, never write
        print(
            f"BLOCKED: cannot read live inventory from {gateway}/v1/models: {exc}", file=sys.stderr
        )
        return 2
    try:
        result = sync_models(rows, dry_run=bool(args.dry_run))
    except HarnessPrimeError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 1
    print(format_sync_models(result), end="")
    return 0


def _prime_visibility(args: argparse.Namespace) -> int:
    from verdict.orchestration.run import fetch_inventory, resolve_api_key

    gateway = str(args.gateway).rstrip("/")
    if gateway.endswith("/v1"):
        gateway = gateway[: -len("/v1")]
    try:
        rows = fetch_inventory(gateway, api_key=resolve_api_key())
    except Exception as exc:  # report, never write
        print(
            f"BLOCKED: cannot read live inventory from {gateway}/v1/models: {exc}", file=sys.stderr
        )
        return 2
    report = prime_visibility_report(rows)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["in_sync"] else 1
    last = report["last_refresh"] or {}
    lines = [
        f"Prime visibility vs live gateway ({gateway})",
        f"  registry: {report['registry']}"
        + (f" (unreadable: {report['registry_error']})" if report["registry_error"] else ""),
        f"  live concrete models: {report['live_count']}"
        f" (+{report['live_opaque_excluded']} opaque excluded)",
        f"  Prime-visible models: {report['prime_visible_count']}",
        f"  live but not visible: {len(report['live_not_visible'])}",
        f"  visible but not live: {len(report['visible_not_live'])}",
        f"  last refresh: {last.get('refreshed_at', 'never')}"
        f" digest {last.get('digest', '-')} count {last.get('count', '-')}",
    ]
    if report["last_failure"]:
        fail = report["last_failure"]
        lines.append(f"  last refresh failure: {fail['error_type']} at {fail['failed_at']}")
    # Complete drift set: eligibility/visibility output is never truncated.
    for label, key in (("+", "live_not_visible"), ("-", "visible_not_live")):
        lines.extend(f"  {label} {rid}" for rid in report[key])
    lines.append("  status: " + ("in sync" if report["in_sync"] else "DRIFT"))
    print("\n".join(lines))
    return 0 if report["in_sync"] else 1


def _build_single_executor(
    name: str, *, gateway: str, api_key: str, serve_url: str | None = None
) -> WorkerExecutor:
    """Build one named executor backend via the HarnessRegistry.

    CLI/backend selection knows only the harness name; the eligibility ladder
    fills provider/model/capacity at dispatch time, so the ExecutionTarget
    carries the harness plus unknown identity here.
    """
    target = ExecutionTarget(harness=name, capacity_class=CapacityClass.UNKNOWN)
    return DEFAULT_REGISTRY.executor_for(
        target, gateway=gateway, api_key=api_key, serve_url=serve_url
    )


def _worker_serve_origin(args: argparse.Namespace) -> str | None:
    """The ``verdict serve`` origin workers call, resolved as the opencode executor resolves it.

    ``--serve-url``, else ``VERDICT_SERVE_URL``, else the serve unit's own address. An address
    that is not an http(s) origin binds none (None): the opencode executor raises on it when it
    is built, and an executor that sends through serve is refused when none is bound, so a bad
    address is never replaced by the default. Runs that never use serve are not affected by it.
    """
    from verdict.serve_service import ServeServiceError, resolve_serve_origin

    try:
        return resolve_serve_origin(getattr(args, "serve_url", None))
    except ServeServiceError:
        return None


def _parse_executor_map(raw: str) -> dict[str, str]:
    """Parse ``node-1=prime-headless,node-2=direct-gateway`` into a dict.

    Raises :class:`SystemExit` with a clear message for unknown backend names.
    """
    known = set(DEFAULT_REGISTRY.names())
    result: dict[str, str] = {}
    if not raw.strip():
        return result
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            sys.exit(f"error: --executor-map entry {pair!r} must be in node_id=backend format")
        node_id, _, backend = pair.partition("=")
        node_id = node_id.strip()
        backend = backend.strip()
        if backend not in known:
            sys.exit(
                f"error: --executor-map: unknown backend {backend!r} for node {node_id!r}; "
                f"choose from {sorted(known)}"
            )
        if not node_id:
            sys.exit("error: --executor-map: node_id must not be empty")
        result[node_id] = backend
    return result


def _selector_visibility_executor(args: argparse.Namespace) -> str:
    """Map CLI executor selection onto the harness name that owns visibility.

    Without ``--executor-map`` the chosen ``--executor`` owns visibility.
    With a map, any node (or the unmapped default) that runs on Prime keeps
    the strict Prime visibility for the whole ladder, because the ladder is
    shared by every node; a map that uses no Prime backend keeps the
    ``--executor`` visibility.
    """
    default = getattr(args, "executor", "") or DEFAULT_REGISTRY.default_name()
    mapping = getattr(args, "executor_map", "") or ""
    if not mapping.strip():
        return default
    prime = DEFAULT_REGISTRY.resolve("prime-headless")
    backends = [default, *_parse_executor_map(mapping).values()]
    if any(DEFAULT_REGISTRY.resolve(name) is prime for name in backends):
        return prime.name
    return default


def _executor(args: argparse.Namespace) -> WorkerExecutor:
    from verdict.orchestration.executors import FaultInjectingExecutor

    executor = _worker_executor(args)
    faults, state = _faults_and_state(args)
    if faults:
        executor = FaultInjectingExecutor(executor, faults, state=state)
    fault = getattr(args, "fault", None)
    if getattr(args, "proof_mode", False) and fault == "worker_crash":
        from verdict.orchestration.s06_executor import S06LabeledExecutor

        executor = S06LabeledExecutor(executor, "worker_crash")
    else:
        from verdict.orchestration.s06_executor import wrap_from_env

        executor = wrap_from_env(executor, role="worker")
    return executor


def _worker_executor(args: argparse.Namespace) -> WorkerExecutor:
    from verdict.orchestration.executors import MixedExecutor

    # Empty here lets each executor apply Verdict key precedence
    # (VERDICT_OMNIROUTE_API_KEY > OMNIROUTE_API_KEY > OPENAI_API_KEY).
    api_key = ""
    raw_map = getattr(args, "executor_map", "") or ""
    node_backend_map = _parse_executor_map(raw_map)

    default_name = getattr(args, "executor", "") or DEFAULT_REGISTRY.default_name()
    serve_url = getattr(args, "serve_url", None)
    default_executor = _build_single_executor(
        default_name, gateway=args.gateway, api_key=api_key, serve_url=serve_url
    )

    if node_backend_map:
        named: dict[str, WorkerExecutor] = {
            node_id: _build_single_executor(
                backend, gateway=args.gateway, api_key=api_key, serve_url=serve_url
            )
            for node_id, backend in node_backend_map.items()
        }
        return MixedExecutor(node_map=named, default=default_executor)
    return default_executor


def _planner_executor(args: argparse.Namespace) -> WorkerExecutor:
    from verdict.orchestration.executors import FaultInjectingExecutor

    # Empty here lets DirectGatewayExecutor apply Verdict key precedence.
    api_key = ""
    name = getattr(args, "planner_executor", "direct-gateway") or "direct-gateway"
    executor = _build_single_executor(name, gateway=args.gateway, api_key=api_key)
    faults, state = _faults_and_state(args)
    if faults:
        executor = FaultInjectingExecutor(executor, faults, state=state)
    fault = getattr(args, "fault", None)
    if getattr(args, "proof_mode", False) and fault == "planner_timeout":
        from verdict.orchestration.s06_executor import S06LabeledExecutor

        executor = S06LabeledExecutor(executor, "planner_timeout")
    else:
        from verdict.orchestration.s06_executor import wrap_from_env

        executor = wrap_from_env(executor, role="planner")
    return executor


def _faults_from_args(args: argparse.Namespace) -> dict[str, list[str]]:
    faults: dict[str, list[str]] = {}
    injected = list(args.inject)
    # Supervisor-generation-scoped chaos: VERDICT_CHAOS_G0 applies only to the
    # first controller life (lets a demo stall generation 0, then resume cleanly).
    generation = os.environ.get("VERDICT_CONTROLLER_GENERATION", "0")
    injected.extend(x for x in os.environ.get(f"VERDICT_CHAOS_G{generation}", "").split(";") if x)
    for item in injected:
        route, _, kinds = item.partition("=")
        faults.setdefault(route.strip(), []).extend(
            k.strip() for k in kinds.split(",") if k.strip()
        )
    return faults


def _faults_and_state(args: argparse.Namespace) -> tuple[dict[str, list[str]], FaultInjectionState]:
    from verdict.orchestration.executors import FaultInjectionState

    faults = _faults_from_args(args)
    state = getattr(args, "_fault_injection_state", None)
    if state is None:
        state = FaultInjectionState(faults)
        args._fault_injection_state = state
    return faults, state


def _chaos_state(args: argparse.Namespace, runs_root: Path) -> Path | None:
    if args.state_file:
        return Path(args.state_file)
    if args.inject:
        # Keep injected-fault health state beside, not inside, the runs dir:
        # a "chaos" folder under runs_root looked like a second run to every
        # consumer that lists runs (certification rehearsal, trace, watch).
        run_id = args.resume or "chaos"
        return runs_root.parent / f".{runs_root.name}-chaos" / run_id / "chaos-health.json"
    return None


def _resolve_run(value: str, runs_dir: str) -> Path:
    """An existing directory is used as given; otherwise join runs_dir/value once.

    A value that already starts with runs_dir is not joined again.
    """
    path = Path(value)
    if path.is_dir():
        return path
    base = Path(runs_dir)
    if base.parts and path.parts[: len(base.parts)] == base.parts:
        return path
    return base / value


def _improve(args: argparse.Namespace) -> int:
    """Bounded improvement cycles; exit 0 only when the last cycle met its measured metric."""
    from verdict.orchestration.controller_operations import CGROUP_ROOT_ENV
    from verdict.orchestration.improvement import MAX_CYCLES, run_with_supervisor
    from verdict.orchestration.supervisor import resolve_cgroup_root

    if args.verify:
        from verdict.orchestration.improvement import verify_cycles

        problems = verify_cycles(Path(args.cycles_dir).resolve(), Path(args.runs_dir).resolve())
        print(json.dumps({"problems": problems}, indent=2))
        return 0 if not problems else 1
    if not args.goal:
        print("BLOCKED: a goal is required unless --verify", file=sys.stderr)
        return 2
    extra = [str(token) for token in (args.orchestrate_args or [])]
    while extra and extra[0] == "--":
        extra.pop(0)
    owned = ("--runs-dir", "--resume", "--constraints-file")
    if any(token == flag or token.startswith(flag + "=") for token in extra for flag in owned):
        print(
            "BLOCKED: improve sets --runs-dir, --resume and --constraints-file itself",
            file=sys.stderr,
        )
        return 2
    cgroup_root = resolve_cgroup_root(args.cgroup_root)
    if cgroup_root is None:
        print(
            "BLOCKED: improve runs a supervised run; pass --cgroup-root PATH|auto "
            "(see verdict supervise --help)",
            file=sys.stderr,
        )
        return 2
    cycles = 1 if args.once else int(args.cycles)
    if not 1 <= cycles <= MAX_CYCLES:
        print(f"BLOCKED: --cycles must be between 1 and {MAX_CYCLES}", file=sys.stderr)
        return 2
    results = run_with_supervisor(
        args.goal,
        repo=Path(args.repo).resolve(),
        runs_dir=Path(args.runs_dir).resolve(),
        cycles_dir=Path(args.cycles_dir).resolve(),
        orchestrate_args=extra,
        supervisor_kwargs={
            "total_deadline_seconds": args.total_deadline_seconds,
            "env": {CGROUP_ROOT_ENV: cgroup_root},
            "require_worker_containment": True,
        },
        cycles=cycles,
    )
    print(
        json.dumps(
            [
                {
                    "cycle_id": r.cycle_id,
                    "outcome": r.outcome,
                    "reason": r.reason,
                    "run_id": r.run_id,
                    "layer": r.layer,
                }
                for r in results
            ],
            indent=2,
        )
    )
    return 0 if results[-1].outcome == "MET" else 1


def _public_effort_rows(selector: object) -> Mapping[str, Mapping[str, Any]] | None:
    """Effort facts from a public selector method. Never reads private rows.

    None means the already-fetched inventory is not exposed. An empty mapping
    means it was fetched and contained no routes. Only reasoning and
    thinkingLevelMap are kept.
    """
    from verdict.orchestration.effort import allowlisted_effort_facts

    public = getattr(selector, "effort_model_rows", None)
    if not callable(public):
        return None
    rows = public()
    if not isinstance(rows, Mapping):
        return None
    return {
        str(route): allowlisted_effort_facts(row)
        for route, row in rows.items()
        if isinstance(row, Mapping)
    }


def _follow_console(*, plain: bool, stream: Any = None) -> Any:
    """Console for the orchestrate progress view.

    ``--plain`` must win over terminal detection: a pseudo-terminal would
    otherwise get the coloured live view. ``VERDICT_PLAIN=1`` is honoured by
    :func:`verdict.orchestration.tui.plain_mode` itself.
    """
    from rich.console import Console

    target = sys.stdout if stream is None else stream
    if plain:
        return Console(file=target, force_terminal=False, no_color=True)
    return Console(file=target)


def _check_spec_design_gate(repo: Path, change_id: str, home: Path | None = None) -> str | None:
    """Guard Verdict-drafted ``issue-<N>-*`` changes before orchestrate builds them (task 5.4)."""
    from verdict.orchestration.spec_draft import _drafted_issue_number, _require_approved_design
    from verdict.paths import verdict_home

    issue = _drafted_issue_number(change_id)
    if issue is None:
        return None
    try:
        approval, problem = _require_approved_design(
            repo_root=Path(repo),
            issue=issue,
            change_id=change_id,
            home=Path(home) if home is not None else verdict_home(),
        )
    except Exception as exc:
        return f"design approval check failed closed ({type(exc).__name__})"
    if approval is not None and problem is None:
        return None
    sval = (
        getattr(problem.status, "value", str(problem.status))
        if problem is not None
        else "unapproved"
    )
    detail = f"{sval}: {problem.detail}" if problem is not None else "unapproved"
    return f"spec design not approved ({detail})"


def _orchestrate(args: argparse.Namespace) -> int:
    proof_error = _validate_proof_mode(args)
    if proof_error is not None:
        print(f"BLOCKED: {proof_error}", file=sys.stderr)
        return 2
    try:
        proof_session = _enter_proof_mode(args)
    except (OSError, RuntimeError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    try:
        return _orchestrate_body(args)
    finally:
        _exit_proof_mode(proof_session)


def _validate_proof_mode(args: argparse.Namespace) -> str | None:
    proof_mode = bool(getattr(args, "proof_mode", False))
    fault = getattr(args, "fault", None)
    measurement = getattr(args, "measurement_output", None)
    if (fault or measurement) and not proof_mode:
        return "--fault and --measurement-output require --proof-mode"
    if proof_mode and measurement:
        path = Path(str(measurement))
        if path.exists() and path.is_dir():
            return "--measurement-output must be a file path"
    return None


def _enter_proof_mode(args: argparse.Namespace) -> dict[str, Any] | None:
    if not getattr(args, "proof_mode", False):
        return None
    from verdict.orchestration.s06_faults import CI_FAILURE_ENV, FaultHarness

    session: dict[str, Any] = {"harness": None}
    fault = getattr(args, "fault", None)
    if fault == "ci_failure":
        session["ci_previous"] = os.environ.get(CI_FAILURE_ENV)
        os.environ[CI_FAILURE_ENV] = "1"
    elif fault == "network_partition":
        from verdict.orchestration.s06_faults import S06FaultError, parse_serve_endpoint

        harness = FaultHarness()
        host, port = parse_serve_endpoint(getattr(args, "serve_url", None))
        try:
            harness.arm_network_partition(host=host, port=port)
        except S06FaultError as exc:
            raise RuntimeError(f"network_partition failed closed: {exc}") from exc
        session["harness"] = harness
        session["port"] = port
        session["partition"] = True
    if fault:
        os.environ["VERDICT_S06_FAULT"] = fault
        session["fault_env"] = True
    return session


def _exit_proof_mode(session: dict[str, Any] | None) -> None:
    if not session:
        return
    from verdict.orchestration.s06_faults import CI_FAILURE_ENV

    harness = session.get("harness")
    if harness is not None:
        harness.clear_network_partition()
        harness.clear_ci_failure()
    if session.get("fault_env"):
        os.environ.pop("VERDICT_S06_FAULT", None)
    previous = session.get("ci_previous")
    if previous is None and "ci_previous" in session:
        os.environ.pop(CI_FAILURE_ENV, None)
    elif previous is not None:
        os.environ[CI_FAILURE_ENV] = previous


def _orchestrate_body(args: argparse.Namespace) -> int:
    from verdict.orchestration.contracts import OrchestrationError, WorkGraph
    from verdict.orchestration.recovery import FailureIntelligence
    from verdict.orchestration.review import REVIEW_BUDGET_CEILING, OpenCodeReviewer
    from verdict.orchestration.run import resolve_api_key, run_golden_path
    from verdict.orchestration.tui import follow

    repo = Path(args.repo).resolve()
    change_id = getattr(args, "openspec_change", None)
    if change_id and (Path(change_id).name != change_id or change_id in (".", "..")):
        print("BLOCKED: --openspec-change must be a change id, not a path", file=sys.stderr)
        return 2
    if change_id:
        gate_refusal = _check_spec_design_gate(repo=repo, change_id=change_id)
        if gate_refusal is not None:
            print(f"BLOCKED: {gate_refusal}", file=sys.stderr)
            return 2
    openspec_change_dir = repo / "openspec" / "changes" / change_id if change_id else None
    runs_root = Path(args.runs_dir)
    if not runs_root.is_absolute():
        runs_root = repo / runs_root
    if resolve_api_key() is None:
        print("BLOCKED: set VERDICT_OMNIROUTE_API_KEY for the OmniRoute gateway", file=sys.stderr)
        return 2
    goal = args.goal or ""
    graph = None
    if args.graph:
        # A supplied graph is fresh work, not a recorded run: it gets the strict loader.
        try:
            graph = WorkGraph.from_dict(json.loads(Path(args.graph).read_text()))
        except OrchestrationError as exc:
            print(f"BLOCKED: --graph is not a valid work graph: {exc}", file=sys.stderr)
            return 2
        goal = goal or graph.goal
    if args.resume:
        prior = runs_root / args.resume / "graph.json"
        if prior.exists():
            goal = goal or str(json.loads(prior.read_text()).get("goal", ""))
    if not goal:
        print("BLOCKED: a goal (or --graph/--resume) is required", file=sys.stderr)
        return 2
    constraints = ""
    if getattr(args, "constraints_file", None):
        path = Path(args.constraints_file)
        try:
            data = path.read_bytes()
        except OSError as exc:
            print(f"BLOCKED: cannot read --constraints-file: {exc.strerror}", file=sys.stderr)
            return 2
        if len(data) > MAX_CONSTRAINTS_BYTES:
            print(
                f"BLOCKED: --constraints-file is {len(data)} bytes; the limit is "
                f"{MAX_CONSTRAINTS_BYTES}",
                file=sys.stderr,
            )
            return 2
        try:
            constraints = data.decode("utf-8")
        except UnicodeDecodeError:
            print("BLOCKED: --constraints-file must be UTF-8 text", file=sys.stderr)
            return 2
    # Validate --executor-map node ids against the graph when one is available.
    # When no graph exists yet (frontier planning), the graph is built later;
    # emit a stderr warning so the operator can catch typos before waiting.
    raw_map = getattr(args, "executor_map", "") or ""
    if raw_map:
        node_backend_map = _parse_executor_map(raw_map)
        if node_backend_map:
            if graph is not None:
                known_ids = {n.node_id for n in graph.nodes}
                unknown = sorted(n for n in node_backend_map if n not in known_ids)
                if unknown:
                    print(
                        f"error: --executor-map: unknown node id(s) {unknown!r}; "
                        f"known ids: {sorted(known_ids)!r}",
                        file=sys.stderr,
                    )
                    return 2
            else:
                # No graph yet (frontier planning will build it); warn and continue.
                print(
                    "warning: --executor-map: graph not yet known (frontier planning); "
                    "node id(s) in map cannot be validated at start time: "
                    + ", ".join(sorted(node_backend_map)),
                    file=sys.stderr,
                )
    from verdict.actions.verified_models import selection_refresh_hook

    inflight: dict[str, str] = {}  # node_id -> route_id, maintained by DagRuntime
    state_path = _chaos_state(args, runs_root)
    refresh_hook = selection_refresh_hook(
        args.gateway, state_dir=state_path.parent if state_path else None
    )
    refresh_kwargs: dict[str, Any] = (
        {"refresh_hook": refresh_hook} if refresh_hook is not None else {}
    )
    from verdict.orchestration.eligibility_report import GatewayDiscoveryError
    from verdict.orchestration.receipt import EventLog

    run_id = args.resume or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        selector = build_selector(
            args.gateway,
            scope=args.scope,
            prefer=args.prefer,
            load=lambda route: sum(1 for r in inflight.values() if r == route),
            state_file=state_path,
            visibility_executor=_selector_visibility_executor(args),
            **refresh_kwargs,
            **({"capacity": args.capacity} if getattr(args, "capacity", ()) else {}),
        )
    except GatewayDiscoveryError as exc:
        from verdict.provider_bootstrap import redact_url

        reason = f"{exc} (--gateway {redact_url(args.gateway)})"[:500]
        if exc.retryable:
            # Unreachable or busy gateway: one clear line, no traceback (#1419).
            # No run_finished, so a supervisor still restarts this controller.
            print(f"BLOCKED: {reason}", file=sys.stderr)
            return 2
        # Expected discovery blockers cannot be repaired by restarting the
        # same controller with unchanged credentials. Settle the run so the
        # external supervisor preserves the cause and does not burn retries.
        EventLog(run_dir / "events.jsonl").emit(
            "run_finished", outcome="BLOCKED", reason=reason, phase="startup"
        )
        from verdict.orchestration.receipt import write_run_receipt

        write_run_receipt(run_dir)
        print(f"BLOCKED: {reason}", file=sys.stderr)
        return 2
    _review_budget: int | None = None
    _review_budget_source: str = ""
    _env_budget_raw = os.environ.get("VERDICT_REVIEW_TOKEN_BUDGET")
    _flag_budget: int | None = getattr(args, "review_token_budget", None)
    if _flag_budget is not None:
        if _flag_budget > REVIEW_BUDGET_CEILING:
            print(
                f"BLOCKED: --review-token-budget {_flag_budget} exceeds"
                f" ceiling {REVIEW_BUDGET_CEILING}",
                file=sys.stderr,
            )
            return 2
        _review_budget = _flag_budget
        _review_budget_source = "flag"
    elif _env_budget_raw is not None:
        try:
            _env_budget = int(_env_budget_raw)
        except ValueError:
            print(
                f"BLOCKED: VERDICT_REVIEW_TOKEN_BUDGET={_env_budget_raw!r} is not an integer",
                file=sys.stderr,
            )
            return 2
        if _env_budget < 1:
            print(
                f"BLOCKED: VERDICT_REVIEW_TOKEN_BUDGET must be a positive integer; got {_env_budget}",
                file=sys.stderr,
            )
            return 2
        if _env_budget > REVIEW_BUDGET_CEILING:
            print(
                f"BLOCKED: VERDICT_REVIEW_TOKEN_BUDGET {_env_budget} exceeds"
                f" ceiling {REVIEW_BUDGET_CEILING}",
                file=sys.stderr,
            )
            return 2
        _review_budget = _env_budget
        _review_budget_source = "env"
    reviewer = (
        None
        if args.no_review
        else OpenCodeReviewer(
            selector,
            out_dir=run_dir / "review",
            gateway_url=args.gateway.rstrip("/") + "/v1",
            token_budget=_review_budget,
            token_budget_source=_review_budget_source,
        )
    )
    policy = RuntimePolicy(
        max_parallel=args.max_parallel,
        max_attempts_per_node=_attempts_for_pool(
            getattr(selector, "discovered_count", 0), getattr(args, "max_attempts_per_node", None)
        ),
        attempt_timeout_seconds=args.attempt_timeout,
        run_deadline_seconds=args.run_deadline,
        require_review=True,
        require_dispatch_permit=True,
        allow_reroute_confirmations=bool(getattr(args, "allow_reroute_confirmations", False)),
        escalation_tier0_capacity_classes=_escalation_tier0_cap(getattr(args, "capacity", ())),
    )
    from verdict.admit_prove_confirm import passport_confirmation

    # BOD-433: every worker send needs a permit proven by a stored, fresh passport.
    # Each worker executor must report this origin (Prime: its launch's models.json
    # baseUrl; direct-gateway: --gateway), or its send is denied. A worker that sends
    # through verdict serve (opencode) reports its serve origin and is checked against
    # ``worker_serve_origin`` instead (#1326).
    from verdict.orchestration.runtime import REDACT_GATEWAY_ORIGIN_ENV

    dispatch_authority = DispatchAuthority(
        gateway_origin=args.gateway.rstrip("/"),
        confirm=lambda route_ids, now: passport_confirmation(route_ids, now=now),
        record_gateway_origin=os.environ.get(REDACT_GATEWAY_ORIGIN_ENV) != "1",
        worker_serve_origin=_worker_serve_origin(args),
    )
    events_path = run_dir / "events.jsonl"
    events_path.touch()
    prior_seq = sum(1 for line in events_path.read_text().splitlines() if line.strip())
    stop = threading.Event()
    viewer = None
    if not args.json:
        view_console = _follow_console(plain=bool(getattr(args, "plain", False)))
        viewer = threading.Thread(
            # Background progress view: never interactive (it must not read stdin
            # or change terminal mode while the orchestration loop runs).
            target=lambda: follow(
                events_path,
                console=view_console,
                stop_when_final=True,
                start_seq=prior_seq,
                interactive=False,
            ),
            daemon=True,
        )
        viewer.start()
    result = asyncio.run(
        run_golden_path(
            goal,
            repo=repo,
            runs_root=runs_root,
            selector=selector,
            executor=_executor(args),
            classifier=FailureIntelligence(),
            planner_executor=_planner_executor(args),
            reviewer=reviewer,
            graph=graph,
            run_id=run_id,
            policy=policy,
            summary=getattr(selector, "summary", None),
            inflight=inflight,
            openspec_change_dir=openspec_change_dir,
            constraints=constraints,
            dispatch_authority=dispatch_authority,
            model_rows=_public_effort_rows(selector),
        )
    )
    stop.set()
    if viewer is not None:
        viewer.join(timeout=5)
    receipt = json.loads(result.receipt_path.read_text()) if result.receipt_path.exists() else {}
    measurement_path = getattr(args, "measurement_output", None)
    if getattr(args, "proof_mode", False) and measurement_path:
        from verdict.orchestration.s06_metrics import S06MetricsError, compute_s06_metrics

        created = str(getattr(args, "issue_created_at", None) or "")
        if not created:
            print("BLOCKED: proof-mode measurements require --issue-created-at", file=sys.stderr)
            return 2
        manual = getattr(args, "interventions_manual", None)
        authorized = getattr(args, "interventions_authorized", None)
        if manual is None or authorized is None:
            print(
                "BLOCKED: proof-mode measurements require --interventions-manual "
                "and --interventions-authorized",
                file=sys.stderr,
            )
            return 2
        try:
            measured = compute_s06_metrics(
                {
                    "issue_created_at": created,
                    "ready_at": receipt.get("finished_at"),
                    "merged_at": None,
                    "done_at": None,
                    "receipt": receipt or None,
                    "interventions_manual": int(manual),
                    "interventions_authorized": int(authorized),
                }
            )
        except S06MetricsError as exc:
            print(f"BLOCKED: measurements failed closed: {exc}", file=sys.stderr)
            return 2
        Path(str(measurement_path)).write_text(
            json.dumps(measured, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(
            f"\nVERDICT {result.outcome}: {result.reason}\nrun: {result.run_dir}\n"
            f"receipt: {result.receipt_path}"
        )
    return 0 if result.outcome == "COMPLETE" else 1


def _print_view_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _routing(args: argparse.Namespace) -> int:
    """CLI surface for the routing explorer. Rendering stays in routing_render."""
    import shutil

    from verdict.actions.registry import run_action
    from verdict.design import presentation_mode
    from verdict.orchestration.routing_render import render_routing, render_routing_text

    if not args.run and not args.inventory:
        print("routing requires a run id or --inventory", file=sys.stderr)
        return 2
    result = run_action(
        "routing.view",
        {
            "run": args.run,
            "runs_dir": args.runs_dir,
            "node": args.node,
            "state": args.state,
            "provider": args.provider,
            "search": args.search,
            "page": args.page,
            "page_size": args.page_size,
            "inventory": args.inventory,
        },
    )
    if not result.ok:
        print(result.data.get("error", "routing failed"), file=sys.stderr)
        return result.exit_code or 1
    payload = result.data["payload"]
    if args.json:
        _print_view_json(payload)
        return 0
    view = result.data["view"]
    filters = result.data["filters"]
    mode = presentation_mode(stream=sys.stdout)
    if mode.color:
        from rich.console import Console

        width = shutil.get_terminal_size(fallback=(100, 24)).columns
        console = Console(width=width, force_terminal=True, color_system=mode.color_system)
        console.print(
            render_routing(
                view,
                mode,
                page=filters["page"],
                page_size=filters["page_size"],
                state=filters["state"],
                provider=filters["provider"],
                text=filters["text"],
            )
        )
        return 0
    width = mode.width
    print(
        render_routing_text(
            view,
            width,
            page=filters["page"],
            page_size=filters["page_size"],
            state=filters["state"],
            provider=filters["provider"],
            text=filters["text"],
        ),
        end="",
    )
    return 0


def _context(args: argparse.Namespace) -> int:
    """CLI surface for the context budget view. Rendering stays in context_render."""
    import shutil

    from verdict.actions.registry import run_action
    from verdict.design import presentation_mode
    from verdict.orchestration.context_render import render_context, render_context_text

    if not args.run:
        print("context requires a run id or run directory", file=sys.stderr)
        return 2
    result = run_action(
        "context.view", {"run": args.run, "runs_dir": args.runs_dir, "node": args.node}
    )
    if not result.ok:
        print(result.data.get("error", "context failed"), file=sys.stderr)
        return result.exit_code or 1
    if args.json:
        _print_view_json(result.data["payload"])
        return 0
    view = result.data["view"]
    mode = presentation_mode(stream=sys.stdout)
    if mode.color:
        from rich.console import Console

        width = shutil.get_terminal_size(fallback=(100, 24)).columns
        console = Console(width=width, force_terminal=True, color_system=mode.color_system)
        console.print(render_context(view, mode))
        return 0
    print(render_context_text(view, mode.width), end="")
    return 0


def _watch(args: argparse.Namespace) -> int:
    from verdict.orchestration.tui import follow, follow_replay, render_text

    run_dir = _resolve_run(args.run, args.runs_dir)
    events = run_dir / "events.jsonl"
    if not events.exists():
        print(f"no run at {run_dir}", file=sys.stderr)
        return 2
    from verdict.design import presentation_mode

    mode = presentation_mode(stream=sys.stdout)
    node_id = getattr(args, "node", None)
    panel_name = getattr(args, "panel", None)
    if args.once:
        if node_id is not None or panel_name is not None:
            from verdict.orchestration.cockpit_controls import render_run_text

            try:
                output = render_run_text(run_dir, node_id=node_id, panel_name=panel_name, mode=mode)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(output, end="")
        else:
            rows = [json.loads(line) for line in events.read_text().splitlines() if line.strip()]
            print(render_text(rows, width=mode.width, plain=not mode.color))
        return 0
    if args.replay:
        view = follow_replay(events, speed=args.speed)
        return 0 if getattr(view, "outcome", "") == "COMPLETE" else 1
    interactive = sys.stdin.isatty() and sys.stdout.isatty() and mode.color
    if (node_id is not None or panel_name is not None) and not interactive:
        from verdict.orchestration.cockpit_controls import render_run_text

        try:
            print(
                render_run_text(run_dir, node_id=node_id, panel_name=panel_name, mode=mode), end=""
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    try:
        view = follow(
            events,
            stop_when_final=True,
            interactive=interactive,
            node_id=node_id,
            panel_name=panel_name,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0 if getattr(view, "outcome", "") == "COMPLETE" else 1


def _derive_no_change_nodes(run_dir: Path, receipt: Mapping[str, Any]) -> list[str]:
    """Prefer the stored field; rebuild from events for older receipts."""
    stored = [str(n) for n in receipt.get("no_change_nodes", []) if str(n).strip()]
    if stored:
        return stored
    from verdict.orchestration.contracts import OrchestrationError
    from verdict.orchestration.receipt import build_run_receipt

    try:
        fresh = build_run_receipt(run_dir)
    except (OrchestrationError, OSError, ValueError):
        return []
    return [str(n) for n in fresh.get("no_change_nodes", []) if str(n).strip()]


def _assignment_note(attempt: dict[str, Any]) -> str:
    """What the attempt's signed assignment adds to its line in ``run-receipt``, or nothing.

    ``, streaming waived`` when serve served at least one request of the attempt with a
    requirement waived; ``, serve receipts unavailable`` when that could not be read, so a
    reader never takes an unread record for a clean one.  An attempt that signed nothing, or that
    serve saw without a waiver, adds nothing.
    """
    record = attempt.get("worker_assignment")
    serve = record.get("serve_receipts") if isinstance(record, dict) else None
    if not isinstance(serve, dict):
        return ""
    if serve.get("status") == "unavailable":
        return ", serve receipts unavailable"
    waivers = serve.get("requirement_waivers") or []
    names = sorted(
        {str(w["requirement"]) for w in waivers if isinstance(w, dict) and w.get("requirement")}
    )
    return f", {', '.join(names)} waived" if names else ""


def _receipt(args: argparse.Namespace) -> int:
    from verdict.actions.registry import run_action

    run_dir = _resolve_run(args.run, args.runs_dir)
    path = run_dir / "receipt.json"
    if not path.exists():
        print(f"no receipt at {path}", file=sys.stderr)
        return 2
    result = run_action("run-receipt", {"run_dir": str(run_dir), "runs_dir": args.runs_dir})
    data = result.data
    if data.get("error"):
        # No receipt at path — already handled above; any other error path
        # from the action is a broken state.
        print(data["error"], file=sys.stderr)
        return 2
    outcome = data["outcome"]
    reason = data["reason"]
    problems = data["problems"]
    receipt = data["receipt"]
    # A receipt that fails verification must never lead with its recorded
    # outcome: a reader of the first line (or of --json "outcome") would see
    # success. The recorded outcome is still shown, labelled unverified.
    verified = not problems
    if args.json:
        payload: dict[str, Any] = {"verified": verified}
        if verified:
            payload.update(outcome=outcome, reason=reason)
        else:
            payload.update(
                outcome="INTEGRITY_FAILED",
                reason="receipt failed verification: " + "; ".join(problems),
                recorded_outcome=outcome,
                recorded_reason=reason,
            )
        payload.update(problems=problems, receipt=receipt)
        print(json.dumps(payload, indent=2, default=str))
    else:
        if verified:
            print(f"{outcome}: {reason}")
            print("integrity: OK (events digest verified)")
        else:
            print("INTEGRITY FAILED: " + "; ".join(problems))
            print(f"recorded (unverified): {outcome}: {reason}")
        for node in receipt.get("nodes", []):
            attempts = " -> ".join(
                f"{a.get('route_id') or 'merge'}[{a.get('outcome')}"
                + (f":{a['failure_category']}" if a.get("failure_category") else "")
                + ("*" if a.get("fault_injected") else "")
                + _assignment_note(a)
                + "]"
                for a in node.get("attempts", [])
            )
            print(f"  {node['node_id']:<18} {node['final_state']:<16} {attempts}")
        no_change_nodes = _derive_no_change_nodes(run_dir, receipt)
        if no_change_nodes:
            n = len(no_change_nodes)
            noun = "node" if n == 1 else "nodes"
            print(f"  {n} implement {noun} changed no files")
        review = receipt.get("review", {})
        print(
            f"  review: {review.get('status')} by {review.get('reviewer')} on {review.get('route_id')}"
        )
    return 0 if outcome == "COMPLETE" and verified else 1


_STAGE_ORDER = ("DISCOVERED", "ENTITLED", "HEALTHY", "AVAILABLE", "TASK_ELIGIBLE", "SELECTED")


def render_eligibility_text(payload: dict[str, Any]) -> str:
    """Human view listing every evaluated route: selected, ranked, then rejected by stage."""
    filters = payload["filters"]
    active = ", ".join(f"{k}={','.join(v)}" for k, v in sorted(filters.items()) if v)
    summary = payload["summary"]
    counts = "  ".join(f"{k.upper()} {v}" for k, v in summary.items() if isinstance(v, int))
    lines = [
        f"filters: {active or 'none'}",
        f"evaluated: {payload['evaluated_count']}  {counts}  SELECTED {summary['selected'] or '-'}",
    ]
    cache = payload.get("health_cache")
    if cache is not None:
        lines.append(
            "health cache (full): "
            + "  ".join(f"{state}={count}" for state, count in cache["counts_by_state"].items())
        )
        lines.append(
            "agentic-qualified by capacity: "
            + "  ".join(
                f"{capacity}={count}"
                for capacity, count in cache["agentic_qualified_by_capacity_class"].items()
            )
        )
    records = payload["verdicts"]
    selected_id = summary["selected"]

    def fmt(r: dict[str, Any]) -> str:
        rank = "-" if r["rank"] is None else str(r["rank"])
        return (
            f"  #{rank:<5} {r['route_id']:<48} {r['provider']:<14} "
            f"{r['capacity_class']:<13} reached={r['reached'] or '-':<13} "
            f"failed={r['failed_stage'] or '-':<13} reason={r['reason']}"
            + (f" cooldown_until={r['cooldown_until']}" if r["cooldown_until"] else "")
            + (
                " capability="
                + str(r["agentic_capability"]["source"])
                + " child="
                + str(r["agentic_capability"]["child_id"])
                + " at="
                + str(r["agentic_capability"]["checked_at"])
                if r.get("agentic_capability")
                else ""
            )
        )

    chosen = [r for r in records if r["route_id"] == selected_id]
    ranked = sorted(
        (r for r in records if r["route_id"] != selected_id and r["failed_stage"] is None),
        key=lambda r: (r["rank"] is None, r["rank"] or 0, r["route_id"]),
    )
    rejected = [r for r in records if r["route_id"] != selected_id and r["failed_stage"]]
    lines.append(f"SELECTED ({len(chosen)})")
    lines.extend(fmt(r) for r in chosen)
    lines.append(f"RANKED / ELIGIBLE ({len(ranked)})")
    lines.extend(fmt(r) for r in ranked)
    for stage in _STAGE_ORDER:
        group = [r for r in rejected if r["failed_stage"] == stage]
        if group:
            lines.append(f"REJECTED AT {stage} ({len(group)})")
            lines.extend(fmt(r) for r in sorted(group, key=lambda r: (r["reason"], r["route_id"])))
    return "\n".join(lines) + "\n"


def _page(text: str, *, no_pager: bool) -> None:
    """Pipe through $PAGER (else ``less -R``) on a TTY; never drops output."""
    if no_pager or not sys.stdout.isatty():
        sys.stdout.write(text)
        return
    import shlex
    import subprocess  # nosec B404 - operator-configured pager only

    command = shlex.split(os.environ.get("PAGER") or "less -R")
    try:
        subprocess.run(command, input=text, text=True, check=False)  # nosec B603
    except OSError:
        sys.stdout.write(text)


def _verified_error(args: argparse.Namespace, message: str, *, exit_code: int) -> int:
    """Keep verified failures to one final document and never echo raw exceptions."""
    if args.json:
        _print_view_json({"error": message})
    else:
        print(f"error: {message}", file=sys.stderr)
    return exit_code


def _verified_opt_in_without_refresh(args: argparse.Namespace) -> bool:
    opted_in = getattr(args, "include_unknown", False) or getattr(args, "allow_metered", False)
    return bool(opted_in) and not getattr(args, "refresh", False)


def verified_refresh_options(args: argparse.Namespace) -> dict[str, Any]:
    """Manual refresh options for the verified view.

    Without a terminal nothing is asked, so UNKNOWN and METERED routes are
    probed only when their own flag was passed.
    """
    opt_in = [
        capacity
        for capacity, flag in (("unknown", "include_unknown"), ("metered", "allow_metered"))
        if getattr(args, flag, False)
    ]
    return {
        "manual": bool(getattr(args, "refresh", False)),
        "interactive": sys.stdin.isatty(),
        "opt_in": tuple(opt_in),
    }


def _metrics(args: argparse.Namespace) -> int:
    from verdict.actions.registry import run_action

    # Determine runs_dir and run_dir
    runs_dir = args.runs_dir
    path_arg = args.path
    daily: bool = getattr(args, "daily", False)
    since: str | None = getattr(args, "since", None)

    # --daily or --since triggers the headline metric report.
    if daily or since:
        # The positional path wins over --runs-dir, as on the per-run branch
        # below: an existing directory is read as given, anything else is a run
        # id under --runs-dir.  A path that is neither is an error, never a
        # silent report on some other directory.
        report_dir = runs_dir
        if path_arg:
            resolved = _resolve_run(path_arg, runs_dir)
            if not resolved.is_dir():
                print(f"metrics path is not a directory: {resolved}", file=sys.stderr)
                return 2
            report_dir = str(resolved)
        result = run_action(
            "headline.metric", {"runs_dir": report_dir, "since": since, "json": args.json}
        )
        data = result.data
        if data.get("error"):
            print(data["error"], file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(data, indent=2, default=str))
        else:
            from verdict.headline_metric import format_headline_report

            print(format_headline_report(data))
        return 0

    if path_arg:
        # Path could be a run directory or a run id
        run_dir = _resolve_run(path_arg, runs_dir)
        result = run_action(
            "metrics", {"run_dir": str(run_dir), "runs_dir": runs_dir, "json": args.json}
        )
    else:
        # Scan runs_dir
        result = run_action("metrics", {"runs_dir": runs_dir, "json": args.json})

    data = result.data
    if data.get("error"):
        print(data["error"], file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(data, indent=2, default=str))
    else:
        # Human-readable output
        print(f"Accepted tasks: {data['accepted_tasks']}")
        if data["dollars"] is not None:
            print(f"Dollars: ${data['dollars']:.4f}")
        else:
            print("Dollars: unknown (some attempts have unknown cost)")
        if data["tasks_per_dollar"] != "undefined":
            print(f"Accepted tasks per dollar: {data['tasks_per_dollar']:.2f}")
        else:
            print("Accepted tasks per dollar: undefined")
        print(f"Free share: {data['free_share']:.2%}")
        print(f"Subscription share: {data['subscription_share']:.2%}")
        print(f"Metered share: {data['metered_share']:.2%}")
        print(f"Unknown capacity share: {data['unknown_capacity_share']:.2%}")
        print(f"Total model attempts: {data['total_model_attempts']}")
        print(f"Runs processed: {data['runs_processed']}")
        if data["runs_skipped"] > 0:
            print(f"Runs skipped: {data['runs_skipped']}")
            for skipped in data["skipped_runs"]:
                print(f"  - {skipped['run_dir']}: {skipped['reason']}")

    return 0 if data.get("runs_processed", 0) > 0 else 1


def _eligibility_verified(args: argparse.Namespace) -> int:
    """Validate before I/O, then wait for the shared consumer's final evidence."""
    incompatible = []
    if getattr(args, "probe", False):
        incompatible.append("--probe")
    if getattr(args, "scope", ""):
        incompatible.append("--scope")
    if getattr(args, "reasoning", False):
        incompatible.append("--reasoning")
    if getattr(args, "frontier", False):
        incompatible.append("--frontier")
    if getattr(args, "provider_family", []):
        incompatible.append("--provider-family")
    if getattr(args, "_prefer_explicit", False) or getattr(args, "prefer", "claude") != "claude":
        incompatible.append("--prefer")
    if incompatible:
        return _verified_error(
            args, "--verified cannot be combined with " + ", ".join(incompatible), exit_code=2
        )
    if _verified_opt_in_without_refresh(args):
        return _verified_error(
            args, "--include-unknown and --allow-metered need --refresh", exit_code=2
        )

    from verdict.orchestration.verified_models import (
        EvidenceSnapshots,
        VerifiedModelQuery,
        project_verified_models,
    )

    query = VerifiedModelQuery(
        status=getattr(args, "status", None),
        provider=getattr(args, "provider", None),
        search=getattr(args, "search", None),
        page=getattr(args, "page", 1),
        page_size=getattr(args, "page_size", 50),
    )
    try:
        # The empty projection shares canonical validation without reading any sources.
        project_verified_models(
            [], [], EvidenceSnapshots(), now=datetime.now(timezone.utc), query=query
        )
    except ValueError:
        return _verified_error(args, "invalid verified model filters or paging", exit_code=2)

    from verdict.actions.verified_models import consume_verified_models

    try:
        result = consume_verified_models(
            gateway=args.gateway,
            query=query,
            no_refresh=bool(getattr(args, "no_refresh", False)),
            **verified_refresh_options(args),
            # The prompt is already written to stderr; keep stdout for the view.
            read_line=lambda _prompt: input(),
            write=lambda line: print(line, file=sys.stderr),
            live=True,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return _verified_error(args, f"verified models failed ({type(exc).__name__})", exit_code=1)
    except KeyboardInterrupt:
        return _verified_error(args, "verified models cancelled", exit_code=130)

    if args.json:
        _print_view_json(result.data)
    elif not result.ok:
        print(f"error: {result.data.get('error', 'verified models failed')}", file=sys.stderr)
    else:
        from verdict.orchestration.verified_models_render import render_verified_plain

        _page(render_verified_plain(result.data), no_pager=bool(getattr(args, "no_pager", False)))
    return 0 if result.ok else result.exit_code or 1


def _eligibility(args: argparse.Namespace) -> int:
    if getattr(args, "verified", False):
        return _eligibility_verified(args)

    from verdict.actions.registry import run_action

    result = run_action(
        "eligibility",
        {
            "gateway": args.gateway,
            "scope": args.scope,
            "prefer": args.prefer,
            "provider_family": list(getattr(args, "provider_family", []) or []),
            "reasoning": bool(args.reasoning),
            "frontier": bool(args.frontier),
            "probe": bool(args.probe),
            "sync_visibility": bool(getattr(args, "sync_visibility", False)),
        },
    )
    payload = result.data
    if not result.ok:
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {payload.get('error', 'eligibility failed')}", file=sys.stderr)
        return result.exit_code or 1
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0
    _page(render_eligibility_text(payload), no_pager=bool(getattr(args, "no_pager", False)))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="verdict orchestration")
    subparsers = parser.add_subparsers(dest="command")
    add_parsers(subparsers)
    args = parser.parse_args()
    code = dispatch(args)
    sys.exit(code or 0)
