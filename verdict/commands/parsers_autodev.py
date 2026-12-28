"""Argument registration for Verdict autodev command family."""

from __future__ import annotations

from typing import Any


def register(subparsers: Any) -> None:
    golden_p = subparsers.add_parser(
        "autodev-golden-path",
        help="Run offline discovery, durable memory, and bounded verification",
    )
    golden_p.add_argument("--objective", required=True, help="Bounded mission objective")
    golden_p.add_argument("--repo", required=True, help="Real Git repository to inspect")
    golden_p.add_argument("--memory-path", default=".verdict-golden-memory.db")
    golden_p.add_argument("--verify", nargs="+", default=["git", "status", "--short"])
    golden_p.add_argument("--owned-path", action="append", default=[])
    golden_p.add_argument("--timeout", type=float, default=10.0)
    golden_p.add_argument("--json", action="store_true")

    stats_p = subparsers.add_parser("stats", help="View routing analytics")
    stats_p.add_argument("--log_path", default=None)

    benchmark_p = subparsers.add_parser(
        "benchmark", help="Run the reproducible local benchmark harness"
    )
    benchmark_p.add_argument("--fixture", default="benchmarks/fixtures/reproducible.json")
    benchmark_p.add_argument("--output-json", default=None)
    benchmark_p.add_argument("--allow-live-provider", action="store_true")
    benchmark_p.add_argument("--live-provider", default=None)
    benchmark_p.add_argument(
        "--savings",
        action="store_true",
        help=(
            "Run the paired legit-task savings bench (we measure). Without --live-paired "
            "this is a labeled simulation that cannot claim savings."
        ),
    )
    benchmark_p.add_argument(
        "--live-paired",
        action="store_true",
        help=(
            "Execute both arms of every --savings task against OMNIROUTE_BASE_URL "
            "(OMNIROUTE_API_KEY) and bind cost/identity/quality to the execution receipts"
        ),
    )

    quickstart_p = subparsers.add_parser(
        "quickstart", help="Run the credential-free deterministic flagship quickstart"
    )
    quickstart_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    quickstart_p.add_argument(
        "--non-interactive", action="store_true", help="Do not prompt for input"
    )
    quickstart_p.add_argument(
        "--dry-run", action="store_true", help="Run the read-only quickstart fixture"
    )

    subparsers.add_parser("ui", help="Launch the Streamlit analytics dashboard")

    serve_p = subparsers.add_parser("serve", help="Launch the FastAPI microservice")
    serve_p.add_argument("--port", type=int, default=8000)
    serve_p.add_argument(
        "--host", default=None, help="Bind address (anonymous mode must be loopback)"
    )
    serve_p.add_argument("--dev", action="store_true", help="Enable hot-reload development mode")

    # New: detect command
    detect_p = subparsers.add_parser("detect", help="Detect available LLM providers")
    detect_p.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    detect_p.add_argument("--json", action="store_true", help="Output JSON")
    detect_p.add_argument(
        "--offline",
        action="store_true",
        help="Deterministic offline mode: no network, no credentials",
    )
    detect_p.add_argument("--config", action="store_true", help="Generate suggested Verdict config")

    certify_p = subparsers.add_parser(
        "certify", help="Emit runtime certification passport JSON (BOD-92 evidence only)"
    )
    certify_p.add_argument(
        "--from",
        dest="certify_from",
        default=None,
        help="Path to DetectedSnapshot JSON fixtures (offline; no live probes)",
    )
    certify_p.add_argument(
        "--json",
        action="store_true",
        default=True,
        help="Output JSON (default; certification is machine-readable)",
    )

    # New: probe command (1-token liveness test before assigning work)
    probe_p = subparsers.add_parser("probe", help="Run a 1-token liveness probe against models")
    probe_p.add_argument(
        "models", nargs="+", help="Model IDs to probe (e.g. openrouter/tencent/hy3:free)"
    )
    probe_p.add_argument(
        "--base-url",
        default="http://localhost:20128/v1",
        help="OpenAI-compatible base URL (default: local OmniRoute)",
    )
    probe_p.add_argument("--timeout", type=float, default=20.0, help="Per-probe timeout seconds")
    probe_p.add_argument(
        "--allow-live-probe",
        action="store_true",
        help="Explicitly consent to network liveness probes",
    )
    probe_p.add_argument("--json", action="store_true", help="Output JSON")

    catalog_p = subparsers.add_parser(
        "catalog", help="Qualify and optionally store a sanitized OmniRoute catalog snapshot"
    )
    catalog_p.add_argument(
        "--base-url", default="http://127.0.0.1:20128", help="OmniRoute base URL"
    )
    catalog_p.add_argument(
        "--management",
        action="store_true",
        help="Use only the documented management endpoint (default fetches both projections)",
    )
    catalog_p.add_argument(
        "--expected-rows",
        type=int,
        default=0,
        help="Exact row count required to qualify (0 = any well-formed non-empty catalog)",
    )
    catalog_p.add_argument("--freshness-seconds", type=int, default=3600)
    catalog_p.add_argument("--db-path", default=None, help="Store qualification in a memory DB")
    catalog_p.add_argument(
        "--probe",
        action="store_true",
        help="Run a bounded liveness sample after catalog qualification",
    )
    catalog_p.add_argument("--probe-limit", type=int, default=16)
    catalog_p.add_argument("--probe-timeout", type=float, default=20.0)
    catalog_p.add_argument(
        "--allow-live-probe",
        action="store_true",
        help="Explicitly consent to network liveness probes",
    )
    catalog_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    metadata_p = subparsers.add_parser(
        "metadata", help="Refresh and inspect Core's independent model metadata store (BOD-108)"
    )
    metadata_sub = metadata_p.add_subparsers(dest="metadata_command", required=True)
    metadata_refresh_p = metadata_sub.add_parser(
        "refresh", help="Fetch models.dev + LiteLLM into the on-disk Core store"
    )
    metadata_refresh_p.add_argument(
        "--store",
        dest="store_path",
        default=None,
        help="Store path (default ~/.verdict/model-metadata.json)",
    )
    metadata_refresh_p.add_argument("--mapping", dest="mapping_path", default=None)
    metadata_refresh_p.add_argument(
        "--models-dev-api-file", default=None, help="Offline models.dev api.json fixture"
    )
    metadata_refresh_p.add_argument(
        "--models-dev-models-file", default=None, help="Offline models.dev models.json fixture"
    )
    metadata_refresh_p.add_argument(
        "--litellm-file", default=None, help="Offline LiteLLM JSON fixture"
    )
    metadata_refresh_p.add_argument(
        "--include-p1",
        action="store_true",
        help=(
            "Fetch OpenRouter /models AA indices into SoftScores (unauthenticated) and "
            "record other P1 skip reasons; fixture p1 payloads still apply when supplied"
        ),
    )
    metadata_refresh_p.add_argument(
        "--json", action="store_true", help="Output machine-readable JSON"
    )
    metadata_service_p = metadata_sub.add_parser(
        "install-service", help="Install or remove the six-hour metadata refresh timer"
    )
    metadata_service_p.add_argument("--dry-run", action="store_true")
    metadata_service_p.add_argument("--uninstall", action="store_true")
    metadata_show_p = metadata_sub.add_parser(
        "show", help="Summarize the on-disk Core metadata store"
    )
    metadata_show_p.add_argument("--store", dest="store_path", default=None)
    metadata_show_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    metadata_lookup_p = metadata_sub.add_parser(
        "lookup", help="Look up one OmniRoute id in the Core store (named drop if unmapped)"
    )
    metadata_lookup_p.add_argument("omniroute_id")
    metadata_lookup_p.add_argument("--store", dest="store_path", default=None)
    metadata_lookup_p.add_argument("--mapping", dest="mapping_path", default=None)
    metadata_lookup_p.add_argument(
        "--requires", default="", help="Comma-separated required caps (unknown → named drop)"
    )
    metadata_lookup_p.add_argument(
        "--json", action="store_true", help="Output machine-readable JSON"
    )
    metadata_coverage_p = metadata_sub.add_parser(
        "arena-coverage", help="Report Arena leaderboard join coverage and reference-set sizes"
    )
    metadata_coverage_p.add_argument(
        "--json", action="store_true", help="Output machine-readable JSON"
    )
    metadata_coverage_p.add_argument(
        "--store",
        dest="store_path",
        default=None,
        help="Core metadata store path (default ~/.verdict/model-metadata.json)",
    )
    metadata_coverage_p.add_argument(
        "--snapshot",
        dest="snapshot_path",
        default=None,
        help="Arena snapshot path (default ~/.verdict/arena-snapshot.json)",
    )

    suggest_p = subparsers.add_parser(
        "suggest", help="Review intelligence suggestions from past outcomes"
    )
    suggest_p.add_argument("--log_path", default=None)

    # --- Trace + Demo (BOD-279) ---
    trace_p = subparsers.add_parser("trace", help="Human-readable trace of an orchestration run")
    trace_p.add_argument("run", help="Run id or run directory")
    trace_p.add_argument("--runs-dir", default=".verdict/runs")
    trace_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    trace_p.add_argument("--step", type=int, default=None, help="Drill into step by seq number")
    trace_p.add_argument("--kind", default=None, help="Filter steps by kind")
    trace_p.add_argument("--routing", action="store_true", help="Show routing evidence detail")
    trace_p.add_argument("--context", action="store_true", help="Show context provenance detail")
    trace_p.add_argument(
        "--panel",
        choices=("context",),
        default=None,
        help="Open a named panel for --node (e.g. 'context' shows context assembly)",
    )
    trace_p.add_argument("--node", default=None, help="Node id for --panel drill-down")
    trace_p.add_argument("--width", type=int, default=100, help="Output width (default: 100)")

    demo_p = subparsers.add_parser(
        "demo", help="Credential-free deterministic demo (offline scenario)"
    )
    demo_p.add_argument(
        "--live",
        action="store_true",
        help=(
            "Do not run the offline scenario. With credentials configured, print how "
            "to start a live run with verdict orchestrate; without them, exit 1"
        ),
    )
    demo_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    demo_p.add_argument(
        "--speed", type=float, default=1.0, help="TUI replay speed multiplier (default: 1.0)"
    )
    demo_p.add_argument(
        "--worker-seconds",
        type=float,
        default=1.5,
        help="Seconds each scripted offline worker runs before returning (default: 1.5)",
    )
    demo_p.add_argument("--width", type=int, default=100, help="Output width (default: 100)")

    doctor_p = subparsers.add_parser(
        "doctor", help="Scan and repair system configuration and connectivity issues"
    )
    doctor_p.add_argument(
        "--fix", action="store_true", help="Automatically repair detected configuration issues"
    )
    doctor_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    doctor_p.add_argument(
        "--preflight-timeout",
        type=float,
        default=120.0,
        metavar="SECONDS",
        help=(
            "Bound the documentation preflight in seconds (default: 120; 0 = unbounded). "
            "A timed-out preflight is reported as an issue."
        ),
    )

    bench_p = subparsers.add_parser("bench", help="Benchmarking tools for context and routing")
    bench_sub = bench_p.add_subparsers(dest="bench_command", required=True)

    import argparse as _argparse

    def _panel_size(val: str) -> int:
        n = int(val)
        if n < 2:
            raise _argparse.ArgumentTypeError(f"--panel-size must be >= 2, got {n}")
        return n

    def _positive_int(val: str) -> int:
        n = int(val)
        if n <= 0:
            raise _argparse.ArgumentTypeError(f"must be a positive integer, got {n}")
        return n

    context_lift_p = bench_sub.add_parser(
        "context-lift",
        help=(
            "Measure context-pack lift on a free model: plant a fact, pack it, "
            "score an unaided vs packed call; writes evidence to VERDICT_HOME/context-lift/. "
            "FREE capacity only. Blocked result exits 0."
        ),
    )
    context_lift_p.add_argument(
        "--json", action="store_true", default=False, help="Print result as JSON on stdout"
    )
    context_lift_p.add_argument(
        "--base-url",
        default=None,
        metavar="URL",
        help="Gateway URL (default: OmniRoute at localhost:20128)",
    )
    context_lift_p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        dest="dry_run",
        help="Plan the context pack but do not make model calls",
    )
    context_lift_p.add_argument(
        "--forwarding",
        action="store_true",
        default=False,
        help="Run the two-node coordinator context-forwarding bench",
    )
    context_lift_p.add_argument(
        "--allow-priced",
        action="store_true",
        default=False,
        dest="allow_priced",
        help=(
            "Also admit 'cheaper' (priced ≤ $1/M) routes. "
            "Default: local and free-tier only. "
            "The timer's ExecStart never passes this flag."
        ),
    )
    _svc_grp = context_lift_p.add_mutually_exclusive_group()
    _svc_grp.add_argument(
        "--install-service",
        action="store_true",
        default=False,
        dest="install_service",
        help="Install (or update) the daily systemd timer for this bench",
    )
    _svc_grp.add_argument(
        "--uninstall",
        action="store_true",
        default=False,
        help="Remove the daily systemd timer (mutually exclusive with --install-service)",
    )

    fusion_plan_p = bench_sub.add_parser(
        "fusion-plan",
        help=(
            "FU1 fusion planning benchmark: panel of FREE lesser-model planners "
            "plus synthesis; writes results to VERDICT_HOME/fusion-bench/. "
            "Panel and synthesizer option (b) require FREE capacity. "
            "Never METERED or UNKNOWN. Fails closed if the minimum panel size "
            "cannot be reached."
        ),
    )
    fusion_plan_p.add_argument(
        "--json", action="store_true", default=False, help="Print full report as JSON on stdout"
    )
    fusion_plan_p.add_argument(
        "--base-url",
        default=None,
        metavar="URL",
        dest="base_url",
        help="Gateway URL (default: OmniRoute at localhost:20128)",
    )
    fusion_plan_p.add_argument(
        "--goals-fixture",
        default=None,
        metavar="FILE",
        dest="goals_fixture",
        help=(
            "Path to a JSON goals fixture file "
            "(default: benchmarks/fixtures/fusion-plan-bench-goals.json "
            "relative to the repo root). "
            'Schema: {"goals": [{"id": str, "goal": str, "constraints": str}]}'
        ),
    )
    fusion_plan_p.add_argument(
        "--panel-size",
        type=_panel_size,
        default=3,
        metavar="N",
        dest="panel_size",
        help="Number of FREE panel planners to run (default: 3, minimum: 2)",
    )
    fusion_plan_p.add_argument(
        "--max-calls",
        type=_positive_int,
        default=10,
        metavar="N",
        dest="max_calls",
        help="Total LLM-call cap for the whole run (default: 10)",
    )
    fusion_plan_p.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=500_000,
        metavar="N",
        dest="max_tokens",
        help="Total input+output token cap for the whole run (default: 500000)",
    )
    fusion_plan_p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        dest="dry_run",
        help="Validate config and load goals but do not make any model calls",
    )

    research_pack_p = bench_sub.add_parser(
        "research-pack",
        help=(
            "RS1 research-stage bench: retrieval pack vs free researchers plus "
            "frontier synthesis, with a same-size control. Requires --stop-rule. "
            "Live calls need --allow-live and a budget. Does not change orchestrate."
        ),
    )
    research_pack_p.add_argument(
        "--json", action="store_true", default=False, help="Print the report as JSON"
    )
    research_pack_p.add_argument(
        "--stop-rule",
        default=None,
        metavar="FILE",
        dest="stop_rule",
        help="YAML stop rule written before the run (required)",
    )
    research_pack_p.add_argument(
        "--task-set",
        default=None,
        metavar="FILE",
        dest="task_set",
        help="Task set JSON (default: benchmarks/fixtures/research-pack-tasks.json)",
    )
    research_pack_p.add_argument(
        "--repo",
        default=None,
        metavar="DIR",
        help="Repository root used to build packs (default: current directory)",
    )
    research_pack_p.add_argument(
        "--worker-route",
        default="fixture/worker",
        dest="worker_route",
        help="Worker route used in every arm",
    )
    research_pack_p.add_argument(
        "--worker-budget",
        type=_positive_int,
        default=4096,
        dest="worker_budget",
        help="Worker token budget used in every arm (default: 4096)",
    )
    research_pack_p.add_argument(
        "--allow-live",
        action="store_true",
        default=False,
        dest="allow_live",
        help="Consent to live model calls",
    )
    research_pack_p.add_argument(
        "--max-calls",
        type=_positive_int,
        default=None,
        dest="max_calls",
        help="Call cap for a live run",
    )
    research_pack_p.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=None,
        dest="max_tokens",
        help="Token cap for a live run",
    )
    research_pack_p.add_argument(
        "--fixture-mode",
        action="store_true",
        default=False,
        dest="fixture_mode",
        help="Run labelled fixture researchers and workers; no live calls",
    )
    research_pack_p.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        dest="dry_run",
        help="Load the task set and stop rule; make no model calls",
    )
