#!/bin/bash
# P4-6: is --kill-who=all the default for `systemctl --user kill` (so the option can be omitted; 249 spells it --kill-who, 259 --kill-whom)?
U=vr4d-$RANDOM.scope
systemd-run --user --scope --quiet --unit=$U -- sh -c '(setsid sleep 20 &) ; sleep 20 & wait' & sleep 0.6
systemctl --user kill --signal=SIGKILL $U; echo "kill (no --kill-who) rc=$?"; sleep 0.5
systemctl --user show $U -p LoadState -p ActiveState | tr '\n' ' '; echo; pgrep -x sleep | wc -l; wait
