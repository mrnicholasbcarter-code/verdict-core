#!/usr/bin/env python3
"""P5-1: a correct cleanup of a scope whose helper holds memory. After kill + stop and the launcher reaped,
what does `show` read, and for how long, before not-found?  (R4-1)  Usage: p5_slow_exit.py [MiB] [runs]"""

import secrets
import subprocess
import sys
import time

MIB = int(sys.argv[1]) if len(sys.argv) > 1 else 200
RUNS = int(sys.argv[2]) if len(sys.argv) > 2 else 20
HELPER = (
    "import os,sys,time\n"
    f"b=bytearray({MIB}*1024*1024)\n"
    "for i in range(0,len(b),4096): b[i]=1\n"
    "time.sleep(60)\n"
)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


def show(unit):
    r = sh(
        "systemctl", "--user", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "Result"
    ).stdout
    d = dict(x.split("=", 1) for x in r.splitlines() if "=" in x)
    return f"{d.get('LoadState')}/{d.get('ActiveState')}/{d.get('Result')}"


first = {}
dur = []
for _ in range(RUNS):
    unit = f"vr5-{secrets.token_hex(5)}.scope"
    agent = f"import subprocess,sys;subprocess.Popen([sys.executable,'-c',{HELPER!r}],start_new_session=True);print('ready',flush=True)"
    p = subprocess.Popen(
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            f"--unit={unit}",
            "--property=TimeoutStopSec=10",
            "--property=KillSignal=SIGKILL",
            "--",
            sys.executable,
            "-c",
            agent + ";import time;time.sleep(0.5)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    p.stdout.readline()
    time.sleep(1.0)  # let the helper touch its memory; the agent leader has exited by now
    p.wait()
    t0 = time.monotonic()
    sh("systemctl", "--user", "kill", "--signal=SIGKILL", unit)
    sh("systemctl", "--user", "stop", "--no-block", unit)
    s = show(unit)
    first[s] = first.get(s, 0) + 1
    while "not-found" not in s and time.monotonic() - t0 < 5:
        time.sleep(0.01)
        s = show(unit)
    dur.append((time.monotonic() - t0) * 1000)
print(f"{RUNS} runs, helper {MIB} MiB; first read after kill+stop (launcher already reaped):")
for k, v in sorted(first.items(), key=lambda x: -x[1]):
    print(f"  {v:3d} {k}")
dur.sort()
print(
    f"time to not-found: min {dur[0]:.0f} ms, median {dur[len(dur) // 2]:.0f} ms, max {dur[-1]:.0f} ms"
)
