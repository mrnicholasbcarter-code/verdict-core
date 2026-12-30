"""Child process that runs one real S06 worker or planner step.

The parent starts this module as the actual worker/planner process so
``worker_crash`` and ``planner_timeout`` can SIGKILL that child. The child
runs either ``VERDICT_S06_STEP_CMD`` (tests) or the production
``DirectGatewayExecutor`` against ``VERDICT_GATEWAY``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path


def main() -> int:
    raw = sys.stdin.read()
    try:
        request = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        print(json.dumps({"ok": False, "error": "invalid child request"}), flush=True)
        return 2
    if not isinstance(request, dict):
        print(json.dumps({"ok": False, "error": "invalid child request"}), flush=True)
        return 2

    step_cmd = os.environ.get("VERDICT_S06_STEP_CMD", "").strip()
    if step_cmd:
        completed = subprocess.run(shlex.split(step_cmd), check=False)
        payload = {
            "ok": completed.returncode == 0,
            "error": "" if completed.returncode == 0 else f"step exit {completed.returncode}",
            "model": str(request.get("route_id") or ""),
        }
        print(json.dumps(payload), flush=True)
        return 0 if completed.returncode == 0 else 1

    prompt = str(request.get("prompt") or "")
    route_id = str(request.get("route_id") or "")
    cwd = Path(str(request.get("cwd") or "."))
    timeout_seconds = float(request.get("timeout_seconds") or 30)
    gateway = os.environ.get("VERDICT_GATEWAY", "http://127.0.0.1:20128")

    async def _run() -> dict[str, object]:
        from verdict.credentials_store import resolve_api_key
        from verdict.orchestration.executors import DirectGatewayExecutor

        api_key = resolve_api_key() or ""
        executor = DirectGatewayExecutor(base_url=gateway, api_key=api_key)
        terminal = await executor.run(
            prompt, route_id=route_id, cwd=cwd, timeout_seconds=timeout_seconds
        )
        return {
            "ok": terminal.ok,
            "error": terminal.error,
            "model": terminal.model,
            "output": terminal.output,
        }

    try:
        payload = asyncio.run(_run())
    except Exception as exc:  # child must report failure, never hang the parent silently
        payload = {"ok": False, "error": str(exc)[:240], "model": route_id}
        print(json.dumps(payload), flush=True)
        return 1
    print(json.dumps(payload), flush=True)
    return 0 if payload.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
