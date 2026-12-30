"""Keep worker files inside their directory and the operator's GitHub login out of workers.

``isolate_worker_env`` removes the logins a process finds without looking for them:
token variables, the ``gh`` login, git credential helpers and prompts, and the SSH
agent. It is not a sandbox. ``~/.netrc`` and ``http.extraHeader`` in git's config still
work, and a worker that runs as the operator's user can read a credential file by its
path, so merge authority also needs the separate identity that ADR-052
A5 requires. Commands are not inspected: no worker command passes through Verdict.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

READ_ONLY_ROLES = frozenset({"scout", "researcher", "research", "reviewer", "review"})
BUILDER_ROLES = frozenset({"worker", "implement", "builder"})
KNOWN_ROLES = READ_ONLY_ROLES | BUILDER_ROLES
_GITHUB_TOKEN = re.compile(r"(^|_)(GH|GITHUB|GIT)(_[A-Z0-9]+)*_?(TOKEN|TOKEN_FILE|PAT|OAUTH|AUTH)$")
#: ``git -c`` passes its settings on in GIT_CONFIG_PARAMETERS, which git reads last.
_CREDENTIAL_KEYS = frozenset({"SSH_ASKPASS", "SSH_AUTH_SOCK", "GIT_CONFIG_PARAMETERS"})
#: ``gh`` falls back to the operator's login when GH_CONFIG_DIR is only unset. An empty
#: ``credential.helper`` resets git's helper list, including helpers scoped to one URL.
_NO_GITHUB_LOGIN = {
    "GH_CONFIG_DIR": "/nonexistent/verdict-worker",
    "GIT_ASKPASS": "",  # empty, not unset: unset lets ``core.askPass`` answer
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": "false",
}


class IsolationError(PermissionError):
    """A worker action was refused by the isolation policy."""


def normalize_role(role: object) -> str:
    """Return a known non-empty role name, or refuse."""
    if not isinstance(role, str) or not role.strip():
        raise IsolationError("worker role missing")
    name = role.strip().lower()
    if name not in KNOWN_ROLES:
        raise IsolationError(f"unknown worker role: {name}")
    return name


def contained_path(output_dir: Path | str, candidate: Path | str) -> Path:
    """Resolve ``candidate`` and require it to stay inside ``output_dir``.

    Relative candidates are joined to the output directory. ``.`` and ``..``
    segments and symlink targets are resolved before the containment check.
    """
    if output_dir is None or str(output_dir).strip() == "":
        raise IsolationError("output directory missing")
    if candidate is None or str(candidate).strip() == "":
        raise IsolationError("path missing")
    root = Path(output_dir)
    if not root.is_absolute():
        raise IsolationError("output directory must be absolute")
    try:
        root_real = root.resolve()
        raw = Path(candidate)
        resolved = (raw if raw.is_absolute() else root_real / raw).resolve()
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop before Python 3.13
        raise IsolationError("path unreadable") from exc
    if not resolved.is_relative_to(root_real):
        raise IsolationError(f"path escapes output directory: {candidate}")
    return resolved


def context_artifact_path(run_dir: Path, name: str) -> Path:
    """Where a run's context artifact goes. Refuse a name or symlink that leaves the run."""
    run = Path(run_dir).resolve()
    return contained_path(run, contained_path(run / "context_artifacts", name))


def authorize_write(role: object, path: Path | str, *, output_dir: Path | str) -> Path:
    """Return the contained path Verdict may write for a read-only ``role``, or refuse."""
    if normalize_role(role) not in READ_ONLY_ROLES:
        raise IsolationError("builder writes are bounded by the worktree, not an output directory")
    return contained_path(output_dir, path)


def isolate_worker_env(role: object, environ: Mapping[str, str] | None) -> dict[str, str]:
    """Copy ``environ`` without the operator's GitHub credentials."""
    normalize_role(role)
    if environ is None:
        raise IsolationError("worker environment missing")
    env = {
        str(key): str(value)
        for key, value in environ.items()
        if key.upper() not in _CREDENTIAL_KEYS and not _GITHUB_TOKEN.search(key.upper())
    }
    env.update(_NO_GITHUB_LOGIN)
    # Appended, so configuration the caller passed the same way still applies.
    count = env.get("GIT_CONFIG_COUNT", "0")
    index = int(count) if count.isdecimal() else 0
    # Git ignores entries past the count, but a worker could raise the count to reach them.
    live = {f"GIT_CONFIG_{part}_{i}" for i in range(index) for part in ("KEY", "VALUE")}
    for key in [k for k in env if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        if key not in live:
            del env[key]
        elif env[key].lower().endswith(".extraheader") and "_KEY_" in key:
            # An extra header can carry a login; empty resets git's list.
            env[key.replace("_KEY_", "_VALUE_", 1)] = ""
    env[f"GIT_CONFIG_KEY_{index}"] = "credential.helper"
    env[f"GIT_CONFIG_VALUE_{index}"] = ""
    env["GIT_CONFIG_COUNT"] = str(index + 1)
    return env


def write_isolated(
    role: object, output_dir: Path | str, path: Path | str, data: str | bytes
) -> Path:
    """Write ``data`` only after the path is contained for ``role``."""
    target = authorize_write(role, path, output_dir=output_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(data, encoding="utf-8")
    return target
