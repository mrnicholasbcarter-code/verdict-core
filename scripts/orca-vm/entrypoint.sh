#!/bin/sh
# Container start: per-container host keys, authorise the desktop key, run sshd.
set -eu
ssh-keygen -A
install -d -m 700 -o orca -g orca /home/orca/.ssh
printf '%s\n' "${ORCA_SSH_PUBLIC_KEY:?}" > /home/orca/.ssh/authorized_keys
chown orca:orca /home/orca/.ssh/authorized_keys
chmod 600 /home/orca/.ssh/authorized_keys
mkdir -p /run/sshd
exec /usr/sbin/sshd -D -e
