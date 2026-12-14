"""CI-runnable smoke coverage for the documented offline user journey."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

from verdict import cli

JOURNEY_COMMANDS = (
    "verdict --help",
    "verdict detect --offline --json",
    "verdict quickstart --non-interactive --dry-run --json",
    "verdict autodev-golden-path",
    "verdict failover-proof",
    "verdict replay",
)
# The credential-free quickstart comes before Install: a reader sees the refusal
# proof before any setup instructions. Install comes before Architecture, and the
# Limits line that says no saving is claimed (it links docs/benchmarks/README.md)
# comes last.
README_REQUIRED_ORDER = (
    "A model that fails\nan admission check cannot be ranked back in.",
    "## Quick start",
    "Receipt: fixture:issue-35 (deterministic_fixture)",
    "## Install",
    "## Architecture",
    "- **No cost saving is claimed yet.**",
)


def _markdown_slug(heading: str) -> str:
    value = heading.strip().lower()
    value = re.sub(r"[^\w\s-]", "", value)
    return re.sub(r"[\s-]+", "-", value).strip("-")


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["NO_COLOR"] = "1"
    for name in tuple(env):
        if name.endswith("_API_KEY") or name in {
            "AWS_ACCESS_KEY_ID",
            "CLAUDE_API_KEY",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "HF_TOKEN",
            "HUGGINGFACE_HUB_TOKEN",
            "REPLICATE_API_TOKEN",
        }:
            env.pop(name)
    return env


def _run_cli(
    *args: str, env: dict[str, str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, "-m", "verdict.cli", *args),
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo: Path, env: dict[str, str]) -> None:
    repo.mkdir()
    subprocess.run(("git", "init", "-q", str(repo)), env=env, check=True)
    subprocess.run(
        ("git", "-C", str(repo), "config", "user.email", "smoke@example.invalid"),
        env=env,
        check=True,
    )
    subprocess.run(
        ("git", "-C", str(repo), "config", "user.name", "Verdict Smoke"), env=env, check=True
    )
    (repo / "README.md").write_text("# smoke fixture\n", encoding="utf-8")
    subprocess.run(("git", "-C", str(repo), "add", "README.md"), env=env, check=True)
    subprocess.run(
        ("git", "-C", str(repo), "commit", "-q", "-m", "smoke fixture"), env=env, check=True
    )


def test_documented_commands_are_present_and_maturity_is_truthful() -> None:
    readme = Path("README.md").read_text(encoding="utf-8")
    journey = Path("docs/USER_JOURNEY.md").read_text(encoding="utf-8")

    for command in JOURNEY_COMMANDS:
        assert command in readme or command in journey
    for status in (
        "implemented; covered by offline tests",
        "offline fixture",
        "offline proof",
        "one retained live run",
        "functional but incomplete",
        "simulated only",
        "missing",
    ):
        assert status in journey
    assert "production functional" not in journey
    assert "raw OCR output and coverage are not retained" in journey
    assert "3500+ models" not in readme
    assert "OMNIROUTE (Intelligent Model Router)" not in readme
    benchmarks = Path("docs/benchmarks/README.md").read_text(encoding="utf-8")
    offline = Path("docs/guides/offline-demo.md").read_text(encoding="utf-8")
    assert "Deterministic mock — no provider spend." in offline
    assert "not billed amounts" in benchmarks
    assert "**No cost saving is claimed yet.**" in benchmarks
    assert "## Cost comparison" not in readme
    assert "Context packing: one dated live observation, not offline proof." in readme
    assert "A blocked or skipped live run makes no lift claim." in readme


def test_readme_and_changelog_describe_main() -> None:
    """#1410: the README does not claim to describe 1.0.0 or call the OpenCode default opt-in."""
    readme = Path("README.md").read_text(encoding="utf-8")
    assert "The rest of this README describes 1.0.0." not in readme
    for line in readme.splitlines():
        if "OpenCode" in line:
            assert "opt-in" not in line.lower(), line
    changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    for needle in ("--executor direct-gateway", "`verdict deliver`", "session ledger"):
        assert needle.lower() in unreleased.lower(), needle


def test_readme_reader_path_is_ordered_and_local_links_resolve() -> None:
    readme_path = Path("README.md")
    readme = readme_path.read_text(encoding="utf-8")

    offsets = [readme.index(marker) for marker in README_REQUIRED_ORDER]
    assert offsets == sorted(offsets)

    # P1-1 reorder: Quick start now precedes Install (a reviewer sees the
    # refusal proof before setup instructions), so each section is sliced to
    # its own next "## " heading rather than assuming a fixed pair order.
    def _section(heading: str) -> str:
        after = readme.split(heading, 1)[1]
        next_heading = re.search(r"\n## ", after)
        return after[: next_heading.start()] if next_heading else after

    install_section = _section("## Install")
    proof_section = _section("## Quick start")
    assert install_section.count("```bash") == 1
    # 1.0.0 is on PyPI. The install section has one bash block (pip install)
    # and a prose reference to pip install -e . for source installs.
    pip_block = install_section.split("```bash", 2)[1]
    assert "pip install verdict-core" in pip_block.split("```", 1)[0]
    assert "pip install -e ." in install_section
    assert "1.0.0" in install_section
    assert "verdict quickstart --non-interactive --dry-run" in proof_section

    markdown_links = re.findall(r"(?<!!)\[[^]]+\]\(([^)]+)\)", readme)
    for destination in markdown_links:
        if destination.startswith(("http://", "https://", "mailto:")):
            continue
        target_name, _, fragment = destination.partition("#")
        target = readme_path if not target_name else readme_path.parent / unquote(target_name)
        assert target.exists(), f"README link target does not exist: {destination}"
        if fragment and target.suffix.lower() in (".md", ".mdx"):
            # Match scripts/check_doc_links.py: markdown-heading-anchor
            # validation only applies to Markdown targets. Non-Markdown
            # targets (e.g. verdict/live_routing.py#L85-L93) use GitHub's
            # source-line permalink convention, which is unrelated to
            # Markdown heading slugs and is not checked here.
            assert target.is_file(), f"README fragment target is not a file: {destination}"
            target_text = target.read_text(encoding="utf-8")
            headings = {
                _markdown_slug(match.group(1))
                for match in re.finditer(r"^#{1,6}\s+(.+?)\s*$", target_text, re.MULTILINE)
            }
            assert unquote(fragment).lower() in headings, (
                f"README link fragment does not exist: {destination}"
            )


def test_detect_offline_does_not_use_discovery_seams(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import verdict.provider_detection as provider_detection

    def unexpected_discovery() -> None:
        raise AssertionError("offline detection must not inspect providers")

    monkeypatch.setattr(provider_detection, "detect_all_providers", unexpected_discovery)
    cli.cmd_detect(output_json=True, offline=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "offline"
    assert payload["network_access"] is False
    assert payload["credentials_read"] is False
    assert payload["local_providers"] == []


def test_documented_offline_user_journey_runs_end_to_end(tmp_path: Path) -> None:
    env = _isolated_env(tmp_path)
    repo = tmp_path / "mission-repo"
    memory_path = tmp_path / "journey-memory.db"
    _init_repo(repo, env)

    help_result = _run_cli("--help", env=env)
    for command in ("detect", "quickstart", "autodev-golden-path", "failover-proof", "replay"):
        assert command in help_result.stdout

    detection = json.loads(_run_cli("detect", "--offline", "--json", env=env).stdout)
    assert detection["mode"] == "offline"
    assert detection["network_access"] is False

    route = json.loads(
        _run_cli("quickstart", "--non-interactive", "--dry-run", "--json", env=env).stdout
    )
    assert route["decision"]["selected_route"]["runtime_id"] == "demo/frontier-tools"
    assert route["decision"]["exclusions"]

    mission = json.loads(
        _run_cli(
            "autodev-golden-path",
            "--objective",
            "verify a small repository",
            "--repo",
            str(repo),
            "--memory-path",
            str(tmp_path / "golden-memory.db"),
            "--json",
            env=env,
        ).stdout
    )
    assert mission["decision"] == "accepted"
    assert [stage["stage"] for stage in mission["stages"]] == [
        "discovery",
        "memory",
        "verification",
    ]

    failover = json.loads(
        _run_cli("failover-proof", "--memory-path", str(memory_path), "--json", env=env).stdout
    )
    assert failover["failure_status"] == 429
    assert failover["replacement_model"] != failover["initial_model"]
    repeated_failover = json.loads(
        _run_cli("failover-proof", "--memory-path", str(memory_path), "--json", env=env).stdout
    )
    assert repeated_failover["session_id"] != failover["session_id"]
    assert repeated_failover["completed_steps"] == failover["completed_steps"]

    replay_env = {**env, "VERDICT_MEMORY_DB": str(memory_path)}
    replay = json.loads(_run_cli("replay", failover["session_id"], "--json", env=replay_env).stdout)
    assert replay["session_id"] == failover["session_id"]
    assert replay["completed_steps"] == failover["completed_steps"]
