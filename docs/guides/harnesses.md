# Coding-agent harnesses: point your tools at Verdict

Each supported harness gets an Architect-locked `verdict harness <name>` CLI
that edits its config in place (with a byte-for-byte reversible backup)
instead of hand-editing tool config files. The default target is always
Verdict on **`:8000`**, not OmniRoute on `:20128`.

Topology for supported OpenAI-compatible traffic (not all harness traffic):

```
harness  →  Verdict (:8000)  →  OmniRoute (:20128)
             admit + receipt      execute chosen model
```

Claude Code Messages traffic uses the Verdict origin root (`http://127.0.0.1:8000`,
no `/v1`). Claude Code appends `/v1/messages`. Translation is delegated to the
upstream gateway. The OpenAI-compatible side-path still uses `:8000/v1`.
Direct provider traffic remains outside this relay boundary.

**Clients, not workers.** Every `verdict harness <name>` command on this page
makes a tool a *client* of Verdict's relay: the tool keeps running its own
session and sends its model calls through Verdict. None of them makes the tool
a worker of `verdict orchestrate`. Orchestration workers run on OpenCode by default: each
coding node is a full edit–test–fix loop via `opencode run --standalone --auto` (ADR-053; its
model calls go through `verdict serve` on a signed per-attempt assignment, see
[OpenCode as a worker harness](#opencode-as-a-worker-harness)). Three other executors are selected
by name: `--executor acp`, which is opt-in and drives the worker over the Agent Client Protocol by
launching `opencode acp` (not yet recommended for unattended runs); `--executor direct-gateway`, the previous default (a
one-shot API call per worker, no agent harness); and `--executor prime-headless` (alias `prime`),
the Prime Agent harness, which is supported but not the default; see
[Prime Agent as a worker harness](#prime-agent-as-a-worker-harness). There is no
worker executor for Claude Code, Codex, Cursor or Cline.

See [coding-agent-gate.md](coding-agent-gate.md) for the relay's fail-closed
setup, and [controller-routing.md](controller-routing.md) /
[prime-workflow.md](prime-workflow.md) for the Prime Agent supervisor and
autonomous-workflow contracts (Prime's harness adapter is covered here; its
supervisor/lease contract is not).

## Claude Code

Architect lock: `verdict harness claude discover|enable|disable|status|certify`.

These commands point Claude Code at Verdict for Anthropic Messages and the
OpenAI-compatible side-path, and install a fail-closed SessionStart gate,
without hand-editing `~/.claude/settings.json`.

### Scope (partial certification)

Claude Code's default traffic is Anthropic Messages (`/v1/messages`).
`verdict harness claude enable` sets `env.ANTHROPIC_BASE_URL` to the Verdict
origin root (`http://127.0.0.1:8000`, no `/v1`). Claude Code appends
`/v1/messages` itself. Verdict serves that path and delegates translation to
the upstream gateway. An OmniRoute-looking `:20128` URL is still refused.

This adapter:

1. Sets `env.ANTHROPIC_BASE_URL` → `http://127.0.0.1:8000` (origin root, no `/v1`)
2. Sets `env.OPENAI_BASE_URL` → `http://127.0.0.1:8000/v1`
3. Ensures SessionStart runs `verdict hook claude-gate`
4. Never writes token values. `ANTHROPIC_AUTH_TOKEN` is read from the process
   environment, not written into settings. The same rule applies to
   `LLMGATE_AUTH_TOKEN` and `OPENAI_API_KEY`.

Live enable with secrets is **NEEDS_OWNER**. Certify stays **partial**: the
Messages path is configured, exact model selection is unproven, and this guide
does not claim a live Claude Code session.

### Enable

Start Verdict first (`verdict serve --host 127.0.0.1 --port 8000`), then:

```bash
verdict harness claude enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
```

`enable` will:

1. Health-check Verdict (`/health`, then `/v1/models`) unless `--force`.
2. Copy `~/.claude/settings.json` → `settings.json.verdict.bak` before writing.
3. Upsert `env.ANTHROPIC_BASE_URL` (origin root), `env.OPENAI_BASE_URL`, and
   Verdict harness markers.
4. Append SessionStart `verdict hook claude-gate` when missing.

### Discover / status / certify

```bash
verdict harness claude discover
verdict harness claude status
verdict harness claude certify
```

Status/certify print whether the token env is set (`yes`/`no`) — never the value.
Certify overall level stays **partial**. The Messages note states
gateway-delegated support; that is not a full certification.

### Disable

```bash
verdict harness claude disable
```

Restores the pre-enable backup byte-for-byte.

### Memory hooks

Lifecycle capture, recall and the reversible hook installer are covered in
[Claude Code memory hooks](../harness/claude-memory.md).

## Cline

Architect lock: `verdict harness cline discover|enable|disable|status|certify`.

These commands configure Cline (VS Code extension and/or `cline` npm CLI) for
Verdict as an OpenAI-compatible endpoint. OmniRoute is an optional upstream
behind `verdict serve` — never the harness base URL.

### Integration preference

1. **Verdict-managed** — `~/.cline/verdict-provider.json` + `verdict-openai.env`
2. **Cline CLI** (when `cline` is on `PATH` or `~/.cline/` already exists) —
   upsert OpenAI-compatible base URL into `~/.cline/data/settings/providers.json`
   (never writes API keys)
3. **IDE settings** (when only VS Code / Code-OSS settings are present) —
   reversible `settings.json` keys (`cline.openAiBaseUrl`, `cline.apiProvider`)
   plus documented UI confirmation steps

Discover/status report **not installed** gracefully when the `cline` binary is
missing.

Certification is **partial**: managed files are reversible and CI-safe; live
IDE API-key paste is **NEEDS_OWNER**.

### Enable

```bash
verdict harness cline enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
```

Never prints token values. Export the token env (or paste into Cline's OpenAI
Compatible API key field) yourself.

#### IDE UI steps (when CLI is absent)

1. Open Cline in VS Code → Settings (gear) → API Configuration
2. Set API Provider to **OpenAI Compatible**
3. Set Base URL to `http://127.0.0.1:8000/v1`
4. Paste API key from your token env
5. Save, then send a short test message

### Discover / status / certify

```bash
verdict harness cline discover
verdict harness cline status
verdict harness cline certify
```

### Disable

```bash
verdict harness cline disable
```

Restores backups for any file Verdict mutated (provider JSON, env sidecar,
providers.json, settings.json).

## Codex

Architect lock: `verdict harness codex enable|disable|status`.

These commands switch Codex onto Verdict as an OpenAI-compatible provider
without hand-editing `~/.codex/config.toml`.

### Enable

Start Verdict first (`verdict serve --host 127.0.0.1 --port 8000`), then:

```bash
verdict harness codex enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
```

`enable` will:

1. `GET` health on the Verdict host (`/health`, then `/v1/models`). If both fail,
   it refuses unless you pass `--force`.
2. Copy `~/.codex/config.toml` to `~/.codex/config.toml.verdict.bak` **before**
   writing (stable backup; a later enable does not overwrite it).
3. Write/update `[model_providers.verdict]` with `base_url`, `env_key`,
   `wire_api = "responses"`, and `requires_openai_auth = false`.
4. Set `model_provider = "verdict"`. Other Codex keys are left in place.

The token value is never printed. Codex reads it from the env var named by
`--token-env` (default `LLMGATE_AUTH_TOKEN`).

Enable rewrites the `model_provider` line and the Verdict provider keys.
Untouched keys stay. Comments on those rewritten lines may change; **disable
restores the pre-enable backup byte-for-byte**, including comments.

### Status

```bash
verdict harness codex status
```

Prints the active provider, base URL, and whether the token env is set
(`yes`/`no`). It never prints the token.

### Disable

```bash
verdict harness codex disable
```

Restores `~/.codex/config.toml` from the pre-enable backup. If there is no
backup (Verdict was never enabled through this CLI), the command exits
non-zero with a clear message.

### Remote Verdict over SSH

If Verdict is running on another host, tunnel port 8000 and enable as usual:

```bash
ssh -L 8000:127.0.0.1:8000 user@verdict-host
verdict harness codex enable --base-url http://127.0.0.1:8000/v1
```

## Cursor

Architect lock: `verdict harness cursor discover|enable|disable|status|certify`.

These commands configure Cursor for Verdict as an OpenAI-compatible endpoint
without hand-editing opaque IDE stores.

### Integration preference

1. **Verdict-managed** — `~/.cursor/verdict-provider.json`
2. **OpenAI-compatible** — `~/.cursor/verdict-openai.env` plus optional
   `~/.config/Cursor/User/settings.json` (`openai.baseUrl`)
3. **Wrapper last** — `~/.cursor/bin/cursor-verdict` (pass `--wrapper`, or when
   no settings target exists)

Cursor IDE's "Override OpenAI Base URL" UI often lives in `state.vscdb`. This
adapter therefore certifies as **partial**: managed files are reversible and
CI-safe; live IDE toggle / API-key paste is **NEEDS_OWNER**.

### Enable

```bash
verdict harness cursor enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
#   --wrapper
```

Never prints token values. Export the token env (or paste into Cursor's OpenAI
API key field) yourself.

### Discover / status / certify

```bash
verdict harness cursor discover
verdict harness cursor status
verdict harness cursor certify
```

### Disable

```bash
verdict harness cursor disable
```

Restores backups for any file Verdict mutated (provider JSON, env sidecar,
settings.json, wrapper).

## OpenCode

Architect lock: `verdict harness opencode discover|enable|disable|status|certify`.

These commands switch OpenCode onto Verdict as an OpenAI-compatible custom
provider without hand-editing `~/.config/opencode/opencode.json`.

### Scope (partial / not-installed)

- Config path: `~/.config/opencode/opencode.json` (`provider.verdict`).
- Uses `@ai-sdk/openai-compatible` with `options.baseURL` → Verdict `:8000`.
- Sets `model` to `verdict/default`.
- Never writes `~/.local/share/opencode/auth.json` secrets.
- Binaries `opencode` / `opencode-go` may be missing; discover/certify still run
  and report **not-installed**.
- Live enable with secrets (`opencode auth login` / token export) is **NEEDS_OWNER**.

### Enable

Start Verdict first (`verdict serve --host 127.0.0.1 --port 8000`), then:

```bash
verdict harness opencode enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
```

`enable` will:

1. Health-check Verdict (`/health`, then `/v1/models`) unless `--force`.
2. Copy `opencode.json` → `opencode.json.verdict.bak` before writing.
3. Upsert `provider.verdict` and set `model` to `verdict/default`.
4. Refuse OmniRoute-looking `:20128` base URLs unless `--force`.

### Discover / status / certify

```bash
verdict harness opencode discover
verdict harness opencode status
verdict harness opencode certify
```

Status/certify print whether the token env is set (`yes`/`no`) — never the value.

### Disable

```bash
verdict harness opencode disable
```

Restores the pre-enable backup byte-for-byte.

### OpenCode as a worker harness

OpenCode is the **default** worker executor for `verdict orchestrate` (ADR-053 Decision 2,
amended 2026-11-25, [#1328](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1328));
`--executor direct-gateway` selects the previous default.  Serve honours a worker's signed
assignment ([#1313](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1313)) and the
executor signs one per attempt
([#1325](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1325)); one live attempt
through a spare serve on a pinned route landed an edit on 2026-11-25, which is the evidence the
default rests on.  A run needs the pinned `opencode` binary, a running `verdict serve` with its
credential, and the signing key that `verdict setup --apply --allow host.serve` creates (see
[worker assignments](../CONFIGURATION.md#worker-assignments)).  A machine without them does not
fall back to another executor: the node ends in one `harness_configuration:` block that names
what is missing and `--executor direct-gateway`.  Planning is not affected: the planner is its own
answer-only role on the direct gateway.  Every coding node runs a full edit–test–fix loop:

```bash
opencode run --standalone --auto --format json --archived --session <id> \
  --model verdict/<route> --title "verdict <id>"      # the ask arrives on stdin
```

The harness writes a per-attempt isolated config (`OPENCODE_CONFIG_DIR` → temp
dir), routes all model calls through Verdict serve (:8000), and never contacts
OmniRoute directly.  Verdict enforces the owned-files scope and runs
verification commands after each attempt.

```bash
verdict orchestrate "goal"                            # OpenCode (the default)
verdict orchestrate "goal" --executor acp             # ACP (opt-in)
verdict orchestrate "goal" --executor direct-gateway  # the previous default
verdict orchestrate "goal" --executor prime-headless  # Prime Agent (supported, not the default)
```

`verdict doctor` reports the installed OpenCode version and warns when it
differs from the pinned v2.3.2.  The binary must be on `PATH` or at
`~/.opencode/bin/opencode`; set `VERDICT_OPENCODE_BIN` to override.

**Credential.** The worker's only credential for `verdict serve` is a signed assignment that the
executor signs for that one attempt: the route, the run id, the node id, when it was issued and
when it expires (the attempt's timeout plus 60 seconds, never more than 1,800).  It reaches
OpenCode only as `VERDICT_WORKER_API_KEY` in the child environment (the per-attempt config holds
just the `{env:VERDICT_WORKER_API_KEY}` reference), it is redacted from anything recorded, and
serve uses it to pin the request to that one route.  Serve's own bearer token (resolved from
`LLMGATE_AUTH_TOKEN`, then the credential store, then `~/.config/verdict/serve.env`) and the
OmniRoute gateway key are never given to the worker: they are not in its environment, arguments,
config or recorded output, and the serve token is not the fallback when an assignment cannot be
signed.  The signing key is `~/.config/verdict/worker-assignment.key`; the orchestrator and serve
read the same file.

**Pre-dispatch check.** Before an attempt launches anything, Verdict signs the assignment (a
missing or unreadable signing key, a missing run id or node id, or a timeout whose lifetime would
exceed 1,800 seconds ends the attempt here), and checks once that the serve token resolves, that the
`opencode` binary runs, that `verdict serve` is reachable and accepts the serve token, and that serve
accepts this attempt's own assignment.  That last check is a probe: the assignment, as the bearer
and never with the serve token, on a `POST /v1/chat/completions` whose body is only a model no route
can equal.  Serve verifies the assignment and then refuses the model with 400 before it routes
anything, so a 400 with serve's own model-check body means "accepted" and the probe makes no
decision, mints no proof and sends nothing upstream.  Serve's exact 403 `authentication failed` or its 503 `worker assignments are not
configured` ends the attempt, the first of a run included, with nothing launched and no provider
cooled down; the message lists the causes it cannot tell apart (different signing key files or
homes, clocks more than 60 seconds apart, a serve older than the signed-assignment change or
anonymous) and the fix.  It reads no receipts, so a remote or spare serve is covered.  Any other
result (no answer, a redirect, another status, or a 400, 403 or 503 whose body is not serve's) is
unproven and the attempt goes on as before.  Serve logs one WARNING (`reason=model_mismatch`) per probe; that is the probe being
refused by design.  A failure is a single `harness_configuration:` message and recovery treats it as
a block, not a retry, so a misconfigured host does not burn a node's attempts.  The same holds when
serve refuses the worker's own request later (it answers every refused assignment with one 403
`authentication failed`) and its receipts show it admitted no request under that assignment: the
attempt is a configuration block, not a provider denial.  A provider's own 401 or 403 can carry the same words, so when serve's
receipts hold a request under the assignment, or cannot be read, the failure stays the provider's.
So does an empty read of a receipt database nothing has tied to the serve at `--serve-url`: the
database is found from this host's configuration, so with a spare or remote serve it can be
another serve's.  It counts only after an earlier attempt of the same executor (one per run; a
node named in `--executor-map` has its own) was served in it (a
request under that attempt's own assignment was found in that same file, not merely at that path),
so a refusal that comes after the probe passed (a key replaced since, a tampered copy), on a run's
first attempt, is not recognised as a configuration block.  Run
`verdict setup --apply --allow host.serve` to create the serve token, the signing key and the unit.

**Receipts.** `verdict run-receipt` marks an attempt that serve served with the streaming
requirement waived (`streaming waived`) and one whose serve receipts could not be read (`serve
receipts unavailable`); `receipt.json` carries the counts under `worker_assignment` on that
attempt.  See [worker assignments](../CONFIGURATION.md#worker-assignments).

**Serve address.** Workers call `http://127.0.0.1:8000` unless told otherwise: pass
`--serve-url` to `verdict orchestrate` or set `VERDICT_SERVE_URL` (the flag wins).

**Task delivery.** The task (the context pack and the node's prompt) is sent to the model once,
as an instructions file: `verdict-task.md` in the per-attempt config directory, beside
`opencode.json`, which lists it in `instructions` (the worktree's own `AGENTS.md` is listed
too, when there is one).  OpenCode 2.3.2 puts instructions in the system message, once.
The prompt is one short ask on stdin, the same for every task ("carry out the task described in
your instructions ... stop when verification passes"): OpenCode reads its message from stdin
when it is given none, so no argument-size limit applies to the task.  `--title` is given so
that OpenCode does not make a second, title-agent request on the assigned route (on 2.3.2 an
attempt makes two requests without it).  Nothing is written into the worktree: the per-attempt
directory, and the task text in it, is removed on every way out of an attempt (success,
failure, timeout, stall, cancellation).

OpenCode skips a listed instructions file that does not exist without a word, so a worker would
run without its task.  Verdict therefore checks, as the last step before launch, that the file
is there, is a regular file, opens and is not empty; if not, the attempt ends with a
`config_write_failed:` message and nothing is launched (the message names the file, never the
task).  A task text that cannot be written as UTF-8 ends the same way.

**Failure status.** A failed attempt's HTTP status is read from OpenCode's structured error
first, then from the text.  Besides `HTTP 429`, `status 503` and `429 Too Many Requests`, the
text form of the `requests` library is recognised (`429 Client Error: Too Many Requests for
url: ...`, `503 Server Error: Service Unavailable for url: ...`), so recovery reroutes those as a
rate limit and an upstream outage.  A bare number is still not a status (`retrying in 500 ms`,
`failed after 429 attempts`).

**Output.** Verdict reads the JSON lines OpenCode 2.3.2 prints (real captures are in
`tests/fixtures/opencode_stdout`, with a README): `type` and `sessionID` are top-level, and the
rest sits under `part`.  The worker's output text is the `part.text` of each `text` event, which
is one whole block, joined in order; the token usage is the sum of `part.tokens` over the
`step_finish` events (one per model step); the stop reason is the last step's `part.reason`.
`part.cost` is `0` for a custom provider, and a `0` is recorded as an unknown cost, never as free.
When the upstream answers 429 or 503, OpenCode retries by itself and prints a `retry` event for
each try (ten of them, over 85 to 100 seconds in the captures) before the final `error` event
that carries the HTTP status and the retry delay; only that final event is read, so a status
appears after the retries, not before.

**What this does not restrict** (ADR-053 decision 4): the worker keeps the operator's home
directory and an unrestricted shell, so it can read files there and reach the gateway
directly.  "All model calls go through serve" holds for OpenCode's own provider calls only.
It can also read `~/.config/verdict/serve.env` and the signing key from disk, so the assignment keeps
the serve token out of its environment, arguments, config and recorded output but is not a
sandbox.  A request that uses the executor-issued assignment cannot name another route: its route is
the signed one, or serve refuses it.  A worker that reads the signing key could still mint an
assignment for another route (serve's admission checks apply to it as to any); pinning stops a
model choosing its route, it is not a boundary against a hostile worker.  A worker request that carries
`execution_path_request` is rejected with 400 before any routing: that flow selects its own
offer and cannot pin the assigned route, and pinned execution-path support for workers is not
built.

### OpenCode for `verdict autodev` (experimental, opt-in)

`verdict autodev --worker-harness opencode` runs each model-tier unit on OpenCode instead of the
default one-shot gateway patch (`PatchExecutor`), so a unit gets the edit, test and fix loop on
the route autodev selected.  Without the flag nothing changes: no check runs, no clone is made
and no OpenCode process starts.  With `--dry-run` the flag has no effect.

```bash
verdict autodev --allow-live --worker-harness opencode --objective "fix the ruff errors"
```

**Checked first.**  With the flag and `--allow-live`, before any route probe or planner call
(whether or not a decision was supplied), autodev checks that the `opencode` binary runs
`--version`, that `verdict serve` (`VERDICT_SERVE_URL`, default `http://127.0.0.1:8000`) answers
`GET /health` with 200 and `"engine": "verdict"`, and that the serve token resolves and the worker
signing key (`~/.config/verdict/worker-assignment.key`) is readable.  A failure prints one message
naming the check and the remedy and exits 1 (one JSON object with `--json`); nothing falls back to
the default executor.  An OpenCode version other than the pinned v2.3.2 is named in the output and
does not stop the run.

**Each attempt runs in a clone, not in your repository.**  Autodev makes an unshared `git clone
--no-local` of the repository in a new private directory under the system temporary directory
(`verdict-autodev-oc-*`, mode 0700), copies your modified, deleted, staged, renamed and untracked
files over it, and runs OpenCode there with a signed assignment bound to the autodev run id (the
one the attempt ledger uses) and the unit id.  An attempt lasts at most 600 seconds.  When it ends
Verdict compares the clone with what it seeded, from file contents, without running git in the
clone (a hook or `core.fsmonitor` the worker plants never runs).  Only changes to the files the
unit owns, as regular files or deletions, are copied back.  Any other change to a file's bytes, kind
or executable bit (an unowned file edited, created or deleted, a symlink, a special file) rejects the
attempt and leaves your repository byte-identical, whether or not the worker also staged or committed
it in the clone.  Two things are deliberately not changes: git's own state in the clone (a commit, a
branch, the index) is never read or copied back, so a commit or an index-only edit to an unowned file
whose working-tree bytes are as seeded is not seen and reaches nothing; and a new file that your own
ignore rules match (a cache or build output) is dropped as a byproduct unless the unit owns it.

**The clone is removed** before the copy-back, and on every exit path in which the worker left it
where Verdict made it (the cases where it did not are named next).  The worker runs as you inside
it, so it could rename it or leave a link where it was; Verdict holds the directory open from the
moment it makes it, empties it through that handle without following any link, and removes its name
only if the entry there is still the directory it made.  A directory the worker moved away is emptied
and left where it was moved, and what it put at the old name is not touched.  Where this host cannot
change a directory's mode without following links, a directory the worker made unreadable (mode 000)
is left behind.

**An owned file git cannot recover is refused.**  The copy-back keeps its undo information in
memory, so before a worker starts git must hold your bytes.  A unit is refused, with the file and
the remedy ("commit or stash it, or run without --worker-harness opencode"), when an owned file
has uncommitted changes (modified, staged, deleted, renamed), is untracked or ignored, is hidden
from `git status` (`assume-unchanged`, `skip-worktree`, a `filter` or `ident` attribute), or does
not exist yet and an ignore rule matches it.  A refused unit starts no worker and is not counted
as a model attempt.  If the mechanical tier (`ruff --fix`) had already edited the file when it
declined the unit, that edit stays, exactly as on the default path.  Unowned dirty files are fine:
they are seeded into the clone.

**Restore.**  Every exit after the copy-back other than a verified success (a failing
verification command, an error, Ctrl-C) puts the owned files back.  Restore leaves a change made
since as it is, within the limits under "Your edits while it runs" below: a file the verification
command or you edited is left as it is and named in the unit's reason, and a file whose state cannot be read during the restore is named too while the
others are still restored.  A verified unit stays, and a later unit's failure never undoes it.  If the
restore itself fails or is interrupted while an exception is already propagating, that is printed (when
standard error can be written) and the original exception is the one raised, and what the restore had not reached is put back the way
**A crash** below describes.

**Your edits while it runs.**  The copy-back refuses a file you changed since the clone was seeded
(an edit, a mode change, a file you created or removed), and it looks once more after each temporary
file is written, immediately before the rename (the file, and the directories above it, which must be
the ones it opened), so an edit you make while Verdict is copying is refused, not overwritten.
Restore takes the same last look, and it also names a file as not restored when its directory is no
longer the one the copy-back wrote through (renamed away, or replaced by another directory),
whatever bytes the replacement holds, and when the repository itself was renamed away and another
directory took its name it restores nothing and names every file it changed.  The copy-back
likewise refuses the whole attempt, before it writes anything, when the repository was renamed away
and another directory took its name after the clone was seeded: it writes only into the directory
the seed read.  POSIX
has no rename that compares content, so a write that lands between that last look and the rename, or
through a file you already had open, is still overwritten, and the journal holds the seed's bytes, not
your edit; keep from editing an owned file while a unit runs.

**A crash.**  If the process is killed while it writes, each owned file holds either its old or its
new bytes (the copy is a rename), at most one `.verdict-transfer-*` file is left in a directory the
unit owns, and `git checkout -- <owned files>` plus removing the files and empty directories the
unit created puts the repository back (line endings as git writes them).  Nothing runs
automatically after a crash, an interrupted attempt can leave its clone in the temporary
directory, and power loss is not covered.  What the verification command writes is outside this
guarantee.

**What this does not isolate.**  A worker's shell can still write an absolute path
([ADR-053](../adr/ADR-053-opencode-worker-adapter.md) decision 4); the mechanical tier and the
unit's verification command still run in your repository, as on the default path; the clone has no
ignored files (`.venv`, caches), so the worker's own test loop may fail or be slow; line-ending and
encoding conversions are not refused.  Limits: 50,000 files and 512 MiB in the seed (the files copied
from your tree share that budget as they are read), 1 MiB per transferred file; POSIX only.

**Not yet supported.**  A failed unit is not retried on any executor (autodev refuses retry
routes with this flag), the attempt ledger still labels these units `verdict-autodev-executor`,
and the receipt records the requested route with no served identity.  Retries, lineage and the
live check are
[#1314](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1314).

## Prime Agent

Architect lock: `verdict harness prime discover|enable|disable|status|certify`.

These commands switch Prime Agent onto Verdict as an OpenAI-compatible custom
provider without hand-editing `~/.prime/agent/models.json`.

### Scope (partial / not-installed)

- Config path: `~/.prime/agent/models.json` (`providers.verdict`).
- `apiKey` is the **env var name** (default `LLMGATE_AUTH_TOKEN`) — never a secret.
- Binaries `prime` / `prime-agent` may be missing; discover/certify still run and
  report **not-installed**.
- Live enable with secrets / `/login` / `auth.json` is **NEEDS_OWNER**.

### Enable

Start Verdict first (`verdict serve --host 127.0.0.1 --port 8000`), then:

```bash
verdict harness prime enable
# optional:
#   --base-url http://127.0.0.1:8000/v1
#   --token-env LLMGATE_AUTH_TOKEN
#   --force
```

`enable` will:

1. Health-check Verdict (`/health`, then `/v1/models`) unless `--force`.
2. Copy `models.json` → `models.json.verdict.bak` before writing.
3. Upsert `providers.verdict` with `baseUrl`, `api: openai-completions`, and
   `apiKey` set to the token env **name**.
4. Refuse OmniRoute-looking `:20128` base URLs unless `--force`.

### Discover / status / certify

```bash
verdict harness prime discover
verdict harness prime status
verdict harness prime certify
```

Status/certify print whether the token env is set (`yes`/`no`) — never the value.

### Disable

```bash
verdict harness prime disable
```

Restores the pre-enable backup byte-for-byte.

### Prime Agent as a worker harness

Prime Agent is a supported worker harness for `verdict orchestrate`, selectable
with `--executor prime-headless`. It is not the default: OpenCode is, and `--executor acp` is
opt-in.

```bash
verdict orchestrate "goal" --executor prime-headless          # every worker on Prime
verdict orchestrate "goal" --executor-map "node-1=prime-headless"   # one node on Prime
```

`--executor` accepts `opencode` (default), `acp` (opt-in), `direct-gateway`,
`prime-headless` and its alias `prime`. With `prime-headless`, each worker is a
`prime-agent -p --model <exact route>` process. Prime never selects models:
Verdict passes the exact admitted route. The planner always runs on
`direct-gateway` (`--planner-executor` has no other choice). A route that is
missing from Prime's `~/.prime/agent/models.json` fails the `ENTITLED` stage
with `not_harness_visible`. Flags and the per-attempt `harness` field are in the
[CLI reference](../CLI_REFERENCE.md); what `verdict setup` and `verdict doctor`
do on a host without Prime is in
[Configuration](../CONFIGURATION.md#worker-executor-and-optional-harnesses).

### Choosing Prime's models: select and restore

- **Asks before risky actions.** A manual model refresh that could hit metered models shows you its plan and waits for your yes, and, if you use the optional Prime Agent harness, Prime model selection previews the change, asks before editing `settings.json`, and keeps a backup you can restore. <!-- claim:C-008 -->
- `verdict harness prime select` previews the change to `~/.prime/agent/settings.json`, asks you to confirm and backs the file up; `verdict harness prime restore` puts the backup back. <!-- claim:C-012 -->

```bash
verdict harness prime select <ids> --preview   # show the change, write nothing
verdict harness prime select <ids>             # preview, then ask [y/N]
verdict harness prime restore --preview        # show what restore would do
verdict harness prime restore                  # put the prior selection back
```

Without an interactive terminal, both commands return a preview only; piping `y`
is not consent. `restore --transaction <id>` restores one named selection.
Selection changes what Prime shows in its model picker. It does not admit a
route or grant launch permission. The full workflow, the refusal rules and the
concurrency limits are in [harness-bootstrap.md](harness-bootstrap.md).

### Keeping the Prime model registry current

When `~/.prime/agent/models.json` is missing, `verdict setup --apply` (action
`host.prime-registry`) creates it with `providers.omniroute` (`baseUrl` is the
gateway plus `/v1`, `api: openai-completions`, `apiKey` is the env var name
`OMNIROUTE_API_KEY`), then runs `verdict harness prime sync-models` and
`verdict harness prime enable`. An existing file is never replaced. `verdict
doctor` reports a missing registry, one without `providers.omniroute` or
without models, and a failing `verdict-prime-sync.service`.

Verdict refreshes `~/.prime/agent/models.json` from the live OmniRoute catalog
whenever it selects a model (worker runs, `verdict eligibility`,
`verdict orchestrate`). To also refresh it between runs, install the user timer:

```bash
verdict harness prime install-service --dry-run   # print the units, write nothing
verdict harness prime install-service             # write, daemon-reload, enable --now
verdict harness prime install-service --uninstall # disable and remove both units
```

The units are rendered from the installed package, so no checkout is needed.
`verdict-prime-sync.service` runs `<this python> -m verdict harness prime
sync-models`. The timer starts it 2 minutes after boot and then every 15
minutes. A unit that differs is replaced, and the old copy is saved under
`~/.verdict/service-rollback/`. `sync-models` writes nothing when the model set is
unchanged, and keeps only the newest 5 `models.json.verdict-sync-*.bak` backups.
Check the last run with `journalctl --user -u verdict-prime-sync`.

#### Pinned combos

`sync-models` keeps one pinned OmniRoute combo. Rows whose `owned_by` is
`combo` are excluded, except ids in the private allowlist `_PINNED_COMBOS`
(`prime-free-chain` only). That id is written into
`providers.omniroute.models` in `~/.prime/agent/models.json` and is still
there after the next `verdict harness prime sync-models` run, including a
`verdict-prime-sync.timer` run. Any other combo id stays excluded. A newly
added `prime-free-chain` entry takes `contextWindow` from the catalog row
(`max_input_tokens` when set, otherwise `context_length`; 1000000 for this
combo). An id that is already in the file keeps its existing settings.

#### Working directory

The timer starts `verdict-prime-sync.service`, which runs
`python -m verdict`. That puts the service `WorkingDirectory` first on
`sys.path`, so a `verdict` package in that directory shadows the
interpreter's install. `verdict harness prime install-service` sets
`WorkingDirectory` to the directory that holds the `verdict` package it was
run from: `site-packages` for an installed package, the checkout for an
editable one. Re-run it after moving the install.

`verdict doctor` checks this for a loaded `verdict-prime-sync.service`. The
row label is `Prime-sync code path`, under the Installed services header.
`verdict doctor --json` includes the same row in `sections` (`label`,
`state`, `detail`). Only a unit whose `LoadState` is `loaded` produces a
row. The check tracks `verdict-prime-sync.service` only.

When the package imported from `WorkingDirectory` matches the package
imported from a neutral directory, `state` is `ok`. The detail below is the
wording; `/home/USER` stands in for the home directory, and the check prints
the unit's real `WorkingDirectory` and package directory:

```
verdict-prime-sync.service: cwd /home/USER/dev/verdict-core, package /home/USER/dev/verdict-core/verdict
```

Text mode prints the label `Prime-sync code path` with `OK` and that detail.

When the directories differ, `state` is `failed`, the detail is an issue,
and `verdict doctor` exits 1 in text mode and with `--json`:

```
verdict-prime-sync.service: cwd /home/USER/dev/stale-checkout imports package /home/USER/dev/stale-checkout/verdict, not the configured checkout /home/USER/dev/verdict-core/verdict
```

Text mode prints `Prime-sync code path` with `FAILED`, that detail, and
`Repair: verdict setup --recommended`. Both package paths are the directory
of the imported `verdict` package. The words `configured checkout` are the
message's name for the package imported from a neutral directory.

A missing `WorkingDirectory` or ExecStart interpreter fails with:

```
verdict-prime-sync.service: missing WorkingDirectory or ExecStart interpreter
```

If the interpreter cannot import `verdict`, the detail is
`verdict-prime-sync.service: cwd <WorkingDirectory>; could not resolve the verdict package the interpreter imports (configured=<path or None>, imported=<path or None>)`.

### Health-cache prober

`verdict prove-at-rest daemon` is the single prober. It probes every admitted
route, spends most of its budget on FREE routes, and writes
the health cache (`$VERDICT_HOME/health-cache.json`, default
`~/.verdict/health-cache.json`). It does not write
`~/.verdict/orchestration-health.json` (the selection ladder still owns that
file). The older `~/.verdict/prove-at-rest/state.json` cycle document is
ignored and left in place.

Install it next to the Prime sync timer. Do not enable it until the unit has
been reviewed:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/verdict-health-cache.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now verdict-health-cache.service
```

Edit `VERDICT_CHECKOUT` if the checkout is not at `~/dev/verdict-core`.
The process probes, sleeps `--interval` seconds (10 minutes in the unit), and
repeats. Each cycle stops at 300 requests or 10 minutes. Check it with
`journalctl --user -u verdict-health-cache` and
`verdict prove-at-rest status`.
