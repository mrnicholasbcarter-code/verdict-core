#!/usr/bin/env python3
"""P4-1: does `reset-failed` turn a populated failed scope into inactive/success?  (H1)
Scope with a SIGTERM-ignoring tree, RuntimeMaxSec=2, TimeoutStopSec=1, default KillSignal.
A helper unkillable by timeout is emulated by ... none: we let systemd give up by using
TimeoutStopSec=1 and a process that re-forks nothing; so use 'stop' on a scope whose
leader ignores SIGTERM AND with SendSIGKILL=no (systemd never sends SIGKILL => stop times out with live pids)."""

import contextlib
import os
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


def procs(cg):
    try:
        return open(f"/sys/fs/cgroup{cg}/cgroup.procs").read().split()
    except OSError:
        return None


U = f"vr4-{secrets.token_hex(5)}.scope"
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
        "trap '' TERM; sleep 60 & sleep 60 & wait",
    ]
)
for _ in range(200):
    s = show(U)
    if s.get("ControlGroup"):
        break
    time.sleep(0.01)
cg = s["ControlGroup"]
time.sleep(0.3)
print("start     ", show(U), "pids", procs(cg))
sh("systemctl", "--user", "stop", "--no-block", U)
time.sleep(0.2)
pass
for _ in range(40):
    s = show(U)
    if s["ActiveState"] == "failed":
        break
    time.sleep(0.2)
print("after stop", {k: s[k] for k in ("LoadState", "ActiveState", "Result")}, "pids", procs(cg))
r = sh("systemctl", "--user", "reset-failed", U)
print("reset-failed rc", r.returncode)
for _ in range(2):
    s = show(U)
    print(
        "after reset", {k: s[k] for k in ("LoadState", "ActiveState", "Result")}, "pids", procs(cg)
    )
    time.sleep(0.3)
# cleanup: kill procs by cgroup.procs (our own probe processes), then stop
for pid in procs(cg) or []:
    with contextlib.suppress(OSError):
        os.kill(int(pid), 9)
sh("systemctl", "--user", "stop", U)
p.wait()
print("end       ", show(U).get("LoadState"))
