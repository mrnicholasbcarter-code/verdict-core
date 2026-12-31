"""Worker isolation: output-dir containment and GitHub mutation blocking."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from verdict.orchestration.worker_isolation import (
    IsolationError,
    authorize_write,
    contained_path,
    isolate_worker_env,
    write_isolated,
)


def test_contained_path_allows_dot_segment_inside_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    target = contained_path(out, out / "nested" / "." / "report.md")
    assert target == (out / "nested" / "report.md").resolve()


def test_dotdot_escape_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(IsolationError, match="escapes"):
        contained_path(out, out / ".." / "outside.txt")


def test_symlink_escape_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    outside = tmp_path / "outside"
    out.mkdir()
    outside.mkdir()
    (out / "link").symlink_to(outside)
    with pytest.raises(IsolationError, match="escapes"):
        contained_path(out, out / "link" / "secret.txt")


def test_missing_output_dir_or_path_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="missing"):
        contained_path("", tmp_path / "x")
    with pytest.raises(IsolationError, match="missing"):
        contained_path(tmp_path, "")
    with pytest.raises(IsolationError, match="absolute"):
        contained_path("relative-out", "file.txt")


def test_scout_and_reviewer_cannot_write_outside_output_dir(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    allowed = authorize_write("scout", "notes.md", output_dir=out)
    assert allowed == (out / "notes.md").resolve()
    with pytest.raises(IsolationError, match="escapes"):
        authorize_write("reviewer", tmp_path / "checkout" / "pwned", output_dir=out)


def test_a_builder_role_gets_no_output_directory_write(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="worktree"):
        authorize_write("worker", "a.py", output_dir=tmp_path)


def test_unknown_or_empty_role_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(IsolationError, match="role missing"):
        authorize_write("", tmp_path / "x", output_dir=tmp_path)
    with pytest.raises(IsolationError, match="unknown"):
        authorize_write("oracle", tmp_path / "x", output_dir=tmp_path)


def test_write_isolated_writes_only_inside_output(tmp_path: Path) -> None:
    out = tmp_path / "out"
    path = write_isolated("scout", out, "ok.txt", "hello")
    assert path.read_text(encoding="utf-8") == "hello"
    with pytest.raises(IsolationError):
        write_isolated("scout", out, tmp_path / "leak.txt", "no")
    assert not (tmp_path / "leak.txt").exists()


@pytest.mark.parametrize("role", ["reviewer", "worker"])
def test_worker_env_drops_github_credentials_and_keeps_the_rest(role: str) -> None:
    secrets = {
        "GH_TOKEN": "s",
        "GITHUB_TOKEN": "s",
        "GH_ENTERPRISE_TOKEN": "s",
        "GITHUB_ENTERPRISE_TOKEN": "s",
        "VERDICT_GITHUB_TOKEN": "s",
        "GITHUB_PAT": "s",
        "MY_GH_PAT": "s",
        "GITHUB_TOKEN_FILE": "s",
        "GITHUBTOKEN": "s",
        "GITHUB_OAUTH": "s",
        "GH_AUTH": "s",
        "GIT_TOKEN": "s",
        "GIT_CONFIG_PARAMETERS": "s",
        "SSH_ASKPASS": "s",
        "SSH_AUTH_SOCK": "s",
    }
    kept = {"PATH": "/bin", "HOME": "/tmp", "GITHUB_ACTIONS": "true", "SERVE_TOKEN": "assignment"}
    cleaned = isolate_worker_env(role, {**secrets, **kept, "GH_CONFIG_DIR": "/operator/gh"})
    assert "s" not in cleaned.values()
    assert not secrets.keys() & cleaned.keys()
    assert kept.items() <= cleaned.items()
    assert not Path(cleaned["GH_CONFIG_DIR"]).exists()


def test_isolating_twice_keeps_the_callers_git_configuration() -> None:
    once = isolate_worker_env(
        "worker",
        {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Worker"},
    )
    twice = isolate_worker_env("worker", once)
    assert twice["GIT_CONFIG_VALUE_0"] == "Worker"
    assert twice["GIT_CONFIG_KEY_1"] == twice["GIT_CONFIG_KEY_2"] == "credential.helper"
    assert twice["GIT_CONFIG_COUNT"] == "3"


def test_an_inherited_login_header_is_emptied() -> None:
    env = isolate_worker_env(
        "worker",
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: basic fake-operator-login",
        },
    )
    assert env["GIT_CONFIG_VALUE_0"] == ""


@pytest.mark.parametrize("key", ["http.extraheader", "credential.helper"])
@pytest.mark.parametrize("count", ["1", "not-a-number"])
def test_git_config_past_the_count_is_dropped(count: str, key: str) -> None:
    env = isolate_worker_env(
        "worker",
        {
            "GIT_CONFIG_COUNT": count,
            "GIT_CONFIG_KEY_7": key,
            "GIT_CONFIG_VALUE_7": "fake-operator-login",
        },
    )
    assert "GIT_CONFIG_KEY_7" not in env
    assert "GIT_CONFIG_VALUE_7" not in env


def test_missing_env_or_unknown_role_is_refused() -> None:
    with pytest.raises(IsolationError, match="environment missing"):
        isolate_worker_env("scout", None)
    with pytest.raises(IsolationError, match="unknown"):
        isolate_worker_env("delivery", {"PATH": "/bin"})


def _operator_home(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text(
        "github.com:\n    oauth_token: fake-operator-login\n    user: someone\n", encoding="utf-8"
    )
    helper = "!f() { echo username=u; echo password=fake-operator-login; }; f"
    (home / ".gitconfig").write_text(
        f'[credential "https://github.com"]\n\thelper = "{helper}"\n'
        f'[credential]\n\thelper = "{helper}"\n',
        encoding="utf-8",
    )
    # XDG_CONFIG_HOME would lead a reviewer with its own HOME back to the operator's login.
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_TERMINAL_PROMPT": "0",
    }


def _ask_git(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_git_finds_no_stored_login_in_a_worker_env(tmp_path: Path) -> None:
    operator = _operator_home(tmp_path)
    assert "fake-operator-login" in _ask_git(operator).stdout  # the fixture is a real login
    worker = _ask_git(isolate_worker_env("worker", operator))
    assert worker.returncode != 0
    assert "fake-operator-login" not in worker.stdout


@pytest.mark.skipif(shutil.which("gh") is None, reason="needs the gh CLI")
def test_gh_finds_no_stored_login_in_a_worker_env(tmp_path: Path) -> None:
    def token(env: dict[str, str]) -> str:
        return subprocess.run(
            ["gh", "auth", "token"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout

    operator = _operator_home(tmp_path)
    assert "fake-operator-login" in token(operator)
    assert token(isolate_worker_env("worker", operator)) == ""


def test_every_worker_launcher_isolates_its_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from verdict.orchestration.executor_opencode import _build_child_env
    from verdict.orchestration.executors import PrimeHeadlessExecutor

    monkeypatch.setenv("GH_TOKEN", "operator")
    opencode_and_acp = _build_child_env(
        config_dir=tmp_path, data_dir=tmp_path, state_dir=tmp_path, api_key_env="SERVE_TOKEN"
    )
    prime = PrimeHeadlessExecutor(env={"GITHUB_TOKEN": "operator"})._child_env()
    for env in (opencode_and_acp, prime):
        assert "operator" not in env.values()
        assert env["GH_CONFIG_DIR"] == "/nonexistent/verdict-worker"


@pytest.mark.parametrize(
    "gate", ["ci_triage.py", "merge_readiness.py", "merge_guard.py", "worker_isolation.py"]
)
def test_ci_repair_may_not_edit_a_gate(gate: str) -> None:
    from verdict.orchestration.ci_repair_classify import FailureJob, classify_failures

    path = f"verdict/orchestration/{gate}"
    job = FailureJob("lint", "failure", f"{path}:1:1: F401 unused import")
    assert classify_failures([job], touched=[path], flakes=[]).action == "stop"


def test_git_ignores_a_configured_askpass_and_inherited_overrides(tmp_path: Path) -> None:
    operator = _operator_home(tmp_path)
    askpass = tmp_path / "askpass.sh"
    askpass.write_text("#!/bin/sh\necho fake-operator-login\n", encoding="utf-8")
    askpass.chmod(0o700)
    config = Path(operator["HOME"]) / ".gitconfig"
    config.write_text(f"[core]\n\taskPass = {askpass}\n", encoding="utf-8")
    assert "fake-operator-login" in _ask_git(operator).stdout
    assert "fake-operator-login" not in _ask_git(isolate_worker_env("worker", operator)).stdout

    helper = "!f() { echo username=u; echo password=fake-operator-login; }; f"
    config.unlink()
    nested = {**operator, "GIT_CONFIG_PARAMETERS": f"'credential.helper'='{helper}'"}
    assert "fake-operator-login" in _ask_git(nested).stdout
    assert "fake-operator-login" not in _ask_git(isolate_worker_env("worker", nested)).stdout


@pytest.mark.parametrize("escape", ["parent", "file_link", "directory_link"])
def test_no_context_artifact_leaves_the_run_directory(tmp_path: Path, escape: str) -> None:
    from types import SimpleNamespace

    from verdict.orchestration.contracts import WorkNode
    from verdict.orchestration.global_pack import NodeSlice, record_slice_sidecar, save_global_pack
    from verdict.orchestration.runtime import DagRuntime
    from verdict.orchestration.worker_context import WorkerContext, WorkerPrompt

    run, outside = tmp_path / "run", tmp_path / "outside"
    artifacts = run / "context_artifacts"
    outside.mkdir()
    run.mkdir()
    node_id = "../../outside/n" if escape == "parent" else "n"
    if escape == "directory_link":
        artifacts.symlink_to(outside)
    else:
        artifacts.mkdir()
    if escape == "file_link":
        for name in ("n.json", "n.slice.json", "global-pack.json"):
            (outside / name).write_text("mine", encoding="utf-8")
            (artifacts / name).symlink_to(outside / name)
    before = {p.name: p.read_text() for p in outside.iterdir()}
    context = WorkerContext("text", None, "test", ())

    runtime = object.__new__(DagRuntime)
    runtime.run_dir = run
    node = WorkNode(node_id, "goal", owned_files=("a.py",), verification_command=("true",))
    runtime._persist_research_pack(node, WorkerPrompt("text", context, 0, 0), "base", {})
    with pytest.raises(IsolationError):
        record_slice_sidecar(run, NodeSlice(node_id, "p", (), (), (), context))
    if escape != "parent":
        with pytest.raises(IsolationError):
            save_global_pack(run, SimpleNamespace(to_dict=dict))
    assert {p.name: p.read_text() for p in outside.iterdir()} == before
