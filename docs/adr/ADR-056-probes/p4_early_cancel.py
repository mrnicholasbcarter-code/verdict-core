#!/usr/bin/env python3
"""P4-3: launcher SIGKILLed d ms after spawn (production-like argv + properties). End state per delay bucket. (L1)"""

import collections
import secrets
import signal
import subprocess
import sys
import time


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
tag = secrets.token_hex(3)
props = [
    "--property=RuntimeMaxSec=60",
    "--property=TimeoutStopSec=5",
    "--property=KillSignal=SIGKILL",
]
rows = []
for i in range(N):
    U = f"vr4e-{tag}-{i}.scope"
    d = (i % 25) * 0.002 if len(sys.argv) < 3 else (i % 12) * 0.001
    p = subprocess.Popen(
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            f"--unit={U}",
            *props,
            "--",
            "/usr/bin/env",
            "-u",
            "XDG_RUNTIME_DIR",
            "-u",
            "DBUS_SESSION_BUS_ADDRESS",
            "-u",
            "INVOCATION_ID",
            "--",
            "sleep",
            "25",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(d)
    p.send_signal(signal.SIGKILL)
    p.wait()
    rows.append((U, d))
time.sleep(0.8)
tot = collections.Counter()
byb = collections.defaultdict(collections.Counter)
for U, d in rows:
    r = sh(
        "systemctl",
        "--user",
        "show",
        U,
        "-p",
        "LoadState",
        "-p",
        "ActiveState",
        "-p",
        "Result",
        "-p",
        "ControlGroup",
    ).stdout
    st = dict(x.split("=", 1) for x in r.splitlines() if "=" in x)
    if st["LoadState"] == "not-found":
        k = "not-found"
    else:
        cg = st.get("ControlGroup", "")
        if not cg:
            pop = "no-cgroup"
        else:
            try:
                with open(f"/sys/fs/cgroup{cg}/cgroup.procs") as fh:
                    n = len(fh.read().split())
                pop = f"procs={n}"
            except OSError:
                pop = "cgroup-gone"
        k = f"{st['ActiveState']}/{st['Result']}/{pop}"
    tot[k] += 1
    byb[int(d * 1000) // 16][k] += 1
print("runs", N)
[print(f"  {v:4d} {k}") for k, v in sorted(tot.items(), key=lambda x: -x[1])]
for b in sorted(byb):
    print(f"  delay {b * 16:2d}-{b * 16 + 15}ms:", dict(byb[b]))
# cleanup: kill + stop + reset
for U, _ in rows:
    sh("systemctl", "--user", "kill", "--kill-who=all", "--signal=SIGKILL", U)
    sh("systemctl", "--user", "stop", "--no-block", U)
time.sleep(1.0)
left = [
    U
    for U, _ in rows
    if sh("systemctl", "--user", "show", U, "-p", "LoadState", "--value").stdout.strip()
    != "not-found"
]
for U in left:
    sh("systemctl", "--user", "stop", U)
    sh("systemctl", "--user", "reset-failed", U)
print(
    "left after kill+stop:",
    len(left),
    "| after stop+reset-failed:",
    len(
        [
            U
            for U, _ in rows
            if sh("systemctl", "--user", "show", U, "-p", "LoadState", "--value").stdout.strip()
            != "not-found"
        ]
    ),
)
