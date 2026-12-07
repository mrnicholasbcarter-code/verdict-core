#!/bin/bash
# P4-2: failure modes of the PRODUCTION argv (env -u wrapper, --property flags, RuntimeMaxSec etc.), M2 + L1(P3-3)
U() { echo "vr4-$1-$RANDOM.scope"; }
ARGV() { echo systemd-run --user --scope --quiet --unit=$1 --property=RuntimeMaxSec=60 --property=TimeoutStopSec=5 --property=KillSignal=SIGKILL -- /usr/bin/env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS -u INVOCATION_ID --; }
echo "== A: preflight (true), healthy"; $(ARGV $(U a)) /usr/bin/true; echo "rc=$?"
echo "== B: XDG_RUNTIME_DIR unset (env -i PATH only)"; env -i PATH=$PATH $(ARGV $(U b)) /usr/bin/true; echo "rc=$?"
echo "== C: XDG_RUNTIME_DIR set but no bus socket (/nonexistent)"; env -i PATH=$PATH XDG_RUNTIME_DIR=/nonexistent $(ARGV $(U c)) /usr/bin/true; echo "rc=$?"
echo "== D: bogus DBUS_SESSION_BUS_ADDRESS"; env -i PATH=$PATH XDG_RUNTIME_DIR=/run/user/$(id -u) DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent $(ARGV $(U d)) /usr/bin/true; echo "rc=$?"
echo "== E: duplicate unit name, production argv, agent=sh -c 'echo RAN'"; N=$(U e); sleep 4 & $(ARGV $N) /bin/sleep 4 & sleep 0.6; $(ARGV $N) /bin/sh -c 'echo AGENT-RAN'; echo "rc=$?"; wait
echo "== F: missing executable, production argv"; $(ARGV $(U f)) /nonexistent/agent; echo "rc=$?"
echo "== G: agent exits 1 itself"; $(ARGV $(U g)) /bin/sh -c 'exit 1'; echo "rc=$?"
echo "== H: agent exits 127 itself"; $(ARGV $(U h)) /bin/sh -c 'exit 127'; echo "rc=$?"
echo "== I: env -u of a variable the agent environment lacks, missing exe: message source"; $(ARGV $(U i)) /nonexistent 2>&1 | head -2
