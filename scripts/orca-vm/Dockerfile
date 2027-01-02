# Base image for the local-docker Orca recipe. Holds no credentials.
FROM ghcr.io/astral-sh/uv:0.13 AS uv

FROM node:22-bookworm
RUN install -d -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh openssh-server ripgrep \
 && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_* \
 && npm install -g @anthropic-ai/claude-code \
 && userdel -r node \
 && useradd -m -u 1000 -s /bin/bash orca \
 && usermod -p '*' orca \
 && install -d -o orca -g orca /home/orca/.config /home/orca/.config/gh \
 && printf '%s\n' 'PasswordAuthentication no' 'PermitRootLogin no' 'AllowUsers orca' \
      > /etc/ssh/sshd_config.d/orca.conf
COPY --from=uv /uv /uvx /usr/local/bin/
COPY --chmod=755 entrypoint.sh /usr/local/bin/orca-entrypoint

# Warm the uv and npm caches so per-workspace setup is quick.
USER orca
ARG REPO_URL
RUN git clone --depth 1 "$REPO_URL" /tmp/warm \
 && cd /tmp/warm \
 && uv sync --frozen --extra dev --extra server --extra dashboard \
 && npm ci --workspaces --no-audit --no-fund \
 && rm -rf /tmp/warm
USER root
EXPOSE 22
ENTRYPOINT ["/usr/local/bin/orca-entrypoint"]
