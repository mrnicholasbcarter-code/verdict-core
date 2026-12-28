"""CLI dispatch. Handlers remain looked up on verdict.cli for patch compatibility."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from verdict.commands.parsers_pr_watcher import _default_state_dir, _repos_from_env
from verdict.harness_claude import DEFAULT_BASE_URL as CLAUDE_HARNESS_DEFAULT_BASE_URL
from verdict.harness_claude import DEFAULT_TOKEN_ENV as CLAUDE_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_cline import DEFAULT_BASE_URL as CLINE_HARNESS_DEFAULT_BASE_URL
from verdict.harness_cline import DEFAULT_TOKEN_ENV as CLINE_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_codex import DEFAULT_BASE_URL as CODEX_HARNESS_DEFAULT_BASE_URL
from verdict.harness_codex import DEFAULT_TOKEN_ENV as CODEX_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_cursor import DEFAULT_BASE_URL as CURSOR_HARNESS_DEFAULT_BASE_URL
from verdict.harness_cursor import DEFAULT_TOKEN_ENV as CURSOR_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_hermes import DEFAULT_BASE_URL as HERMES_HARNESS_DEFAULT_BASE_URL
from verdict.harness_hermes import DEFAULT_MODEL as HERMES_HARNESS_DEFAULT_MODEL
from verdict.harness_hermes import DEFAULT_TOKEN_ENV as HERMES_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_opencode import DEFAULT_BASE_URL as OPENCODE_HARNESS_DEFAULT_BASE_URL
from verdict.harness_opencode import DEFAULT_TOKEN_ENV as OPENCODE_HARNESS_DEFAULT_TOKEN_ENV
from verdict.harness_prime import DEFAULT_BASE_URL as PRIME_HARNESS_DEFAULT_BASE_URL
from verdict.harness_prime import DEFAULT_TOKEN_ENV as PRIME_HARNESS_DEFAULT_TOKEN_ENV


def _resolve_run_dir(run: str, runs_dir: str) -> Path:
    """Resolve a run identifier to a directory path."""
    p = Path(run)
    if p.is_dir():
        return p
    candidate = Path(runs_dir) / run
    if candidate.is_dir():
        return candidate
    # Try absolute path
    if p.exists():
        return p
    return candidate


def _run_ref(run: str, runs_dir: str) -> str:
    """The run reference the user typed, so a printed command can be pasted back."""
    import shlex

    ref = shlex.quote(run)
    if runs_dir != _DEFAULT_RUNS_DIR and not Path(run).is_dir():
        ref += f" --runs-dir {shlex.quote(runs_dir)}"
    return ref


_DEFAULT_RUNS_DIR = ".verdict/runs"


def _cmd_trace(args: argparse.Namespace) -> None:
    """Handle ``verdict trace`` CLI command."""
    import json
    import shutil

    from verdict.actions.registry import run_action

    run_dir = _resolve_run_dir(args.run, args.runs_dir)

    # --panel context --node N: render the context assembly for one node
    panel = getattr(args, "panel", None)
    node = getattr(args, "node", None)
    if panel == "context":
        from verdict.actions.views import _action_context_view
        from verdict.design import presentation_mode
        from verdict.orchestration.context_render import (
            context_json,
            render_context,
            render_context_text,
        )

        if node is None:
            # parsers enforce --node is required with --panel
            # but guard here too so the error is actionable
            print("error: --panel context requires --node", file=sys.stderr)
            sys.exit(2)
        # run_dir is already resolved; pass it as-is so it is not joined twice.
        result = _action_context_view(run=str(run_dir), runs_dir=str(run_dir.parent), node=node)
        if not result.ok:
            print(result.data.get("error", "context failed"), file=sys.stderr)
            sys.exit(result.exit_code or 1)
        if args.json:
            print(json.dumps(context_json(result.data["view"]), indent=2, default=str))
            return
        view = result.data["view"]
        mode = presentation_mode(stream=sys.stdout)
        if mode.color:
            from rich.console import Console

            width = shutil.get_terminal_size(fallback=(100, 24)).columns
            console = Console(width=width, force_terminal=True, color_system=mode.color_system)
            console.print(render_context(view, mode))
        else:
            print(render_context_text(view, mode.width), end="")
        return

    params: dict[str, object] = {
        "run_dir": str(run_dir),
        "json": args.json,
        "width": args.width,
        "run_ref": _run_ref(args.run, args.runs_dir),
    }
    if args.step is not None:
        params["step"] = args.step
    if args.kind is not None:
        params["kind"] = args.kind
    if args.routing:
        params["routing"] = True
    if args.context:
        params["context"] = True

    result = run_action("trace.view", params)
    if args.json:
        print(json.dumps(result.data, indent=2, default=str))
    elif "text" in result.data:
        print(result.data["text"], end="")
    else:
        print(json.dumps(result.data, indent=2, default=str))
    if not result.ok:
        sys.exit(result.exit_code or 1)


def _cmd_pr_watch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Handle ``verdict pr-watch`` CLI command."""
    import json
    import sys

    from verdict.pr_watcher import run_watcher
    from verdict.pr_watcher_github import create_github_client
    from verdict.pr_watcher_state import WatcherState

    # Collect repos from args and env
    repos = list(args.repo)
    if not repos:
        repos = _repos_from_env()

    if not repos:
        parser.error("no repositories to watch: use --repo or set VERDICT_PR_WATCH_REPOS")

    # Determine state directory
    state_dir = args.state_dir or _default_state_dir()
    if not state_dir:
        parser.error("not in a git repository and --state-dir not provided")

    # Create GitHub client
    linear_team_keys = (
        list(args.linear_team_keys) if getattr(args, "linear_team_keys", None) else None
    )
    gh = create_github_client(linear_team_keys=linear_team_keys)

    # Create state
    state = WatcherState(Path(state_dir))

    # Run the watcher
    try:
        result = run_watcher(
            gh=gh, state=state, repos=repos, linear=None, max_attempts=args.max_attempts
        )
    except ValueError as exc:
        # Naive clock or other validation error
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # Any other exception - report and exit 1, never traceback
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    # Output
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    # Print error and type to stderr in BOTH modes
    if result.get("error") or result.get("type"):
        print(f"error={result.get('error', '')} type={result.get('type', '')}", file=sys.stderr)
    if not args.json:
        for repo in repos:
            repo_errors = [e for e in result.get("repo_errors", []) if e.get("repo") == repo]
            if repo_errors:
                for err in repo_errors:
                    print(f"{repo}: ERROR {err.get('error', 'unknown')}")
            else:
                # Count reruns per repo using the repo field in rerun outcomes
                repo_reruns = [r for r in result.get("reruns", []) if r.get("repo") == repo]
                repo_notifications = [
                    n for n in result.get("notifications", []) if n.get("repo") == repo
                ]
                print(
                    f"{repo}: PRs seen={len([o for o in result.get('observations', []) if o.get('repo') == repo])}, "
                    f"actions={len(repo_reruns) + len(repo_notifications)}, "
                    f"errors={len(repo_errors)}"
                )

    # Exit 0 only when ok is True
    sys.exit(0 if result.get("ok") else 1)


def _cmd_deliver(args: argparse.Namespace) -> None:
    """Handle ``verdict deliver`` CLI command."""
    from verdict.commands.parsers_deliver import EXIT_FAILED, EXIT_REFUSED
    from verdict.orchestration import deliver_service as _ds
    from verdict.orchestration.deliver_publish import resolve_origin_repo, run_command
    from verdict.orchestration.deliver_review import DEFAULT_GATEWAY, make_cross_family_reviewer
    from verdict.orchestration.deliver_service import DeliverRunRequest, DeliverStatus, deliver_run

    repo_root_arg = getattr(args, "repo", None)
    push_from_arg = getattr(args, "push_from", None)
    base_repo_root = (
        Path(repo_root_arg).expanduser().resolve() if repo_root_arg else Path.cwd().resolve()
    )
    run_dir = _resolve_run_dir(args.run, args.runs_dir)
    push_from = Path(push_from_arg).expanduser() if push_from_arg else None
    request = DeliverRunRequest(
        run_dir=run_dir,
        issue_number=args.issue,
        issue_title=args.issue_title,
        base_branch=args.base,
        dry_run=args.dry_run,
        manual_unbound=bool(getattr(args, "manual_unbound", False)),
        ci_deadline_s=args.ci_deadline * 60.0,
        ci_repair_attempts=int(getattr(args, "ci_repair_attempts", 2)),
        run_ready_gate=not args.no_ready,
        push_timeout_s=args.push_timeout * 60.0,
        repo_dir=push_from,
        repo_root=base_repo_root,
        repository=resolve_origin_repo(run_command, base_repo_root),
    )
    reviewer = make_cross_family_reviewer(
        repo=base_repo_root,
        out_dir=run_dir / "deliver-review",
        gateway=os.environ.get("VERDICT_GATEWAY", DEFAULT_GATEWAY),
    )
    outcome = deliver_run(request, reviewer=reviewer, read_run_binding=_ds.DEFAULT_READ_RUN_BINDING)

    if args.json:
        print(json.dumps(outcome.to_dict(), indent=2, default=str))
    elif outcome.status is DeliverStatus.DRY_RUN:
        print(f"dry run: nothing was pushed or created\nbranch: {outcome.branch}")
        print(f"base: {outcome.base_branch}\ntitle: {outcome.title}")
    elif outcome.ok:
        print(outcome.pr_url)
    else:
        stream = sys.stderr
        print(f"{outcome.status.value}: {outcome.reason}: {outcome.message}", file=stream)

    if outcome.status is DeliverStatus.REFUSED:
        sys.exit(EXIT_REFUSED)
    if not outcome.ok:
        sys.exit(EXIT_FAILED)


def _cmd_admission(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Handle ``verdict admission <sub>`` CLI commands."""
    if getattr(args, "admission_command", None) != "refresh":
        parser.print_help()
        return
    _cmd_admission_refresh(args)


def _cmd_admission_refresh(args: argparse.Namespace) -> None:
    """``verdict admission refresh``: fetch the OmniRoute admission snapshot.

    Writes ``~/.verdict/admit-last-good.json`` via the same atomic path that
    the serve/relay path uses.  Makes no model or inference calls — only the
    OmniRoute catalog, provider, health and quota reads.

    Exits 0 on a fully fresh snapshot (``stale_served == ()``).
    Exits 1 when the fetch fails or surfaces are stale (last-good intact).
    """
    import json as _json

    if getattr(args, "install_service", False) or getattr(args, "uninstall", False):
        from verdict import admit_snapshot_service

        result = admit_snapshot_service.manage_service(
            dry_run=getattr(args, "dry_run", False), uninstall=getattr(args, "uninstall", False)
        )
        if getattr(args, "output_json", False):
            print(_json.dumps(result, indent=2, default=str))
        else:
            status = "uninstalled" if getattr(args, "uninstall", False) else "installed"
            changed = result.get("changed", False)
            print(f"admit-snapshot timer {status}; changed={changed}")
        return

    from verdict.free_tier_admit import (
        LiveAdmitError,
        load_omniroute_admit_snapshot,
        omniroute_endpoint_from_env,
    )

    endpoint = omniroute_endpoint_from_env()
    if endpoint is None or not str(endpoint[0] or "").strip():
        msg = "OmniRoute not configured; set OMNIROUTE_BASE_URL or omniroute-api-key"
        if getattr(args, "output_json", False):
            print(_json.dumps({"ok": False, "reason": "omniroute_not_configured", "detail": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        sys.exit(1)

    base_url, api_key = endpoint
    # Use a 2-minute aggregate deadline (more generous than serve's 30 s) so
    # the background keeper succeeds on a loaded host.
    try:
        snapshot = load_omniroute_admit_snapshot(
            base_url, api_key=api_key, aggregate_deadline_seconds=120.0
        )
    except LiveAdmitError as exc:
        msg = f"admission snapshot fetch failed: {exc.code}: {exc}"
        if getattr(args, "output_json", False):
            print(_json.dumps({"ok": False, "reason": exc.code, "detail": str(exc)}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        sys.exit(1)

    # A snapshot with stale surfaces or an incomplete state is not a success —
    # exit non-zero so the doctor "last result" row reflects the true state.
    stale = list(snapshot.stale_served)
    incomplete = not snapshot.catalog or not snapshot.connections
    ok = not stale and not incomplete

    out: dict[str, object] = {
        "ok": ok,
        "admitted_free": len(snapshot.free_tier),
        "active_providers": sorted(snapshot.active_providers),
        "stale_served": stale,
    }
    if incomplete:
        out["reason"] = "incomplete_snapshot"
    if getattr(args, "output_json", False):
        print(_json.dumps(out, indent=2, default=str))
    else:
        if ok:
            print(
                f"admission snapshot written; "
                f"providers={len(snapshot.active_providers)} "
                f"free_tier={len(snapshot.free_tier)}"
            )
        else:
            detail = f"stale_served={stale}" if stale else "incomplete snapshot"
            print(f"warning: {detail}", file=sys.stderr)
    if not ok:
        sys.exit(1)


def _cmd_bench(args: argparse.Namespace) -> None:
    """Handle ``verdict bench <sub>`` CLI commands."""
    if args.bench_command == "context-lift":
        _cmd_bench_context_lift(args)
    elif args.bench_command == "fusion-plan":
        _cmd_bench_fusion_plan(args)
    elif args.bench_command == "research-pack":
        _cmd_bench_research_pack(args)


def _cmd_bench_context_lift(args: argparse.Namespace) -> None:
    """``verdict bench context-lift``: measure context-pack lift on a free model.

    FREE capacity only.  A blocked result (no qualified free identity) exits 2
    so systemd records a failed unit; ``verdict doctor`` then surfaces it as a
    warning, not ok.  A dry-run always exits 0.
    """
    import json as _json
    from datetime import datetime, timezone

    if getattr(args, "install_service", False) or getattr(args, "uninstall", False):
        from verdict import context_lift_service

        result = context_lift_service.manage_service(uninstall=getattr(args, "uninstall", False))
        if getattr(args, "json", False):
            print(_json.dumps(result, indent=2))
        else:
            status = "uninstalled" if getattr(args, "uninstall", False) else "installed"
            print(f"{context_lift_service.TIMER} {status}: {result.get('plan')}")
        return

    from verdict.context_lift import (
        _FORWARDING_RECEIPT_FIELDS,
        _RECEIPT_FIELDS,
        run_context_lift,
        run_context_lift_forwarding,
    )
    from verdict.live_routing import DEFAULT_GATEWAY
    from verdict.paths import verdict_home

    base_url = getattr(args, "base_url", None) or DEFAULT_GATEWAY
    execute = not getattr(args, "dry_run", False)
    allow_priced = getattr(args, "allow_priced", False)
    forwarding = getattr(args, "forwarding", False)

    if forwarding:
        try:
            result = run_context_lift_forwarding(
                base_url=base_url, execute=execute, allow_priced=allow_priced
            )
        except FileNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(2)
        raw = result.get("receipt") or {}
        receipt = {k: raw.get(k) for k in _FORWARDING_RECEIPT_FIELDS}
        home = verdict_home()
        out_dir = home / "context-lift"
        out_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        out_file = out_dir / f"ctx-forwarding-{stamp}.json"
        receipt["invocation_id"] = os.environ.get("INVOCATION_ID") or None
        payload = _json.dumps(receipt, indent=2)
        out_file.write_text(payload, encoding="utf-8")
        (out_dir / "latest-forwarding.json").write_text(payload, encoding="utf-8")
        conclusion = receipt.get("conclusion", "unknown")
        if getattr(args, "json", False):
            print(payload)
        else:
            print(f"context-lift-forwarding: {conclusion}; evidence written to {out_file}")
        # OpenSpec: the forwarding bench exits 0 on blocked routes.
        return

    result = run_context_lift(base_url=base_url, execute=execute, allow_priced=allow_priced)
    # Build evidence from an explicit allowlist so that internal fields such as
    # working_state never reach disk or stdout (CodeQL py/clear-text-storage).
    raw = result.get("receipt") or {}
    receipt = {k: raw.get(k) for k in _RECEIPT_FIELDS}

    # Write evidence under $VERDICT_HOME/context-lift/
    home = verdict_home()
    out_dir = home / "context-lift"
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    out_file = out_dir / f"{stamp}.json"
    # invocation_id ties the receipt to the systemd unit run that wrote it.  systemd
    # gives every process of one runtime cycle of a unit the same $INVOCATION_ID and
    # exposes it as the unit's InvocationID property, so doctor can tell the receipt
    # of the failed unit run from a later manual or --dry-run receipt (no
    # INVOCATION_ID, or another unit's) that overwrote latest.json.
    receipt["invocation_id"] = os.environ.get("INVOCATION_ID") or None
    payload = _json.dumps(receipt, indent=2)
    out_file.write_text(payload, encoding="utf-8")
    (out_dir / "latest.json").write_text(payload, encoding="utf-8")

    conclusion = receipt.get("conclusion", "unknown")
    if getattr(args, "json", False):
        print(payload)
    else:
        identity = receipt.get("identity_id", "unknown")
        print(f"context-lift: {conclusion} ({identity}); evidence written to {out_file}")
    # A blocked result that actually ran (not --dry-run) exits 2: systemd records
    # a failed unit so doctor can surface the block as a warning rather than ok.
    if conclusion == "blocked" and execute:
        sys.exit(2)


def _cmd_bench_fusion_plan(args: argparse.Namespace) -> None:
    """``verdict bench fusion-plan``: FU1 fusion planning benchmark.

    Panel members and synthesizer option (b) require FREE capacity.
    Synthesizer option (a) and the top-planner baseline may use SUBSCRIPTION.
    Never METERED or UNKNOWN. Fails closed when the minimum panel size cannot
    be reached. Results are written under ``$VERDICT_HOME/fusion-bench/``.

    Running the benchmark live is a post-merge task; this command wires up the
    production caller but should not be executed in CI.
    """
    import asyncio
    import json as _json
    from datetime import datetime, timezone
    from pathlib import Path as _Path

    from verdict.fusion_plan_bench import (
        RECEIPT_FIELDS,
        FusionBenchConfig,
        run_fusion_plan_bench,
        summary_table,
    )
    from verdict.live_routing import DEFAULT_GATEWAY
    from verdict.paths import verdict_home

    base_url: str = getattr(args, "base_url", None) or DEFAULT_GATEWAY
    dry_run: bool = bool(getattr(args, "dry_run", False))
    emit_json: bool = bool(getattr(args, "json", False))

    try:
        cfg = FusionBenchConfig(
            panel_size=getattr(args, "panel_size", 3),
            max_calls=getattr(args, "max_calls", 10),
            max_tokens=getattr(args, "max_tokens", 500_000),
        )
    except ValueError as exc:
        print(f"error: invalid config: {exc}", file=sys.stderr)
        sys.exit(2)

    # Load goals fixture.
    fixture_path_arg: str | None = getattr(args, "goals_fixture", None)
    if fixture_path_arg:
        fixture_path = _Path(fixture_path_arg)
    else:
        # Default: relative to the repo root (detected via pyproject.toml or cwd).
        import importlib.resources

        try:
            # Installed package: use importlib.resources.
            ref = (
                importlib.resources.files("benchmarks")
                / "fixtures"
                / "fusion-plan-bench-goals.json"
            )
            fixture_path = _Path(str(ref))
        except (TypeError, ModuleNotFoundError):
            fixture_path = _Path("benchmarks/fixtures/fusion-plan-bench-goals.json")

    if not fixture_path.exists():
        print(f"error: goals fixture not found: {fixture_path}", file=sys.stderr)
        sys.exit(2)

    try:
        fixture = _json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"error: cannot load goals fixture: {exc}", file=sys.stderr)
        sys.exit(2)

    goals = fixture.get("goals", [])
    if not goals:
        print("error: goals fixture has no goals", file=sys.stderr)
        sys.exit(2)

    if dry_run:
        print(f"fusion-plan bench: dry-run; {len(goals)} goal(s) loaded from {fixture_path}")
        print(
            f"  panel_size={cfg.panel_size} max_calls={cfg.max_calls} max_tokens={cfg.max_tokens}"
        )
        return

    # Build a live EligibilityLadder-based selector and DirectGatewayExecutor.
    from verdict.credentials_store import resolve_api_key
    from verdict.orchestration.eligibility_report import build_selector
    from verdict.orchestration.executors import DirectGatewayExecutor

    api_key = resolve_api_key()
    if api_key is None:
        print("BLOCKED: set VERDICT_OMNIROUTE_API_KEY for the OmniRoute gateway", file=sys.stderr)
        sys.exit(2)

    try:
        selector = build_selector(base_url, scope="", prefer="")
    except Exception as exc:
        print(f"error: cannot build selector: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)

    executor = DirectGatewayExecutor(base_url=base_url, api_key=api_key)

    import re as _re

    _safe_component_re = _re.compile(r"^[A-Za-z0-9._-]+$")

    def _sanitize_component(val: str, name: str) -> str:
        """Reject or sanitize a path component that comes from user-supplied data.

        Allows only ``[A-Za-z0-9._-]``, rejects empty strings and the special
        names ``.`` and ``..``, and raises ``ValueError`` for anything else so
        the caller can skip the goal gracefully rather than writing outside the
        intended output directory.
        """
        if not val or val in (".", ".."):
            raise ValueError(f"{name} is empty or reserved: {val!r}")
        if not _safe_component_re.match(val):
            raise ValueError(
                f"{name} contains characters not allowed in a path component "
                f"(allowed: A-Za-z0-9._-): {val!r}"
            )
        return val

    home = verdict_home()
    out_dir = home / "fusion-bench"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir_resolved = out_dir.resolve()

    all_reports = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for entry in goals:
        raw_goal_id: str = str(entry.get("id", "unknown"))
        goal_text: str = str(entry.get("goal", ""))
        constraints: str = str(entry.get("constraints", ""))

        if not goal_text:
            print(f"warning: skipping goal {raw_goal_id!r}: empty goal text", file=sys.stderr)
            continue

        try:
            goal_id = _sanitize_component(raw_goal_id, "goal_id")
        except ValueError as exc:
            print(f"warning: skipping goal {raw_goal_id!r}: {exc}", file=sys.stderr)
            continue

        report = asyncio.run(
            run_fusion_plan_bench(
                goal=goal_text,
                goal_id=goal_id,
                constraints=constraints,
                selector=selector,
                executor=executor,
                config=cfg,
            )
        )
        all_reports.append(report)

        # Write one result file per goal per arm.
        for arm_key in (
            [f"panel_{i}" for i in range(len(report.panel_members))]
            + [f"synth_{s.synth_option}" for s in report.synth_results]
            + [b.arm for b in report.baselines]
        ):
            arm_data = report.arm_dict(arm_key)
            # Restrict to receipt fields allowlist.
            safe_data = {k: arm_data.get(k) for k in RECEIPT_FIELDS}
            out_file = out_dir / f"{stamp}-{goal_id}-{arm_key}.json"
            # Defense-in-depth: ensure resolved path stays inside out_dir.
            if not out_file.resolve().is_relative_to(out_dir_resolved):
                raise RuntimeError(
                    f"output path escape detected: {out_file} is not under {out_dir}"
                )
            out_file.write_text(_json.dumps(safe_data, indent=2), encoding="utf-8")

    # Write summary.
    summary_path = out_dir / f"{stamp}-summary.txt"
    summary_text = summary_table(all_reports)
    summary_path.write_text(summary_text, encoding="utf-8")

    if emit_json:
        # Full report as JSON (uses report dataclasses — convert to dicts).
        import dataclasses

        output = [dataclasses.asdict(r) for r in all_reports]
        print(_json.dumps(output, indent=2, default=str))
    else:
        print(f"fusion-plan bench: {len(all_reports)} goal(s) run; results in {out_dir}")
        print(summary_text)


def _cmd_bench_research_pack(args: argparse.Namespace) -> None:
    """``verdict bench research-pack``: RS1 three-arm research-stage bench."""
    from verdict.paths import verdict_home
    from verdict.research_pack_bench import (
        ResearchBenchError,
        run_research_pack_bench,
        write_report,
    )

    stop_rule = Path(args.stop_rule) if getattr(args, "stop_rule", None) else None
    task_set = (
        Path(args.task_set)
        if getattr(args, "task_set", None)
        else (Path("benchmarks/fixtures/research-pack-tasks.json"))
    )
    repo = Path(args.repo) if getattr(args, "repo", None) else Path.cwd()
    fixture_mode = bool(getattr(args, "fixture_mode", False))
    if getattr(args, "dry_run", False):
        from verdict.bench_harness import load_task_set
        from verdict.research_pack_bench import load_stop_rule

        try:
            rule = load_stop_rule(stop_rule)
            tasks = load_task_set(task_set)
        except (ResearchBenchError, Exception) as exc:
            print(f"research-pack bench refused: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        print(f"research-pack bench: dry-run; {len(tasks)} task(s); stop_rule_sha256={rule.digest}")
        return

    if not fixture_mode:
        print(
            "research-pack bench refused: live runs need --fixture-mode in this "
            "build, or a post-merge live worker; pass --dry-run to validate inputs",
            file=sys.stderr,
        )
        raise SystemExit(2)

    def _fixture_worker(task: object, pack: str, route: str, budget: int) -> dict[str, object]:
        del task, route
        clipped = pack[: max(0, budget * 4)]
        return {"passed": bool(clipped.strip()), "frontier_tokens": 0, "free_tokens": 0}

    def _fixture_researchers(task: object, call_cap: int, token_cap: int) -> list[dict[str, str]]:
        findings: list[dict[str, str]] = []
        owned = getattr(task, "owned_files", ())
        excerpt = max(1, min(200, token_cap * 4))
        repo_root = repo.resolve()
        for rel in list(owned)[: max(0, call_cap)]:
            path = (repo / str(rel)).resolve()
            try:
                path.relative_to(repo_root)
            except ValueError:
                continue
            if path.is_file():
                try:
                    if path.stat().st_size > 262_144:
                        continue
                    with path.open("r", encoding="utf-8") as handle:
                        text = handle.read(excerpt)
                except (OSError, UnicodeDecodeError):
                    continue
                findings.append(
                    {
                        "claim": text.splitlines()[0] if text else str(rel),
                        "source": str(rel),
                        "tool": "read_file",
                    }
                )
        return findings

    try:
        report = run_research_pack_bench(
            task_set=task_set,
            stop_rule=stop_rule,
            repo=repo,
            worker_route=str(getattr(args, "worker_route", None) or "fixture/worker"),
            worker_budget=4096
            if getattr(args, "worker_budget", None) is None
            else int(args.worker_budget),
            worker=_fixture_worker,
            researchers=_fixture_researchers,
            allow_live=False,
            max_calls=getattr(args, "max_calls", None),
            max_tokens=getattr(args, "max_tokens", None),
            fixture_mode=True,
        )
    except ResearchBenchError as exc:
        print(f"research-pack bench refused: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    out_dir = verdict_home() / "research-bench"
    write_report(report, out_dir)
    if getattr(args, "json", False):
        payload = {k: v for k, v in report.items() if k != "markdown"}
        print(json.dumps(payload, indent=2))
    else:
        print(report["markdown"], end="")
        print(f"research-pack bench: report in {out_dir}")


def _cmd_demo(args: argparse.Namespace) -> None:
    """Handle ``verdict demo`` CLI command."""
    import json
    import shutil
    import tempfile

    from verdict.actions.registry import run_action

    if args.live:
        result = run_action("demo.run", {"live": True, "json": args.json, "width": args.width})
        if "text" in result.data:
            print(result.data["text"])
        elif not result.ok:
            print(result.data.get("error", "unknown error"), file=sys.stderr)
        sys.exit(0 if result.ok else 1)

    # Offline: run scenario directly so we keep the temp dir alive for TUI replay
    from verdict.orchestration.claims import derive_claims
    from verdict.orchestration.demo_render import render_claims_text
    from verdict.orchestration.demo_scenario import run_flagship_scenario
    from verdict.orchestration.trace_render import render_trace_text
    from verdict.orchestration.trace_view import trace_view

    workspace = Path(tempfile.mkdtemp(prefix="verdict-demo-"))
    runs_dir = workspace / "runs"
    try:
        worker_seconds = float(getattr(args, "worker_seconds", 1.5))
        result_sc = run_flagship_scenario(
            runs_dir, workspace_root=workspace, worker_seconds=worker_seconds
        )
        events_raw = [
            json.loads(line)
            for line in (result_sc.run_dir / "events.jsonl").read_text().splitlines()
            if line.strip()
        ]
        receipt = json.loads((result_sc.run_dir / "receipt.json").read_text())
        claims = derive_claims(events_raw, receipt, run_dir=result_sc.run_dir)
        tv = trace_view(result_sc.run_dir)

        if args.json:
            print(
                json.dumps(
                    {
                        "trace": tv.to_dict(),
                        "claims": [c.to_dict() for c in claims],
                        "receipt": receipt,
                        "mode": "offline",
                    },
                    indent=2,
                    default=str,
                )
            )
            return

        is_tty = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        if is_tty:
            from verdict.orchestration.tui import follow_replay

            follow_replay(result_sc.run_dir / "events.jsonl", speed=args.speed)
            print()

        label = f"OFFLINE SCENARIO: scripted workers ({worker_seconds:g} s each), injected faults"
        trace_text = render_trace_text(tv, width=args.width)
        claims_text = render_claims_text(claims, width=args.width, label=label)
        print(trace_text)
        print(claims_text, end="")
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def _cmd_ladder(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Handle ``verdict ladder`` CLI command (T3: Slice 1).

    Read-only ladder builder for the planner role. Prints LadderResult
    and shadow event. Exits non-zero on FAIL_CLOSED.
    """
    import json
    import sys

    from verdict.admission import admit, default_runtime_evidence
    from verdict.metadata.mapping import load_identity_map
    from verdict.metadata.records import ModelMetadataError
    from verdict.metadata.store import load_store
    from verdict.openrouter_free_set import load_openrouter_free_set
    from verdict.orchestration.health_cache import HealthCache, default_cache_path
    from verdict.paths import verdict_home
    from verdict.role_ladder_event import build_shadow_event
    from verdict.role_selection import LadderStatus, OpenQuotaView, Role, build_ladder

    role = Role(args.role)
    if role != Role.PLANNER:
        parser.error(f"Role {role.value} not enabled in Slice 1")

    # Provenance is the explicit flag, never whether a metadata store exists.
    fixture_input = bool(args.inventory_fixture)
    if fixture_input:
        with open(args.inventory_fixture) as f:
            fixture = json.load(f)
        inventory_rows = fixture.get("inventory", [])
        connections = fixture.get("connections", [])
    else:
        from verdict.orchestration.run import fetch_connections, fetch_inventory, resolve_api_key

        gateway = os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128")
        api_key = resolve_api_key()
        try:
            inventory_rows = fetch_inventory(gateway, api_key=api_key, timeout=30)
            connections = fetch_connections(gateway, api_key=api_key, timeout=30)
        except Exception as e:
            print(f"error: failed to fetch live inventory: {e}", file=sys.stderr)
            sys.exit(1)

    try:
        metadata_snapshot = load_store()
    except (OSError, ValueError):  # missing or unreadable store: no strength
        metadata_snapshot = None
    try:
        identity_map = load_identity_map() if metadata_snapshot is not None else None
    except (OSError, ModelMetadataError):
        identity_map = None

    # Same read-only state the eligibility ladder reads (build_selector).
    now = datetime.now(timezone.utc)
    state_path = verdict_home() / "orchestration-health.json"
    runtime_evidence = default_runtime_evidence(
        now=now, state_dir=state_path.parent, ladder_state=state_path
    )
    admitted = admit(inventory_rows, connections, runtime_evidence, now=now)
    ladder_result = build_ladder(
        role=role,
        admitted=admitted,
        inventory_rows=inventory_rows,
        connections=connections,
        signals=None,  # T3: no decision signals collected
        quota_view=OpenQuotaView(),
        clock=now,
        metadata_snapshot=metadata_snapshot,
        identity_map=identity_map,
        openrouter_free_set=load_openrouter_free_set(
            now=now, cache_path=state_path.parent / "openrouter-free-set.json", refresh=False
        ),
        health_cache=HealthCache(default_cache_path()),
        state_path=state_path,
        fixture_input=fixture_input,
    )

    # Build shadow event
    admitted_set = sorted(list(admitted.ids))
    shadow_event = build_shadow_event(
        ladder_result,
        role,
        node_id=args.node_id,
        run_id=args.run_id,
        correlation_id=args.correlation_id,
        mode=args.mode,
        admitted_set=admitted_set,
    )

    # Output
    if args.json:
        output = {
            "ladder_result": {
                "status": ladder_result.status.value,
                "reason": ladder_result.reason,
                "ordered_routes": list(ladder_result.ordered_routes),
                "skips": [
                    {"route_id": s.route_id, "stage": s.stage, "reason": s.reason}
                    for s in ladder_result.skips
                ],
                "h0_inventory": ladder_result.h0_inventory,
                "h1_admitted": ladder_result.h1_admitted,
                "h2_narrowed": ladder_result.h2_narrowed,
                "h3_ordered": ladder_result.h3_ordered,
                "route_scores": [
                    {
                        "route_id": rs.route_id,
                        "external_strength": rs.external_strength,
                        "strength_source": rs.strength_source,
                        "strength_age_s": rs.strength_age_s,
                        "reliability_lb": rs.reliability_lb,
                        "n": rs.n,
                        "confidence": rs.confidence,
                        "capacity_class": rs.capacity_class.value,
                        "capacity_confidence": rs.capacity_confidence,
                        "capacity_evidence": rs.capacity_evidence,
                        "pool": rs.pool,
                        "quota_status": rs.quota_status,
                        "exploration": rs.exploration,
                    }
                    for rs in ladder_result.route_scores
                ],
                "legacy_pick": ladder_result.legacy_pick,
                "dynamic_pick": ladder_result.dynamic_pick,
                "agree": ladder_result.agree,
                "signals_digest": ladder_result.signals_digest,
                "metadata_fixture": ladder_result.metadata_fixture,
                "live_proof": ladder_result.live_proof,
            },
            "shadow_event": json.loads(shadow_event.to_json()),
        }
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        # Human-readable output
        print(f"Role: {role.value}")
        print(f"Status: {ladder_result.status.value}")
        if ladder_result.reason:
            print(f"Reason: {ladder_result.reason}")
        print(f"Ordered routes: {list(ladder_result.ordered_routes)}")
        print(f"H0: {ladder_result.h0_inventory[:16]}...")
        print(f"H1: {ladder_result.h1_admitted[:16]}...")
        print(f"H2: {ladder_result.h2_narrowed[:16]}...")
        print(f"H3: {ladder_result.h3_ordered[:16]}...")
        print(f"Legacy pick: {ladder_result.legacy_pick}")
        print(f"Dynamic pick: {ladder_result.dynamic_pick}")
        print(f"Agree: {ladder_result.agree}")

    # Exit non-zero on FAIL_CLOSED
    if ladder_result.status == LadderStatus.FAIL_CLOSED:
        sys.exit(1)


def dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    # Existing integrations monkeypatch verdict.cli.cmd_* and provider helpers.
    # Keep those lookups dynamic until the compatibility contract is migrated.
    from verdict import cli as legacy
    from verdict.orchestration import cli as orchestration_cli

    orchestration_rc = (
        legacy.cmd_verified_completion_view(args)
        if args.command == "eligibility" and getattr(args, "verified", False)
        else orchestration_cli.dispatch(args)
    )
    if orchestration_rc is not None:
        raise SystemExit(orchestration_rc)

    if args.command == "gateway":
        from verdict.actions.registry import run_action

        result = run_action(
            "gateway.connections-snapshot", {"gateway": args.gateway, "out": args.out}
        )
        if not result.ok:
            if result.exit_code == 2 and "error" in result.data:
                parser.error(result.data["error"])
            else:
                # Use the module-level sys import: a local import would shadow
                # it throughout dispatch(), breaking other command branches.
                print(result.data.get("error", "gateway failed"), file=sys.stderr)
                sys.exit(result.exit_code or 1)
        return
    if args.command == "setup":
        scope = "all"
        if args.setup_action == "credentials":
            legacy.cmd_setup_credentials(non_interactive=args.non_interactive)
            return
        if args.setup_action in {"intelligence", "gateways", "harnesses"}:
            scope = args.setup_action
        if getattr(args, "rollback", False):
            legacy.cmd_setup(
                rollback=True,
                rollback_actions=list(getattr(args, "rollback_actions", None) or []),
                output_json=args.json,
                state_dir=getattr(args, "state_dir", None),
            )
        elif args.setup_action == "plan" or args.plan:
            legacy.cmd_setup_plan(output_json=args.json, scope=scope, recommended=args.recommended)
        elif args.setup_action in {"intelligence", "gateways", "harnesses"} and not args.apply:
            # Bare scoped subcommands plan bootstrap for that scope (not the legacy wizard).
            legacy.cmd_setup_plan(output_json=args.json, scope=scope, recommended=True)
        else:
            legacy.cmd_setup(
                dry_run=args.dry_run,
                output_json=args.json,
                non_interactive=args.non_interactive,
                recommended=args.recommended,
                plan_only=False,
                scope=scope,
                allowlist=list(args.allowlist or []),
                consent=bool(args.yes),
                apply=bool(args.apply),
                state_dir=getattr(args, "state_dir", None),
            )
    elif args.command == "credentials":
        if args.credentials_command == "list":
            legacy.cmd_credentials_list(output_json=args.json)
        elif args.credentials_command == "set":
            legacy.cmd_credentials_set(
                name=args.name, force_unregistered=args.force_unregistered, from_stdin=args.stdin
            )
        elif args.credentials_command == "unset":
            legacy.cmd_credentials_unset(name=args.name)
        elif args.credentials_command == "test":
            legacy.cmd_credentials_test(name=args.name)
        else:
            parser.print_help()
            sys.exit(1)
    elif args.command == "route":
        task_text = args.task_flag or args.task
        if not task_text:
            parser.error("verdict route requires a task (positional or --task)")
        legacy.cmd_route(
            task_text,
            args.criticality,
            args.terse,
            output_json=getattr(args, "json", False),
            allow_offline=getattr(args, "allow_offline", False),
            allow_legacy_selector=getattr(args, "allow_legacy_selector", None),
        )
    elif args.command == "autodev":
        if args.autodev_action == "packet":
            if args.packet_action == "shadow":
                legacy.cmd_autodev_packet_shadow(args.episodes, output_json=args.json)
            elif args.packet_action == "canary":
                if args.rollback:
                    legacy.cmd_autodev_packet_canary_rollback(args.rollback, output_json=args.json)
                else:
                    legacy.cmd_autodev_packet_canary(
                        args.episodes, args.admitted, output_json=args.json
                    )
            elif args.packet_action == "execute":
                decision = legacy._cli_execution_path_decision(
                    parser, getattr(args, "execution_path_request", None), packet_path=args.packet
                )
                legacy.cmd_autodev_packet_execute(
                    args.packet,
                    getattr(args, "repo", "."),
                    output_json=args.json,
                    allow_live=getattr(args, "allow_live", False),
                    resume=True,
                    primary_fallback=getattr(args, "primary_fallback", None),
                    prefer_non_primary=getattr(args, "prefer_non_primary", False),
                    base_url=getattr(args, "packet_base_url", None),
                    canary_path=getattr(args, "canary_path", None),
                    delegation=getattr(args, "delegation", None),
                    undelegable_reason=getattr(args, "undelegable_reason", None),
                    execution_path_decision=decision,
                    context_output_policy=getattr(args, "context_output_policy", False),
                )
            else:
                legacy.cmd_autodev_packet(
                    args.packet_action,
                    args.packet,
                    source_path=getattr(args, "source_path", None),
                    model=getattr(args, "model", None),
                    output_json=args.json,
                    family_a_path=getattr(args, "family_a_path", None),
                    family_b_path=getattr(args, "family_b_path", None),
                )
        else:
            if not args.objective:
                parser.error("verdict autodev requires --objective unless using packet operations")
            legacy.cmd_autodev(
                args.objective,
                args.repo,
                orchestrator_model=args.orchestrator_model,
                executor_model=args.executor_model,
                base_url=args.base_url,
                output_json=args.json,
                allow_live=args.allow_live,
                no_mechanical=args.no_mechanical,
                dry_run=args.dry_run,
                execution_path_decision=legacy._cli_execution_path_decision(
                    parser, getattr(args, "execution_path_request", None), task=args.objective
                ),
                worker_harness=getattr(args, "worker_harness", None),
            )
    elif args.command == "autodev-golden-path":
        legacy.cmd_autodev_golden_path(
            args.objective,
            args.repo,
            args.memory_path,
            args.verify,
            args.timeout,
            args.owned_path,
            args.json,
        )
    elif args.command == "stats":
        legacy.cmd_stats(args.log_path)
    elif args.command == "benchmark":
        legacy.cmd_benchmark(
            args.fixture,
            args.output_json,
            allow_live_provider=args.allow_live_provider,
            live_provider=args.live_provider,
            savings=args.savings,
            live_paired=args.live_paired,
        )
    elif args.command == "bench":
        _cmd_bench(args)
    elif args.command == "quickstart":
        legacy.cmd_quickstart(
            output_json=args.json, non_interactive=args.non_interactive, dry_run=args.dry_run
        )
    elif args.command == "trace":
        _cmd_trace(args)
    elif args.command == "demo":
        _cmd_demo(args)
    elif args.command == "ui":
        try:
            from verdict.actions.launch import launch_dashboard

            rc = launch_dashboard()
            if rc:
                sys.exit(rc)
        except ImportError:
            from verdict import present

            present.fail("dashboard", "UI dependencies not found")
            present.note('Install them with: pipx install "verdict-core[all]" --force')
            sys.exit(1)
    elif args.command == "serve":
        # Load credentials from store (exported env vars win)
        from verdict.credentials_store import CredentialsStore

        try:
            CredentialsStore().load_into_env()
        except PermissionError as e:
            from verdict import present

            present.fail("credentials", str(e))
            sys.exit(1)

        try:
            from verdict.api import start_server

            if args.dev:
                os.environ["LLMGATE_AVAILABILITY_PROFILE"] = "development"
                from verdict import present

                present.status(
                    "dev mode",
                    "enabled",
                    "hot-reload enabled (LLMGATE_AVAILABILITY_PROFILE=development)",
                )
            start_server(args.port, args.host, reload=args.dev)
        except ValueError as exc:
            # Startup refused (fail closed): one line naming the setting and its fix.
            from verdict.serve_service import startup_fix

            print(f"verdict serve: {exc}. {startup_fix()}", file=sys.stderr)
            sys.exit(2)
        except ImportError:
            from verdict import present

            present.fail("server", "FastAPI dependencies not found")
            present.note('Install them with: pipx install "verdict-core[all]" --force')
            sys.exit(1)
    elif args.command == "probe":
        legacy.cmd_probe(
            args.models,
            base_url=args.base_url,
            timeout=args.timeout,
            output_json=args.json,
            allow_live_probe=args.allow_live_probe,
        )
    elif args.command == "catalog":
        legacy.cmd_catalog(
            base_url=args.base_url,
            management=args.management,
            expected_rows=args.expected_rows,
            freshness_seconds=args.freshness_seconds,
            db_path=args.db_path,
            probe=args.probe,
            probe_limit=args.probe_limit,
            probe_timeout=args.probe_timeout,
            output_json=args.json,
            allow_live_probe=args.allow_live_probe,
        )
    elif args.command == "ladder":
        _cmd_ladder(parser, args)
    elif args.command == "compare":
        legacy.cmd_compare(
            args.task, args.criticality, allow_offline=getattr(args, "allow_offline", False)
        )
    elif args.command == "detect":
        legacy.cmd_detect(
            verbose=args.verbose,
            output_json=args.json,
            output_config=args.config,
            offline=args.offline,
        )
    elif args.command == "certify":
        legacy.cmd_certify(
            snapshot_path=getattr(args, "certify_from", None),
            output_json=getattr(args, "json", True),
        )
    elif args.command == "suggest":
        legacy.cmd_suggest(args.log_path)
    elif args.command == "doctor":
        legacy.cmd_doctor(
            fix=getattr(args, "fix", False),
            output_json=getattr(args, "json", False),
            preflight_timeout=getattr(args, "preflight_timeout", 120.0),
        )
    elif args.command == "harness":
        if args.harness_target == "codex":
            legacy.cmd_harness_codex(
                args.harness_codex_command,
                base_url=getattr(args, "base_url", CODEX_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", CODEX_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
            )
        elif args.harness_target == "hermes":
            legacy.cmd_harness_hermes(
                args.harness_hermes_command,
                base_url=getattr(args, "base_url", HERMES_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", HERMES_HARNESS_DEFAULT_TOKEN_ENV),
                model=getattr(args, "model", HERMES_HARNESS_DEFAULT_MODEL),
                force=getattr(args, "force", False),
            )
        elif args.harness_target == "claude" and args.harness_claude_command == "compat":
            legacy.cmd_harness_bootstrap(
                "claude",
                "compat",
                ids=args.ids,
                mode=args.mode,
                output_json=getattr(args, "json", False),
            )
        elif args.harness_target == "claude":
            legacy.cmd_harness_claude(
                args.harness_claude_command,
                base_url=getattr(args, "base_url", CLAUDE_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", CLAUDE_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
            )
        elif args.harness_target == "cursor":
            legacy.cmd_harness_cursor(
                args.harness_cursor_command,
                base_url=getattr(args, "base_url", CURSOR_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", CURSOR_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
                wrapper=getattr(args, "wrapper", False),
            )
        elif args.harness_target == "prime" and args.harness_prime_command == "install-service":
            from verdict.actions.registry import run_action

            result = run_action(
                "harness.prime.install-service",
                {"dry_run": args.dry_run, "uninstall": args.uninstall},
            )
            print(json.dumps(result.data, indent=2))
        elif args.harness_target == "prime" and args.harness_prime_command in {
            "select",
            "restore",
            "sync-models",
        }:
            legacy.cmd_harness_bootstrap(
                "prime",
                args.harness_prime_command,
                ids=getattr(args, "ids", []),
                transaction=getattr(args, "transaction", None),
                preview=getattr(args, "preview", False),
                dry_run=getattr(args, "dry_run", False),
                output_json=getattr(args, "json", False),
            )
        elif args.harness_target == "prime":
            legacy.cmd_harness_prime(
                args.harness_prime_command,
                base_url=getattr(args, "base_url", PRIME_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", PRIME_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
                output_json=getattr(args, "json", False),
            )
        elif args.harness_target == "opencode":
            legacy.cmd_harness_opencode(
                args.harness_opencode_command,
                base_url=getattr(args, "base_url", OPENCODE_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", OPENCODE_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
            )
        elif args.harness_target == "cline":
            legacy.cmd_harness_cline(
                args.harness_cline_command,
                base_url=getattr(args, "base_url", CLINE_HARNESS_DEFAULT_BASE_URL),
                token_env=getattr(args, "token_env", CLINE_HARNESS_DEFAULT_TOKEN_ENV),
                force=getattr(args, "force", False),
            )
        else:
            raise SystemExit(f"unknown harness: {args.harness_target}")
    elif args.command == "runtime":
        legacy.cmd_runtime(
            args.runtime_command,
            apply=getattr(args, "apply", False),
            consent=getattr(args, "yes", False),
            service_ids=getattr(args, "service_ids", None),
            output_json=getattr(args, "json", False),
        )
    elif args.command == "acceptance" and args.acceptance_command == "install-service":
        from verdict.actions.registry import run_action

        result = run_action(
            "acceptance.install-service", {"dry_run": args.dry_run, "uninstall": args.uninstall}
        )
        print(json.dumps(result.data, indent=2))
    elif args.command == "acceptance" and args.acceptance_command == "status":
        legacy.cmd_acceptance_status(output_json=args.json)
    elif args.command == "acceptance":
        legacy.cmd_acceptance_run(
            gateway=args.gateway,
            notify=args.notify,
            email=args.email,
            keep=args.keep,
            output_json=args.json,
        )
    elif args.command == "prove-at-rest":
        legacy.cmd_prove_at_rest(
            args.prove_command,
            base_url=getattr(args, "base_url", None),
            state_path=getattr(args, "state_path", None),
            interval=getattr(args, "interval", 300.0),
            timeout=getattr(args, "timeout", 15.0),
            allow_live_probe=getattr(args, "allow_live_probe", False),
            output_json=getattr(args, "json", False),
            max_requests=getattr(args, "max_requests", 300),
            max_wall_seconds=getattr(args, "max_wall_seconds", 600.0),
            agentic_max_routes=getattr(args, "agentic_max_routes", 8),
            agentic_concurrency=getattr(args, "agentic_concurrency", 4),
            agentic_pool_concurrency=getattr(args, "agentic_pool_concurrency", 1),
            agentic_wall_seconds=getattr(args, "agentic_wall_seconds", None),
            inventory_path=getattr(args, "inventory_path", None),
            reprobe=tuple(getattr(args, "reprobe", None) or ()),
            ledger=getattr(args, "ledger", None),
            dry_run=getattr(args, "dry_run", False),
        )
    elif args.command == "identify":
        if args.service_command:
            if (
                args.passive
                or args.screen
                or args.save_report
                or args.refresh_health_cache
                or args.report_file is not None
            ):
                raise SystemExit("service commands cannot be combined with report modes")
            if args.service_command == "register-webhook":
                from verdict.credentials_store import (
                    resolve_gateway_binding,
                    resolve_management_token,
                )
                from verdict.free_tier_admit import normalize_omniroute_origin
                from verdict.omniroute_webhook import DEFAULT_RECEIVER_URL, register_webhook

                token = resolve_management_token()
                if not token:
                    raise SystemExit("register-webhook requires an OmniRoute management token")
                print(
                    json.dumps(
                        register_webhook(
                            origin=normalize_omniroute_origin(resolve_gateway_binding()[0]),
                            management_token=token,
                            url=args.webhook_url or DEFAULT_RECEIVER_URL,
                            dry_run=args.dry_run,
                        ),
                        indent=2,
                        sort_keys=True,
                    )
                )
                return
            from verdict.identify_service import manage_service

            print(
                json.dumps(
                    manage_service(
                        dry_run=args.dry_run,
                        uninstall=args.uninstall or args.service_command == "uninstall-service",
                    ),
                    indent=2,
                )
            )
            return
        if not (args.passive or args.screen):
            raise SystemExit(2)
        if args.save_report and not args.passive:
            raise SystemExit("--save-report requires --passive")
        if args.refresh_health_cache and not args.passive:
            raise SystemExit("--refresh-health-cache requires --passive")
        if args.report_file is not None and not args.screen:
            raise SystemExit("--report-file requires --screen")
        from verdict.identify import cmd_identify

        cmd_identify(
            save_report=args.save_report,
            output_json=args.output_json,
            all_excluded=args.all_excluded,
            refresh_health_cache=args.refresh_health_cache,
            screen=args.screen,
            allow_live_probe=args.allow_live_probe,
            max_per_provider=args.max_per_provider,
            max_routes=args.max_routes,
            providers=args.providers,
            capacities=args.capacities,
            max_capability_tier=args.max_capability_tier,
            min_context_tokens=args.min_context_tokens,
            require_tools=args.require_tools,
            max_per_pool=args.max_per_pool,
            community_roster=args.community_roster,
            assume_unmetered_connections=args.assume_unmetered_connections,
            provider_pause_seconds=args.provider_pause_seconds,
            max_wall_seconds=(
                args.max_wall_seconds if args.max_wall_seconds is not None else 600.0
            ),
            report_file=args.report_file,
        )
    elif args.command == "closeout":
        from verdict.closeout.cli import main as closeout_main

        raise SystemExit(closeout_main(args))
    elif args.command == "self-build-proof":
        from verdict.commands.self_build_proof import main as self_build_proof_main

        raise SystemExit(self_build_proof_main(args))
    elif args.command == "census":
        from verdict.census_passports import cmd_census

        cmd_census(
            max_candidates=args.max_candidates,
            max_tokens=args.max_tokens,
            max_per_provider=args.max_per_provider,
            passport_store_path=args.passport_store_path,
            health_cache_path=args.health_cache_path,
            output_json=args.output_json,
            install=args.install,
            dry_run=args.dry_run,
            tool_probe_interval_s=getattr(args, "tool_probe_interval_s", None),
            context_probe_max_per_tick=getattr(args, "context_probe_max_per_tick", 1),
        )
    elif args.command == "uninstall":
        legacy.cmd_uninstall(purge_data=getattr(args, "purge_data", False))
    elif args.command == "check":
        legacy.cmd_check()
    elif args.command == "compat":
        legacy.cmd_compat(
            getattr(args, "compat_command", None),
            getattr(args, "declared", None),
            getattr(args, "json", False),
        )
    elif args.command == "memory":
        legacy.cmd_memory(args)
    elif args.command == "mcp":
        legacy.cmd_mcp(args)
    elif args.command == "hook":
        legacy.cmd_hook(args)
    elif args.command == "run":
        if args.task in {"cancel", "retry"} and args.control_run_id is not None:
            from verdict.actions import run_action

            action = "run.cancel" if args.task == "cancel" else "run.retry-node"
            if action == "run.retry-node" and not args.control_node_id:
                parser.error("verdict run retry requires a node id")
            if action == "run.cancel" and args.control_node_id:
                parser.error("verdict run cancel accepts only a run id")
            result = run_action(
                action,
                {
                    "run_id": args.control_run_id,
                    "runs_dir": args.runs_dir,
                    "node_id": args.control_node_id if action == "run.retry-node" else None,
                    "requested_by": "cli",
                },
            )
            if result.ok:
                request = result.data["request"]
                print(f"{action} queued for {args.control_run_id} (request {request['id']})")
            else:
                print(f"{action} refused: {result.data.get('reason', 'unknown')}", file=sys.stderr)
            raise SystemExit(result.exit_code)
        if args.control_run_id is not None:
            parser.error("verdict run <task> takes one task; use run cancel/retry for controls")
        legacy.cmd_run(args.task, args.criticality, args.terse)
    elif args.command == "plan":
        legacy.cmd_plan(output_json=args.json)
    elif args.command == "choose":
        legacy.cmd_choose(
            task_class=args.task_class,
            requires=args.requires,
            model=args.model,
            candidates_json=args.candidates_json,
            output_json=args.json,
            capacity=args.capacity,
            no_confirm=args.no_confirm,
            task=args.task,
        )
    elif args.command == "models":
        legacy.cmd_models(
            output_json=args.json,
            provider=getattr(args, "provider", None),
            search=getattr(args, "search", None),
            capability=getattr(args, "capability", None),
            limit=getattr(args, "limit", 0),
            show_all=getattr(args, "show_all", False),
            inventory=getattr(args, "inventory", False),
        )
    elif args.command == "inspect":
        legacy.cmd_inspect(args.model_id, output_json=args.json)
    elif args.command == "config":
        if getattr(args, "config_action", None) == "show":
            legacy.cmd_config_show(output_json=bool(getattr(args, "json", False)))
        else:
            raise SystemExit(f"unknown config action: {getattr(args, 'config_action', None)!r}")
    elif args.command == "receipt":
        legacy.cmd_receipt(
            args.receipt_action,
            receipt_id=getattr(args, "receipt_id", None),
            attempt_id=getattr(args, "attempt_id", None),
            scope=getattr(args, "scope", None),
            db_path=getattr(args, "db_path", None),
            output_json=bool(getattr(args, "json", False)),
        )
    elif args.command == "replay":
        legacy.cmd_replay(args.session_id, output_json=args.json)
    elif args.command == "simulate":
        legacy.cmd_simulate(
            args.task, args.criticality, model_override=args.model_override, output_json=args.json
        )
    elif args.command == "failover-proof":
        legacy.cmd_failover_proof(memory_path=args.memory_path, output_json=args.json)
    elif args.command == "metadata":
        if args.metadata_command == "install-service":
            from verdict.actions.registry import run_action

            result = run_action(
                "metadata.install-service", {"dry_run": args.dry_run, "uninstall": args.uninstall}
            )
            print(json.dumps(result.data, indent=2))
            if not result.ok:
                raise SystemExit(result.exit_code)
        elif args.metadata_command == "arena-coverage":
            legacy.cmd_arena_coverage(
                store_path=getattr(args, "store_path", None),
                snapshot_path=getattr(args, "snapshot_path", None),
                output_json=getattr(args, "json", False),
            )
        else:
            legacy.cmd_metadata(args)
    elif args.command == "outcome":
        if args.outcome_command == "record":
            legacy.cmd_outcome_record(
                task_kind=args.task_kind,
                harness=args.harness,
                model=args.model,
                outcome=args.outcome,
                failure_class=args.failure_class,
                source=args.source,
                effort=args.effort,
                duration_s=args.duration_s,
                tokens_in=args.tokens_in,
                tokens_out=args.tokens_out,
                cost_usd=args.cost_usd,
                story_id=args.story_id,
                store_dir=args.store_dir,
                output_json=args.json,
            )
        elif args.outcome_command == "import":
            legacy.cmd_outcome_import(
                jsonl_path=args.jsonl_path,
                source=args.source,
                store_dir=args.store_dir,
                output_json=args.json,
            )
        else:
            raise SystemExit(f"unknown outcome command: {args.outcome_command}")
    elif args.command == "cost-report":
        legacy.cmd_cost_report()
    elif args.command == "resume":
        legacy.cmd_resume(
            args.story,
            with_harness=getattr(args, "with_harness", None),
            output_json=args.json,
            repo=Path(args.repo),
            create_if_missing=bool(getattr(args, "create", False)),
        )
    elif args.command == "pr-watch":
        _cmd_pr_watch(parser, args)
    elif args.command == "deliver":
        _cmd_deliver(args)
    elif args.command == "story":
        if args.story_command == "watch":
            if args.number <= 0:
                parser.error("issue must be positive")
            from verdict.story_watch import watch_story

            raise SystemExit(watch_story(args.number, no_motion=args.no_motion))
        from verdict.actions.registry import run_action

        if args.story_command == "run":
            action, payload = "story-run", {"number": args.number}
            if getattr(args, "capacity", ""):
                payload["capacity"] = args.capacity
        elif args.story_command == "clear-block":
            action, payload = "story-clear-block", {"number": args.number, "reason": args.reason}
            if args.replan:
                payload["replan"] = True
        else:
            raise SystemExit(f"unknown story command: {args.story_command}")
        result = run_action(action, payload)
        if getattr(args, "json", False):
            print(json.dumps(result.data, sort_keys=True))
        else:
            state = result.data.get("state") or result.data.get("status")
            print(f"story: {state}")
            for reason in result.data.get("reasons", []):
                print(f"- {reason}")
            if result.data.get("detail"):
                print(f"detail: {result.data['detail']}")
        raise SystemExit(result.exit_code)
    elif args.command == "build-issue":
        from verdict.actions.registry import run_action

        result = run_action("build-issue", {"number": args.number})
        if getattr(args, "json", False):
            print(json.dumps(result.data, indent=2, sort_keys=True))
        else:
            status = result.data.get("status", "failed")
            reasons = result.data.get("reasons", [])
            failure = result.data.get("failure") or {}
            if failure.get("code"):
                reasons = [failure["code"]]
            print(f"status: {status}")
            explanations = {
                "invalid_request": "issue number must be a positive 32-bit integer",
                "issue_not_found": "GitHub has no issue with this number",
                "not_an_issue": "this number is a pull request, not an issue",
                "operator_not_authorised": "the authenticated GitHub user lacks write permission",
                "not_operator_authored": "the issue was not authored by the authenticated user",
                "body_edited_by_other": "the issue body has a non-operator or unattributed edit",
                "issue_closed": "the issue is closed",
                "missing_story_label": "the issue lacks the type/story label",
                "label_applied_by_other": "the type/story label was applied by someone else",
                "operator_only": "the issue is reserved for operator-only work",
                "epic_issue": "epics must be split into smaller stories",
                "needs_splitting": "the issue is too large and must be split",
                "unsafe_markup": "a kept section contains unsafe HTML markup",
                "markup_ambiguous": "the issue markup could not be classified safely",
                "section_ambiguous": "Goal or Acceptance check appears more than once",
                "goal_missing": "the issue has no usable Goal section",
                "acceptance_missing": "the issue has no usable Acceptance check section",
                "section_too_large": "a kept section exceeds the 16,384-character limit",
                "dependency_open": "a dependency is still open",
                "dependency_not_completed": "a dependency closed without completion",
                "dependency_unverifiable": "one or more dependencies could not be verified",
                "repository_unknown": "the current checkout has no resolvable GitHub origin",
                "gh_missing": "GitHub CLI (gh) is not installed",
                "gh_unauthenticated": "GitHub CLI is not authenticated",
                "github_unreachable": "GitHub could not be reached",
                "github_response_invalid": "GitHub returned an invalid response",
                "github_response_incomplete": "GitHub returned an incomplete page",
                "issue_changed_during_read": "issue facts changed between staged reads",
                "superseded_by_newer_run": "a newer intake run superseded this one",
                "unexpected_exception": "intake stopped after an unexpected internal error",
                "record_write_failed": "the local decision record could not be committed",
                "lock_unavailable": "the issue intake record is locked; retry",
            }
            for reason in reasons:
                print(f"- {reason}: {explanations.get(reason, 'intake rule not satisfied')}")
            record = result.data.get("record_path")
            print(f"record: {record}" if record else "record: not written")
            if status == "accepted":
                print("stopped here: next stage (spec drafting) is not installed")
            elif status == "refused":
                print("stopped here: intake refusal; no downstream stage was started")
            else:
                print("stopped here: intake could not establish a complete decision")
        if not result.ok:
            raise SystemExit(result.exit_code)
    elif args.command == "admission":
        _cmd_admission(parser, args)
    elif args.command == "discovery":
        if args.discovery_command == "funnel":
            import json as _json

            from verdict.discovery_funnel import render_plain, run_funnel

            funnel = run_funnel()
            if getattr(args, "output_json", False):
                print(_json.dumps(funnel, indent=2, sort_keys=True))
            else:
                print(render_plain(funnel))
        elif args.discovery_command == "refresh":
            import json as _json

            from verdict.discovery.refresh import render_refresh_plain, run_refresh_action

            refresh_result = run_refresh_action(
                dry_run=getattr(args, "dry_run", False),
                force=getattr(args, "force", False),
                context_tokens=getattr(args, "context_tokens", 18000),
                wall_budget_s=getattr(args, "wall_budget_s", 300.0),
                free_only=getattr(args, "free_only", False),
            )
            if getattr(args, "output_json", False):
                print(_json.dumps(refresh_result, indent=2))
            else:
                print(render_refresh_plain(refresh_result))
        elif args.discovery_command == "connections":
            import json as _json

            from verdict.actions.registry import run_action
            from verdict.discovery.connections import render_connections_plain

            result = run_action("discovery.connections")
            if getattr(args, "output_json", False):
                print(_json.dumps(result.data, indent=2))
            else:
                print(render_connections_plain(result.data))
            if result.exit_code:
                raise SystemExit(result.exit_code)
        else:
            parser.print_help()
    elif args.command == "openspec":
        # OpenSpec lifecycle commands use func-based dispatch
        if hasattr(args, "func"):
            args.func(args)
        else:
            parser.print_help()
    elif args.command is None:
        from verdict.home import run_home

        skip = bool(getattr(args, "skip_setup", False)) or os.getenv("VERDICT_SKIP_SETUP") == "1"
        if not legacy._stdout_is_tty():
            # Non-TTY (pipes, scripts, CI) keeps the help contract; first-run
            # setup and doctor routing only apply to an interactive terminal.
            parser.print_help()
        else:
            raise SystemExit(run_home(skip_setup=skip))
    else:
        parser.print_help()
