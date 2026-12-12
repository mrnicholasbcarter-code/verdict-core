#!/usr/bin/env python3
"""P4-4: ControlGroup property and GC of a failed/timeout scope with live pids; does `kill --kill-who=all` + `stop` still end it; GC of inactive/success while cgroup populated."""

import secrets
import subprocess
import time


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


def show(unit):
    r = sh(
        "systemctl",
        "--user",
        "show",
        unit,
        "-p",
        "LoadState",
        "-p",
        "ActiveState",
        "-p",
        "Result",
        "-p",
        "ControlGroup",
    ).stdout
    return dict(x.split("=", 1) for x in r.splitlines() if "=" in x)


U = f"vr4g-{secrets.token_hex(5)}.scope"
p = subprocess.Popen(
    [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        f"--unit={U}",
        "--property=TimeoutStopSec=1",
        "--property=SendSIGKILL=no",
        "--",
        "sh",
        "-c",
        "trap '' TERM; sleep 60 & wait",
    ]
)
for _ in range(200):
    if show(U).get("ControlGroup"):
        break
    time.sleep(0.01)
cg = show(U)["ControlGroup"]
sh("systemctl", "--user", "stop", "--no-block", U)
for _ in range(40):
    s = show(U)
    if s["ActiveState"] == "failed":
        break
    time.sleep(0.2)
print("failed/timeout with live pids:", s)
sh("systemctl", "--user", "reset-failed", U)
time.sleep(2.5)
print("2.5s after reset-failed (inactive, populated):", show(U))
r = sh("systemctl", "--user", "kill", "--kill-who=all", "--signal=SIGKILL", U)
print("kill rc", r.returncode, r.stderr.strip()[:80])
time.sleep(0.5)
print("after kill:", show(U))
sh("systemctl", "--user", "stop", U)
print("after stop:", show(U))
p.wait()
