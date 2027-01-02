# Per-workspace environment: local Docker over SSH

Each Orca workspace gets its own container on this machine (recipe `local-docker`
in `orca.yaml`). Nothing is billed. Needs Docker, `gh` signed in, and `python3`.

## One-time setup

```bash
scripts/orca-vm/build-base.sh      # tools: Node 22, uv, gh, Claude Code, sshd
scripts/orca-vm/auth.sh start      # then run the printed login command
scripts/orca-vm/auth.sh commit     # saves verdict-orca-auth:latest
```

## Check

```bash
orca vm recipe doctor local-docker --repo-path . --json              # static
orca vm recipe doctor local-docker --repo-path . --provision --json  # create and destroy
orca vm env doctor --run-setup --json                                # inside a workspace
```

## What to know

- `verdict-orca-auth:latest` contains your Claude login. Never push or share it.
  Every container starts from the same login; if Claude asks you to sign in
  again, repeat the two `auth.sh` steps.
- The GitHub token comes from `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token` and
  is held in memory (tmpfs) inside the container. Agents there can use it with
  all of its scopes; export a fine-grained `GH_TOKEN` to narrow that.
- The desktop SSH key is generated in `scripts/orca-vm/.ssh/` (ignored by Git).
- Suspend, resume and destroy act only on the container named for the workspace
  and labelled with its instance id. Remove an unlabelled one by hand.
- The scripts tag their `~/.ssh/known_hosts` lines `verdict-orca:<container>`
  and leave other lines alone.
- The container clones `main` from GitHub, so unpushed local work is not there.
- Verdict services, the OmniRoute gateway and the `vgate` push hook are not in
  the container. Run live proof and `vgate` on the host.
