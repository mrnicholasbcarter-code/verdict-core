<div align="center">

<img src="docs/assets/readme-banner.svg" alt="Verdict banner: the stages of a run, from goal to receipt." width="100%">

# Verdict

**A control plane for coding agents that shows its work.** <!-- claim:C-001 -->

Verdict decides which model may run each piece of a coding task, checks the work, has a different model review it, and writes a receipt you can verify.<br>
Model admission, bounded recovery, a separate review route and receipts you can verify. <!-- claim:C-002 -->

[Quick start](#quick-start) | [Features](#features) | [How a run works](#how-a-run-works) | [Verify a receipt](#verify-a-receipt-yourself) | [Docs](#documentation) | [Limits](#limits)

<p align="center">
  <a href="https://github.com/mrnicholasbcarter-code/verdict-core/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/mrnicholasbcarter-code/verdict-core/ci.yml?branch=main&style=for-the-badge&label=CI" alt="CI status"></a>
  <a href="https://github.com/mrnicholasbcarter-code/verdict-core/actions/workflows/security.yml"><img src="https://img.shields.io/github/actions/workflow/status/mrnicholasbcarter-code/verdict-core/security.yml?branch=main&style=for-the-badge&label=security" alt="Security workflow status"></a>
  <a href="https://pypi.org/project/verdict-core/"><img src="https://img.shields.io/badge/PyPI-1.0.0-3775A9?style=for-the-badge&logo=pypi&logoColor=white" alt="Version 1.0.0 on PyPI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10 or newer"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-22c55e?style=for-the-badge" alt="MIT license"></a>
  <a href="#limits"><img src="https://img.shields.io/badge/status-active%20development-f59e0b?style=for-the-badge" alt="Status: active development"></a>
</p>

</div>

---

> **Project status.** Version 1.0.0 is published on PyPI but is not certified. This README describes `main`. Our [next release goal](#roadmap) is for Verdict to take a GitHub issue to an independently reviewed, CI-green pull request on its own codebase. The operator merges it unless the guarded [automatic merge](docs/adr/ADR-052-github-issue-to-ready-pr.md#amendment-2-automatic-merge-from-the-first-delivery) is enabled; it is off today. See [what is proven today](#limits) and [open release requirements](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20is%3Aopen%20label%3Arelease-readiness).

## What is Verdict?

A coding agent can reach many models through a single gateway. At any moment some are out of quota, some are rate-limited and some cannot call tools, and the model list does not say which. When a run finishes, you learn that it passed. You do not learn which model did the work, which models were refused and why, or whether anyone other than the author reviewed the result.

Verdict closes that gap. Given a goal and a git repository, it plans the work, admits models on live evidence, runs the work in parallel, reassigns a node when its model fails, requires approval from a reviewer on a separate route, and writes a receipt you can verify afterwards. A model that fails
an admission check cannot be ranked back in.

Verdict is a control plane, not a model runtime. OmniRoute, a local OpenAI-compatible gateway, provides the model inventory and carries every call. `ocr` (open-code-review) performs the review.

## Features

<table>
<tr>
<td width="50%" valign="top">

**🛂 Models are checked before they are trusted**

Verdict evaluates live account, health and quota evidence before a model is used, and records the reason for every model it excludes. <!-- claim:C-003 -->

</td>
<td width="50%" valign="top">

**🪙 Free and already-paid capacity first**

Eligible free and already-paid capacity is selected ahead of pay-per-call routes. This is a selection policy, not a savings claim. The [retained live run](docs/proof/dogfood-bod-225-live-2026-09-29/README.md) used subscription workers, not free workers; free capacity still requires fresh admission evidence. <!-- claim:C-004 --><!-- claim:C-016 --><!-- claim:C-017 -->

</td>
</tr>
<tr>
<td width="50%" valign="top">

**🔁 Recovery with a limit**

A quota limit, rate limit, timeout or failed verification triggers a retry, on another admitted model where needed, within a fixed attempt budget. When the budget is spent or no admitted model remains, the run ends `BLOCKED`. It never hangs. <!-- claim:C-005 -->

</td>
<td width="50%" valign="top">

**🧑‍⚖️ A separate review route**

A reviewer on a route that did not implement the work must approve the result. Another model family is preferred; when none has capacity, review falls back to route-level independence. A skipped or empty review is an error, not a pass. <!-- claim:C-006 -->

</td>
</tr>
<tr>
<td width="50%" valign="top">

**🧾 A receipt you can verify**

Every completed run produces a receipt that stores a digest of its event log. `verdict run-receipt` re-checks the log against the receipt and reports any change. <!-- claim:C-007 -->

</td>
<td width="50%" valign="top">

**📺 A live view**

`verdict watch` shows a run while it happens, and replays a finished one.

</td>
</tr>
</table>

## See a real run

<div align="center">

<p align="center"><picture><source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/live-cockpit-poster.svg"><img src="docs/assets/live-cockpit.svg" alt="Replay of one live verdict orchestrate run (20261119T130739Z, 2026-11-19, main 35c110c1, free capacity) in the Verdict cockpit: workers on cerebras/gpt-oss-120b hit a real HTTP 429 rate limit and a failed test, both nodes are reassigned to nvidia/google/gemma-4-31b-it and pass, open-code-review on a different model family returns PASS, and verdict run-receipt reports integrity OK with exit status 0. Gaps between events capped at 1.5 s." width="860"></picture></p>

*Replay of one live `verdict orchestrate` run on the operator's gateway (2026-11-19, main `35c110c1`, FREE capacity only), not a fixture and not a benchmark. Idle time is capped: gaps between events over 1.5 s are shortened. [asciicast](docs/assets/live-cockpit.cast) | [evidence record](docs/proof/live-cockpit-20261119T130739Z/README.md)*

</div>

## Quick start

### Step 1: Make one routing decision (no API keys)

The fixture makes one deterministic routing decision. It needs no API key, no gateway and no model call:

```bash
git clone https://github.com/mrnicholasbcarter-code/verdict-core && cd verdict-core
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

verdict quickstart --non-interactive --dry-run
```

```text
Verdict credential-free quickstart
===================================
Task: Add structured output to the invoice parser
Required capabilities: structured_output, tools
Selected route: demo/frontier-tools
Excluded candidates: 3
Receipt: fixture:issue-35 (deterministic_fixture)
Status: PASS
- demo/no-tools: missing capability: tools
- demo/quota-empty: quota exhausted
- demo/unverified: health unknown
```

Three candidates were refused, and each refusal has a named reason. Source: [`verdict/flagship_demo.py`](verdict/flagship_demo.py). Test: [`tests/test_flagship_demo.py`](tests/test_flagship_demo.py) asserts this block byte for byte. <!-- claim:C-015 -->

### Step 2: Run the whole loop offline

```bash
verdict demo
```

```text
18    failure         node-1    category=rate_limited
...
58    review                    attempt 1  reviewer=gamma/gemini-c  PASS
...
60    run_finished              outcome=COMPLETE

OFFLINE SCENARIO: scripted workers (1.5 s each), injected faults
```

`verdict demo` is an **offline self-test**: scripted workers, fixture routes and injected faults, with no model calls. It runs the real orchestration pipeline (planner, admission, DAG runtime, failure handling, integration barrier, review-route policy, receipt writer) against fixture data. It shows the mechanics. It is not evidence of live behaviour. The full trace and the offline recordings are in the [offline demo guide](docs/guides/offline-demo.md). <!-- claim:C-029 -->

### Step 3: Run it live

Steps 1 and 2 need no gateway, no key and no model call. A live run does not work from a fresh clone alone. It needs, on your machine:

- an OmniRoute gateway at `http://localhost:20128` with at least one provider account, and its key provisioned separately as `OMNIROUTE_API_KEY` or `VERDICT_OMNIROUTE_API_KEY` (a gateway key is required before `verdict serve` starts; `verdict setup --apply --allow host.serve` writes the serve token and receipts path to `~/.config/verdict/serve.env` but not the gateway key — export it, write `~/.config/verdict/omniroute-api-key` mode 0600, or `verdict credentials set OMNIROUTE_API_KEY`);
- `ocr` on your PATH, which reviews the result on a different route;
- a git repository to change;
- for the default worker executor (OpenCode): the pinned `opencode` binary, a running `verdict serve`, and the worker signing key. `verdict setup --apply --allow host.serve` creates the serve token, the signing key and the service unit.

`--executor direct-gateway` does not need `opencode`, `verdict serve` or the signing key. It still needs the gateway and its key, `ocr` and a git repository. A host that lacks what the default executor needs ends the node in a `harness_configuration:` block that names the fix. See [Limits](#limits).

`verdict doctor` is red on a fresh home (it exits 1 and starts with "Verdict is installed but not set up yet") until `verdict setup` has run. A new state directory also has no recorded tool-use check, so the first `verdict orchestrate` ends `BLOCKED` with `no_agentic_probe` and prints the command that records one; see [first run](docs/CONFIGURATION.md#first-run).

```bash
verdict doctor                                  # health check, with a repair command for each failure
verdict orchestrate "your goal, in a sentence" --repo .
verdict watch <run-id>                          # live view of the run
verdict run-receipt <run-id>                    # show and verify its receipt
```

## How a run works

1. **Plan.** A planner model splits the goal into a small graph of work items, called nodes. Each node owns its files and has a command that checks the work.
2. **Admit.** Verdict builds one list of models that may be used now, from live gateway evidence: inventory, accounts, health, cooldowns and quota. Every dropped model gets a named reason. A model with no runtime evidence stays `unknown`. It is never counted as healthy.
3. **Run.** Each node runs as its own worker, in parallel where the graph allows. By default workers run on OpenCode, an edit-test-fix loop per node that calls `verdict serve`; `--executor direct-gateway` selects the built-in gateway executor, where each worker request goes straight to the gateway and no agent has to be installed.
4. **Recover.** A quota limit, rate limit, timeout or empty answer cools down the route or its provider, and the node goes to another admitted model. When none is left, or the attempt budget is spent, the node stops with a named `FAIL_CLOSED` and the run ends `BLOCKED`.
5. **Check and review.** Each node must pass its own check. The merged result must pass an integration check. Then `ocr` reviews the diff on a route that no final implementer used.
6. **Receipt.** The run writes a receipt that holds a SHA-256 digest of its event log.

```mermaid
%% run-overview.mmd -- one verdict orchestrate run at reader level (README)
%% Source (verified against code at this commit):
%%   verdict/orchestration/planner.py (FrontierPlanner)
%%   verdict/orchestration/eligibility.py (EligibilityLadder)
%%   verdict/orchestration/runtime.py (DagRuntime)
%%   verdict/orchestration/review.py (OpenCodeReviewer)
%%   verdict/orchestration/receipt.py (verify_run_receipt)
%%{init: {'theme':'base','themeVariables':{'darkMode':true,'background':'#101014','fontSize':'15px','primaryColor':'#18181b','primaryTextColor':'#f4f4f5','primaryBorderColor':'#52525b','secondaryColor':'#18181b','secondaryTextColor':'#f4f4f5','secondaryBorderColor':'#52525b','tertiaryColor':'#101014','tertiaryTextColor':'#f4f4f5','tertiaryBorderColor':'#52525b','lineColor':'#7c7c88','textColor':'#f4f4f5','mainBkg':'#18181b','nodeTextColor':'#f4f4f5','nodeBorder':'#52525b','clusterBkg':'#101014','clusterBorder':'#52525b','titleColor':'#f4f4f5','edgeLabelBackground':'#18181b','noteBkgColor':'#18181b','noteTextColor':'#f4f4f5','noteBorderColor':'#52525b','actorBkg':'#18181b','actorBorder':'#a78bfa','actorTextColor':'#f4f4f5','actorLineColor':'#7c7c88','signalColor':'#7c7c88','signalTextColor':'#f4f4f5','labelBoxBkgColor':'#18181b','labelTextColor':'#f4f4f5','loopTextColor':'#f4f4f5','activationBkgColor':'#101014','activationBorderColor':'#22b8eb','sequenceNumberColor':'#101014'}}}%%
flowchart TD
    G["Goal and a git repository"] --> P["Plan: nodes, each with owned files and a check"]
    P --> A{"Admit: live evidence for each model"}
    A -- "dropped, with a named reason" --> D["Not a candidate"]
    A -- admitted --> W["Run: one worker per node, in parallel"]
    W --> V{"Node check passes?"}
    V -- "no, or the worker failed" --> R{"Admitted model and attempts left?"}
    R -- "yes: reassign" --> W
    R -- no --> B["BLOCKED, with a named reason"]
    V -- yes --> I{"Integration check on the merged result passes?"}
    I -- no --> B
    I -- yes --> O{"Review by ocr on a separate route"}
    O -- "no PASS" --> B
    O -- PASS --> C["COMPLETE: receipt holds the SHA-256 of the event log"]
classDef active fill:#18181b,stroke:#22b8eb,color:#f4f4f5,stroke-width:2px
classDef selected fill:#18181b,stroke:#a78bfa,color:#f4f4f5,stroke-width:2px
classDef cooldown fill:#18181b,stroke:#f5b00b,color:#f4f4f5,stroke-width:2px
classDef failed fill:#18181b,stroke:#f87171,color:#f4f4f5,stroke-width:2px
classDef validated fill:#18181b,stroke:#4ade80,color:#f4f4f5,stroke-width:2px
classDef muted fill:#18181b,stroke:#52525b,color:#a1a1aa,stroke-width:1px
class P,W active
class C validated
```

The eligibility ladder, the recovery rules, the three engineering diagrams and the source file behind each step are in [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md).

## What a receipt proves, and what it does not

| A verified receipt proves | It does not prove |
|---|---|
| The event log is byte-for-byte the one the receipt was written from (SHA-256 digest). | That nobody replaced both the log and the receipt. Neither is signed or externally anchored. |
| Every field of the receipt can be rebuilt from that log: nodes, attempts, routes, failures, reassignments, review status. | That the model output or the code is correct. Each node's own check and the review decide that. |
| A reviewer on a route that did not implement the final work recorded PASS. | That the review was thorough. Raw `ocr` output must show non-skipped coverage to count as semantic review. |
| Which routes were tried, refused or cooled down, and why. | The capacity class or cost a provider actually billed. |

## Verify a receipt yourself

From your clone, check a tracked live-run receipt. Then check a copy with one byte added to its event log:

```bash
verdict run-receipt docs/proof/dogfood-bod-225-live-2026-09-29

copy="$(mktemp -d)/tampered"
cp -r docs/proof/dogfood-bod-225-live-2026-09-29 "$copy" && printf ' ' >> "$copy/events.jsonl"
verdict run-receipt "$copy"
```

```text
COMPLETE: all implement/integrate nodes validated, barrier ok, review PASS
integrity: OK (events digest verified)
...
INTEGRITY FAILED: events_digest mismatch: events.jsonl changed after receipt was written
recorded (unverified): COMPLETE: all implement/integrate nodes validated, barrier ok, review PASS
...
```

The first command exits 0. The second exits 1, names the digest mismatch first, and labels the stored outcome as recorded but unverified.

### Proof from a live run

**A bundle you can verify.** [`docs/proof/dogfood-bod-225-live-2026-09-29/`](docs/proof/dogfood-bod-225-live-2026-09-29) holds a live `verdict orchestrate` run for a real story (BOD-225), with real providers reached through OmniRoute. It is not a fixture. It records one injected fault and two real worker faults, a controller restart and resume, and a reviewer PASS on a route no final worker used. It is a single run. The raw `ocr` output was not retained, so the review itself cannot be re-audited from the bundle. Its [README](docs/proof/dogfood-bod-225-live-2026-09-29/README.md) says what it proves and what it does not.

**The recording at the top.** One `verdict orchestrate` run from main `35c110c1` on 2026-11-19, on free routes only: a real HTTP 429 and a failed test on `cerebras/gpt-oss-120b`, both nodes reassigned to `nvidia/google/gemma-4-31b-it`, review PASS by `ocr` on a route from another model family, receipt integrity OK. Its [evidence record](docs/proof/live-cockpit-20261119T130739Z/README.md) quotes the run's digests and `verdict run-receipt` output. It is an evidence record, not a verifiable bundle: the raw event log is kept privately because it holds host paths. An earlier one-node run has its own [evidence record](docs/proof/live-run-20261119T000727Z/README.md).

**Self-hosting.** Verdict has delivered one story on its own codebase: BOD-305, merged as [PR #1115](https://github.com/mrnicholasbcarter-code/verdict-core/pull/1115). It took six runs, five of which ended `BLOCKED`, so self-hosting is an early capability and not yet routine.

## How Verdict differs

Verdict is not a proxy or a model catalog. It sits in front of one and decides what may run. The table summarises the comparison guide's rows for LiteLLM, OpenRouter and Portkey.

| Question | LiteLLM, OpenRouter, Portkey | Verdict |
|---|---|---|
| A model's health is unknown. Does it still get the call? | Often yes, through fallback, retry or provider routing; guardrails are optional | No. Unknown is never counted as healthy |
| Where is the reason a candidate was dropped? | In that tool's logs, usage logs or traces, not in a gate receipt | A named reason on every drop |
| Can a score put an excluded model back? | Routing configuration, the marketplace or policy can | No |

The full comparison, row by row for each tool, and what Verdict does not claim, is in [How Verdict differs](docs/guides/comparison.md).

## Use it from your tools

`verdict serve` is the HTTP service (install it with `pip install -e '.[server]'`). `POST /v1/route` returns a route decision for a request that carries an `execution_path_request`. `POST /v1/chat/completions` routes a call and relays it upstream. It needs `LLMGATE_AUTH_TOKEN` and `VERDICT_RECEIPTS_DB` before it starts; `verdict setup --apply --allow host.serve` sets both. See [first run](docs/CONFIGURATION.md#first-run).

Claude Code, Codex, Cursor, Cline and OpenCode can be pointed at that relay as their model endpoint: `verdict harness <tool> enable`. That makes the tool a client of Verdict. It does not make it a worker: `verdict orchestrate` cannot run a worker on any of them, except OpenCode, which is the default worker executor (`--executor opencode`; it calls `verdict serve` on a signed per-attempt assignment). See the [harness guide](docs/guides/harnesses.md).

## Install

[![version 1.0.0](https://img.shields.io/badge/version-1.0.0-blue.svg)](pyproject.toml)

Version 1.0.0 is available on PyPI. <!-- claim:C-025 --> The release is not yet certified: the attested certification rehearsal has not passed (see #1168 and #1169).

```bash
pip install verdict-core
```

`verdict demo` and `verdict quickstart` ship in the package. <!-- claim:C-009 --> To work from source, clone the repository and run `pip install -e .`.

The rest of this README describes `main`. Changes since 1.0.0, among them OpenCode as the default worker executor, `verdict deliver` and `verdict closeout`, are not in the 1.0.0 wheel; [CHANGELOG.md](CHANGELOG.md) lists them under `[Unreleased]`. To use them, install from source.

Python 3.10, 3.11, 3.12 and 3.13, tested in CI on Linux (Ubuntu). macOS and Windows are not tested in CI.

## Architecture

Verdict is the control plane. Other tools do the execution, and Verdict only calls them.

| Part | What it does |
|---|---|
| **Verdict** | Plans, admits and selects models, recovers from failures, verifies, writes receipts. Never runs a model itself. |
| **OmniRoute** | The gateway: lists the models (`/v1/models`) and carries every model call (`/v1/chat/completions`). |
| **Worker executor** | Runs one node. OpenCode by default (`--executor direct-gateway` for the previous default). It never selects a model: Verdict passes it the exact admitted route. |
| **`ocr`** | The reviewer CLI (open-code-review). Runs on a route no implementer used. |

Component map and data flow: [`docs/architecture.md`](docs/architecture.md). The design decision behind the loop: [ADR-036](docs/adr/ADR-036-goal-to-receipt-orchestration.md).

## Limits

- **1.0.0 is published but not certified.** The package is on PyPI. The certified release workflow requires a CERTIFIED evidence bundle (repository variable `VERDICT_REQUIRE_CERTIFIED_BUNDLE` is `true`), and none exists yet because the certification rehearsal has not passed. Until one does, that workflow will not publish.
- **No cost saving is claimed yet.** No token saving is claimed either. The 2026-09-28 live cost check selected the same model in both arms and therefore measured no routing saving. A paired usage run on 2026-11-19 did not support a claim: the Verdict arm completed fewer tasks than the baseline, and the bench rejected the result. That run's evidence is not published. See [`docs/benchmarks/README.md`](docs/benchmarks/README.md). <!-- claim:C-018 -->
- **Context packing: one dated live observation, not offline proof.** One recorded paired run, n=1, on a live gateway. See [`docs/benchmarks/context-lift.md`](docs/benchmarks/context-lift.md). A blocked or skipped live run makes no lift claim.
- **Self-development is experimental.** `verdict orchestrate` and `verdict deliver` have produced ready PRs ([#1373](https://github.com/mrnicholasbcarter-code/verdict-core/pull/1373), [#1379](https://github.com/mrnicholasbcarter-code/verdict-core/pull/1379)). Those runs do not prove Verdict can repeatedly start from an issue without a hand-written plan or model list. The offline demo does not test that either.
- **Live orchestration requires a gateway.** OmniRoute must be running at `http://localhost:20128`. The credential-free quickstart and benchmark paths need no gateway. <!-- claim:C-019 -->
- **Worker model availability is external.** Verdict combines gateway inventory and account evidence with its own runtime health and admission evidence before selection. Quota, rate limits, and provider outages are not under Verdict's control. It recovers from them, but cannot prevent them. <!-- claim:C-020 -->
- **Workers run on OpenCode by default.** A host without the `opencode` binary, a running `verdict serve` or the worker signing key ends the node in a `harness_configuration:` block that names the fix and `--executor direct-gateway`; there is no worker executor for Claude Code or Codex.
- **Independent review requires `ocr` on PATH.** `open-code-review` is a separate binary. `--no-review` skips it and ends the run `BLOCKED`. <!-- claim:C-021 -->
- **Receipt integrity covers event logs, not LLM or OCR output.** Verification detects event-log changes against the retained receipt. Recorded reviewer PASS alone can lack semantic coverage. Neither the receipt nor the log is signed or externally anchored against replacing both files. <!-- claim:C-022 -->
- **No static fallback chains (retries stay inside the admitted set); OpenTelemetry is optional (`verdict-core[tracing]`).** See [How Verdict differs](docs/guides/comparison.md#how-verdict-differs). <!-- claim:C-023 -->
- **Version 1.0.0, active development.** Contracts, schemas, and receipt formats are versioned. Breaking changes require an ADR. <!-- claim:C-024 -->

## Documentation

| Topic | Location |
|---|---|
| How it works, in full: the loop, the ladder, three diagrams, feature tables, decision signals | [`docs/HOW_IT_WORKS.md`](docs/HOW_IT_WORKS.md) |
| Getting started | [`docs/GETTING_STARTED.md`](docs/GETTING_STARTED.md) |
| A live orchestration run, step by step | [`docs/guides/orchestration-golden-path.md`](docs/guides/orchestration-golden-path.md) |
| Offline demo, its trace and recordings | [`docs/guides/offline-demo.md`](docs/guides/offline-demo.md) |
| Every command and flag | [`docs/CLI_REFERENCE.md`](docs/CLI_REFERENCE.md) |
| Configuration, entry points, live gateway checks | [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) |
| API keys and optional dependencies | [`docs/credentials.md`](docs/credentials.md) |
| Coding-agent harnesses: clients of the relay, and the optional worker harness | [`docs/guides/harnesses.md`](docs/guides/harnesses.md) |
| How Verdict differs; LiteLLM, OpenRouter, Portkey | [`docs/guides/comparison.md`](docs/guides/comparison.md) |
| Architecture and decisions | [`docs/architecture.md`](docs/architecture.md), [ADR index](docs/adr/README.md) |
| Evidence: index, benchmarks, claim ledger | [`docs/proof/EVIDENCE_INDEX.md`](docs/proof/EVIDENCE_INDEX.md), [`docs/benchmarks/README.md`](docs/benchmarks/README.md), [`docs/CLAIMS.md`](docs/CLAIMS.md) |
| Unknown is not healthy: fail-closed drops | [`docs/guides/unknown-not-healthy.md`](docs/guides/unknown-not-healthy.md) |
| Receipt threat model | [`docs/THREAT_MODEL_RECEIPTS.md`](docs/THREAT_MODEL_RECEIPTS.md) |
| User journey and maturity of each step | [`docs/USER_JOURNEY.md`](docs/USER_JOURNEY.md) |
| Changelog and upgrade notes | [`CHANGELOG.md`](CHANGELOG.md) |

## Roadmap

The [release-readiness queue](https://github.com/mrnicholasbcarter-code/verdict-core/issues?q=is%3Aissue%20is%3Aopen%20label%3Arelease-readiness) tracks what remains. The release test is a real feature, followed by one that needs several workers:

1. **Start from an eligible issue.** On a [verified installation](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1597), Verdict must plan the work, select eligible routes and implement the change without a hand-written task graph or model list.
2. **Stop at a reviewed PR.** [Both examples](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1602) must pass independent review and required CI checks on the exact commit. The operator merges unless guarded automatic merge is enabled; it is off today. Then [verify the installed result](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1603) against the issue and record the evidence.
3. **Rehearse the release.** The [failed certification rehearsal](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1411) blocks release. [Test the same candidate](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1605) through clean installation, current demos, certification and rollback. Passing CI alone does not certify a release.

[Unattended merge](https://github.com/mrnicholasbcarter-code/verdict-core/issues/1436) is separate work. Other longer-term improvements include:

- **Cross-provider fencing on the first worker failure.** Today a failure cools down only the failed route or its own provider.
- **A single retry authority.** Node recovery, the relay and the reviewer each keep their own bounded retry loop today.
- **Subscription headroom-aware selection.** Admission drops exhausted subscription routes. Selection does not yet rank eligible routes by the headroom left.
- **Automatic gateway restart and upgrade.** Verdict can start a configured local gateway when you opt in. It does not restart an unhealthy one or upgrade OmniRoute.

## Contributing

Contributions are welcome. Start with [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`AGENTS.md`](AGENTS.md), and report security issues through [`SECURITY.md`](SECURITY.md).

## License

MIT. See [`LICENSE`](LICENSE).
