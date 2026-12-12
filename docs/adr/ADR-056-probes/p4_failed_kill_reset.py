#!/usr/bin/env python3
"""P4-5: for a failed/resources unit (no cgroup): does `kill`, `stop`, `reset-failed` each work; what remains. And ordering: kill+stop+reset-failed on populated failed/timeout unit."""

import secrets
import signal
import subprocess
import time


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


def show(unit):
    r = sh(
        "systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "Result"
    ).stdout
    return " ".join(r.split())


# find a failed/resources unit
for i in range(300):
    U = f"vr4k-{secrets.token_hex(4)}.scope"
    p = subprocess.Popen(
        ["systemd-run", "--user", "--scope", "--quiet", f"--unit={U}", "--", "sleep", "20"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep((i % 8) * 0.001)
    p.send_signal(signal.SIGKILL)
    p.wait()
    time.sleep(0.15)
    if "failed" in show(U):
        break
else:
    print("no failed unit produced")
    raise SystemExit
print("failed/resources unit:", show(U))
r = sh("systemctl", "--user", "kill", "--kill-who=all", "--signal=SIGKILL", U)
print("kill rc", r.returncode, r.stderr.strip()[:70], "->", show(U))
r = sh("systemctl", "--user", "stop", U)
print("stop rc", r.returncode, "->", show(U))
r = sh("systemctl", "--user", "reset-failed", U)
print("reset-failed rc", r.returncode, "->", show(U))
