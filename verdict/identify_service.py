"""Passive identify maintenance and explicitly bounded six-hourly screening units."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verdict.metadata_service import _run_show, _show
from verdict.paths import verdict_home
from verdict.prove_at_rest_service import (
    _escape_path,
    _quote,
    _systemctl,
    plan_units,
    save_rollback,
)

SERVICE = "verdict-identify.service"
TIMER = "verdict-identify.timer"
SCREEN_SERVICE = "verdict-identify-screen.service"
SCREEN_TIMER = "verdict-identify-screen.timer"
# 2026-11-17 operator objective: cover the stale route inventory.
PASSIVE_INTERVAL_SECONDS = 3 * 60 * 60
# Twenty past, not on the hour: the hourly acceptance run starts on the hour and a
# screen holding verified-refresh.lock made its route and choose checks report lease_held.
SCREEN_CALENDAR = "*-*-* 00/6:20:00"
# Cover the whole live inventory, not a small slice, so a route's 6h passport is
# refreshed before it lapses. The wall budget bounds a run; unprobed routes fall
# to the next run as skipped_deadline, and least-recently-probed ordering makes
# successive runs advance instead of replaying the same head (ADR-055).
SCREEN_MAX_PER_PROVIDER = 512
SCREEN_MAX_ROUTES = 4096
SCREEN_PROVIDER_PAUSE_SECONDS = 12
SCREEN_MAX_WALL_SECONDS = 3000
SCREEN_CAPACITY = "free,subscription"


def latest_report_path() -> Path:
    return verdict_home() / "identify-latest.json"


def save_report(report: dict[str, Any]) -> None:
    """Opt-in local snapshot; ordinary passive identify still never writes."""
    path = latest_report_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, prefix=".identify-", delete=False
    ) as pending:
        temporary = Path(pending.name)
        try:
            os.fchmod(pending.fileno(), 0o600)
            json.dump(report, pending, sort_keys=True, allow_nan=False)
            pending.flush()
            os.fsync(pending.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _pool_summary(report: dict[str, Any]) -> str:
    if "task_pools" not in report or "supply" not in report:
        return ""
    try:
        pool = report["task_pools"]["implementation"]
        supply = report["supply"]
        eligible, fallback = pool["eligible_count"], pool["fallback_count"]
        free = pool["eligible_by_capacity"]["free"]
        complete, unknowns = supply["complete"], supply["unknowns"]
        if not all(isinstance(n, int) for n in (eligible, fallback, free)):
            raise TypeError("pool counts are not integers")
        if not isinstance(complete, bool) or not isinstance(unknowns, list):
            raise TypeError("supply completeness is malformed")
    except (KeyError, TypeError):
        return "; task pools unreadable"
    return (
        f"; implementation pool eligible {eligible} (free {free}), fallback {fallback}"
        f"; supply complete {str(complete).lower()}, {len(unknowns)} unknowns"
    )


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def last_health_refresh(*, now: datetime) -> str:
    """Age of the saved passive report's health refresh, or ``never``."""
    try:
        refresh = json.loads(latest_report_path().read_text())["health_refresh"]
        return f"{int((now - _parse_time(refresh['refreshed_at'])).total_seconds())}s ago"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "never"


def report_row(*, now: datetime | None = None) -> dict[str, str]:
    path = latest_report_path()
    checked_at = now or datetime.now(timezone.utc)
    detail = ""
    try:
        report = json.loads(path.read_text())
        if not isinstance(report, dict):
            raise ValueError("report is not an object")
        fetched = _parse_time(report["fetched_at"])
        age = (checked_at - fetched).total_seconds()
        if age < 0 or age >= 2 * PASSIVE_INTERVAL_SECONDS:
            detail = f"{path} is stale or future-dated (age {int(age)}s)"
        elif report.get("source_errors") != []:
            detail = f"{path} has source errors or unknown source status"
        elif report.get("mode") != "passive" or report.get("model_calls") != 0:
            detail = f"{path} is not a zero-call passive report"
        elif not isinstance(refresh := report.get("health_refresh"), dict):
            detail = (
                f"{path}: passive report does not refresh the health cache; "
                "repair: verdict identify install-service"
            )
        elif refresh.get("source_errors") != []:
            detail = f"{path}: health refresh has source errors or unknown source status"
        elif refresh.get("model_calls") != 0 or refresh.get("gateway_writes") != 0:
            detail = f"{path}: health refresh is not zero-call and zero-write"
        else:
            newest = refresh.get("newest_observed_at")
            evidence = (
                f"newest evidence age {int((checked_at - _parse_time(newest)).total_seconds())}s"
                if newest
                else "no evidence in the usable window"
            )
            return {
                "label": "Identify passive report",
                "status": "ok",
                "detail": f"{path} age {int(age)}s; source errors none; model calls 0; "
                f"health refresh recorded {int(refresh.get('recorded', 0))}, {evidence}"
                + _pool_summary(report),
            }
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        detail = f"{path} missing or unreadable; wait for {SERVICE}"
    return {"label": "Identify passive report", "status": "failed", "detail": detail}


def timer_state(unit: str = TIMER) -> dict[str, Any]:
    """State plus last attempt/result and next scheduled run for doctor."""
    values = _show(unit, _run_show)
    service = _show(SCREEN_SERVICE if unit == SCREEN_TIMER else SERVICE, _run_show)
    active = values.get("ActiveState", "inactive")
    result = service.get("Result", "unknown")
    if values.get("LoadState") != "loaded":
        state = "missing"
    elif active == "failed" or service.get("ActiveState") == "failed":
        state = "failed"
    else:
        state = "active" if active == "active" else "inactive"
    return {
        "state": state,
        "installed": state != "missing",
        "active": state == "active",
        "last_trigger": values.get("LastTriggerUSec") or "unknown",
        "last_completion": service.get("ExecMainExitTimestamp") or "unknown",
        "result": result,
        # Monotonic timestamps are relative to boot, not calendar dates.
        "next_run": (
            values["NextElapseUSecRealtime"]
            if values.get("NextElapseUSecRealtime") not in (None, "", "n/a", "0")
            else "unknown"
        ),
    }


def manage_service(
    *,
    unit_dir: Path | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
    run: Callable[[list[str]], None] = _systemctl,
) -> dict[str, Any]:
    """Install only identify units. Never activate the retired qualification loops."""
    directory = (
        unit_dir
        or Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        / "systemd"
        / "user"
    )
    prefix = f"{_quote(str(Path(sys.executable).absolute()))} -m verdict identify"
    common = (
        "[Service]\nType=oneshot\nUMask=0077\n"
        f"WorkingDirectory={_escape_path(str(Path(__file__).resolve().parent.parent))}\n"
    )
    files = {
        SERVICE: "[Unit]\nDescription=Verdict passive identification\nAfter=network-online.target\n"
        + common
        + f"ExecStart={prefix} --passive --json --save-report --refresh-health-cache\nTimeoutStartSec=2min\n",
        SCREEN_SERVICE: "[Unit]\nDescription=Verdict bounded missing-proof screening\nAfter=network-online.target\n"
        + common
        + f"ExecStart={prefix} --screen --allow-live-probe --capacity {SCREEN_CAPACITY} --max-per-provider {SCREEN_MAX_PER_PROVIDER} --max-routes {SCREEN_MAX_ROUTES} --provider-pause-seconds {SCREEN_PROVIDER_PAUSE_SECONDS} --max-wall-seconds {SCREEN_MAX_WALL_SECONDS} --report-file %h/.verdict/screen-report.json --json\nTimeoutStartSec=55min\n",
        TIMER: "[Unit]\nDescription=Verdict passive identification timer\n[Timer]\nOnBootSec=2min\n"
        + f"OnUnitActiveSec={PASSIVE_INTERVAL_SECONDS}\nUnit={SERVICE}\n[Install]\nWantedBy=timers.target\n",
        SCREEN_TIMER: "[Unit]\nDescription=Verdict six-hourly bounded screening timer\n[Timer]\n"
        + f"OnCalendar={SCREEN_CALENDAR}\nPersistent=true\nUnit={SCREEN_SERVICE}\n[Install]\nWantedBy=timers.target\n",
    }
    plan = plan_units(directory, files, uninstall=uninstall)
    changed = any(step in {"create", "replace", "remove"} for step in plan.values())
    commands = (
        (
            [
                [
                    "systemctl",
                    "--user",
                    "disable",
                    "--now",
                    TIMER,
                    SCREEN_TIMER,
                    SERVICE,
                    SCREEN_SERVICE,
                ]
            ]
            if changed
            else []
        )
        if uninstall
        else [["systemctl", "--user", "enable", "--now", TIMER, SCREEN_TIMER]]
    )
    rollback = None
    if not dry_run:
        rollback = save_rollback(directory, plan)
        if uninstall:
            for args in commands:
                run(args)
            for name in files:
                (directory / name).unlink(missing_ok=True)
        else:
            directory.mkdir(parents=True, exist_ok=True)
            for name, body in files.items():
                if plan[name] != "keep":
                    (directory / name).write_text(body)
        if changed:
            run(["systemctl", "--user", "daemon-reload"])
        if not uninstall:
            for args in commands:
                run(args)
    return {
        "unit_dir": str(directory),
        "files": {} if uninstall else files,
        "plan": plan,
        "changed": changed,
        "dry_run": dry_run,
        "uninstall": uninstall,
        "commands": commands,
        "rollback": rollback,
    }
