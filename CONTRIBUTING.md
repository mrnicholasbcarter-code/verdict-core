# Contributing to Verdict

Thanks for your interest. Here's how to contribute.

## Setup

```bash
git clone https://github.com/mrnicholasbcarter-code/verdict-core.git
cd verdict-core
uv sync --extra dev --extra server --extra dashboard
```

Then run `.venv/bin/python scripts/check_dev_readiness.py`. It changes nothing
and exits 1, with the exact repair, when `vgate` or the `pre-push` hook that
runs it is missing or not executable, `python -m build` cannot run, or the
local `openspec` (or `$OPENSPEC_BIN`) differs from the version pinned in
`.github/workflows/ci.yml`, or the local `ocr` differs from the version and
SHA-256 pinned in `verdict/ocr_release.py`.

Read [the autonomous-development contract](docs/guides/autonomous-development.md)
for documentation/RAG preflight, Code Review Graph review, ticket ownership,
OmniRoute worker routing, and PR/CI lifecycle requirements.

## Running Tests

```bash
uv run pytest -q
uv run --extra dev --extra dashboard --extra server ruff check .
uv run --extra dev --extra dashboard --extra server ruff format --check .
uv run --extra dev --extra dashboard --extra server mypy verdict --strict
```

The reachability, definition-of-done, proof-path and OpenSpec gates run in
the required `lint` job of `.github/workflows/ci.yml`. That job also applies
`ruff check --fix-only` and `ruff format` to same-repository pull requests,
commits the result and approves the checks GitHub queues for that commit, so a
formatting-only failure needs no extra turn.
`vgate` is operator-owned and separate from these CI gates.
Run the same report locally:

```bash
.venv/bin/python scripts/check_reachability.py
```

It exits 1 on a public symbol or a `verdict/` module that no production code
reaches and that is not in `reachability-baseline.json` /
`reachability-modules-baseline.json`, and on a production reference to a symbol
listed in `reachability-forbidden.json` outside its `allowed_modules`. On pull
requests CI adds `--ratchet-base <base sha>`: both baselines may only shrink, a
fixed entry must leave the baseline, and an `UNTRIAGED` entry in a module the
pull request changes fails until it is wired, deleted or triaged. Integration
trains add `--min-burn N`. Add `--json` for machine-readable output, or
`--skip-vulture` if vulture is not installed locally. See
`docs/quality/REACHABILITY-TRIAGE-2026-10.md` for the triage policy.


## Running the tests from a clean clone

```bash
uv sync --frozen --extra dev --extra server --extra dashboard
.venv/bin/python -m pytest -q
```

Note: Running `pytest` directly from the system will fail collection due to missing `httpx` and other test dependencies. Tests must not depend on PATH binaries like `ruff` or `verdict`—use `.venv/bin/python -m pytest` and `sys.executable` in test commands.

## Release work

Pick an [open release requirement](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20is%3Aopen%20label%3Arelease-readiness) with no unresolved blockers. Maintainers track these issues in the existing [Verdict project](https://github.com/users/mrnicholasbcarter-code/projects/8) with the filter `label:release-readiness`. The public issue is the place to record dependencies, progress and evidence. Reuse an existing issue rather than duplicating it.

Link the PR and record the tested commit, checks and next action on the issue. For Verdict's self-development runs, independent review and green CI make the PR ready to merge. The operator merges, except a `merge:auto` story that meets every ADR-052 Amendment 1 condition once merge authority is enabled. These checks do not verify the installed result. After merge, follow the [closeout guide](docs/guides/dod-closeout.md) and attach redacted evidence. Keep the release requirement open if a check fails.

## Pull Requests

1. Fork the repo and create a branch from `main`.
2. Add tests for any new functionality.
3. Ensure the project-environment `pytest`, Ruff, and strict mypy commands all pass.
4. Write a clear PR description explaining what and why.

## Definition of done

The seven-part definition of done is in [AGENTS.md](AGENTS.md#definition-of-done).
`scripts/check_dod.py` enforces it in CI from `docs/proof/dod/<story>.json`.
Merged, green and reviewed are necessary, never sufficient.

List every live check that can only run on merged main in the change's
`tasks.md` as `- [ ] (post-merge) <text>`, with the marker exactly so and
before any task number (`- [ ] (post-merge) 4.1 Run ...`). The CI step
"Touched OpenSpec changes have no open tasks" (`scripts/check_openspec_tasks.py`)
lets these stay open at merge time and lists them. Any other open task still
fails it unless the pull request has the `wip` label; `(post merge)`,
`(postmerge)`, `(Post-merge)` and a marker later in the line count as ordinary
open tasks. On the push to main after a merge, the step reads the label of the
pull request that produced the pushed commit (`scripts/ci_wip_label.py`); when
that cannot be found, it runs the strict check. `scripts/check_dod.py` counts
post-merge tasks like any other: the story is not done, and archiving its change
fails, until they are ticked.

A story that changed no behaviour (dead-code removal, a fix inside an existing
spec) has no OpenSpec change. Its evidence file says
`"openspec": {"status": "not_applicable", "reason": "<why>"}` instead of
`{"change": "<name>"}`. `scripts/check_dod.py` fails that claim when the merged
commit changed anything under `openspec/`, or when an active or archived change
is named after the story's ticket. The other six parts apply unchanged.

Reviewers still ask **"who calls this in production?"** An answer naming only
`tests/` is not a production caller, and `scripts/check_reachability.py` must
not report the new code.

## Design Principles

- **Layered dependencies.** Core routing remains lightweight; the HTTP proxy uses the declared `httpx` dependency and the FastAPI server is installed with the `server` extra.
- **Safety first.** Deterministic policy and capability gates always apply. Managed adaptive
  intelligence is required for production readiness and cannot override hard safety gates.
- **Explicit degradation.** A development-only degraded mode may be used when the managed
  intelligence backend is unavailable. It must be visible in readiness and decision metadata.
- **Decision transparency.** Every routing decision is logged and explainable.

## Code Style

- Ruff for linting and formatting.
- Type hints on all public APIs.
- Docstrings on all public functions and classes.
- Tests live in `tests/` and mirror the `verdict/` structure.

## License

By contributing, you agree that your contributions will be licensed under the MIT License.