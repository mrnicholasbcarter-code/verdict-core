#!/usr/bin/env bash
# Workspace setup. Runs in every workspace (container or local), so it only
# installs into the checkout: no hooks, services or writes to ~/.verdict.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
uv sync --frozen --extra dev --extra server --extra dashboard
npm ci --workspaces --no-audit --no-fund
