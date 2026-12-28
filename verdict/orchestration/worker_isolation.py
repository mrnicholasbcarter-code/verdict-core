"""Fail-closed isolation for scout, research and review workers.

Read-only roles may write only inside their output directory. Path checks use
resolved real paths so ``..``, ``.`` and symlink escapes cannot leave that
directory. GitHub mutation is detected from the command surface (binary, verb
and HTTP method), not from a frozen list of full command strings. Missing role,
output directory or command fields refuse.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path

READ_ONLY_ROLES = frozenset({"scout", "researcher", "research", "reviewer", "review"})
BUILDER_ROLES = frozenset({"worker", "implement", "builder"})
DELIVERY_ROLES = frozenset({"delivery", "operator"})
_GITHUB_TOKEN_KEYS = frozenset(
    {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
)
_GH_GLOBAL_VALUE_FLAGS = frozenset({"-R", "--repo", "--hostname"})
_GH_READ_PAIRS = frozenset(
    {
        ("pr", "view"),
        ("pr", "list"),
        ("pr", "status"),
        ("pr", "checks"),
        ("pr", "diff"),
        ("issue", "view"),
        ("issue", "list"),
        ("issue", "status"),
        ("run", "view"),
        ("run", "list"),
        ("run", "watch"),
        ("repo", "view"),
        ("release", "view"),
        ("release", "list"),
        ("auth", "status"),
        ("api",),
    }
)
_HTTP_READ_METHODS = frozenset({"GET", "HEAD"})
_GIT_WRITE_VERBS = frozenset(
    {"push", "commit", "merge", "rebase", "tag", "am", "cherry-pick", "reset"}
)


class IsolationError(PermissionError):
    """A worker action was refused by the isolation policy."""


def normalize_role(role: object) -> str:
    """Return a non-empty role name, or refuse."""
    if not isinstance(role, str) or not role.strip():
        raise IsolationError("worker role missing")
    return role.strip().lower()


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
    except OSError as exc:
        raise IsolationError("output directory unreadable") from exc
    raw = Path(candidate)
    joined = raw if raw.is_absolute() else (root_real / raw)
    try:
        resolved = joined.resolve()
    except OSError as exc:
        raise IsolationError("path unreadable") from exc
    try:
        resolved.relative_to(root_real)
    except ValueError as exc:
        raise IsolationError(f"path escapes output directory: {candidate}") from exc
    return resolved


def authorize_write(
    role: object,
    path: Path | str,
    *,
    output_dir: Path | str | None = None,
    worktree: Path | str | None = None,
) -> Path:
    """Return the contained write path for ``role``, or refuse."""
    name = normalize_role(role)
    if name in READ_ONLY_ROLES:
        if output_dir is None:
            raise IsolationError("output directory missing")
        return contained_path(output_dir, path)
    if name in BUILDER_ROLES:
        if worktree is None or str(worktree).strip() == "":
            raise IsolationError("builder worktree missing")
        return contained_path(worktree, path)
    if name in DELIVERY_ROLES:
        raise IsolationError("delivery writes are not worker writes")
    raise IsolationError(f"unknown worker role: {name}")


def isolate_worker_env(role: object, environ: Mapping[str, str] | None) -> dict[str, str]:
    """Copy ``environ`` and drop GitHub mutation tokens unless ``role`` is delivery."""
    name = normalize_role(role)
    if environ is None:
        raise IsolationError("worker environment missing")
    env = {str(key): str(value) for key, value in environ.items()}
    if name in DELIVERY_ROLES:
        return env
    for key in list(env):
        if key in _GITHUB_TOKEN_KEYS or key.upper() in _GITHUB_TOKEN_KEYS:
            del env[key]
    return env


def command_mutates_github(command: Sequence[str] | str | None) -> bool:
    """Return True when ``command`` can mutate GitHub or git history.

    Unknown or empty commands fail closed (treated as mutating).
    """
    tokens = _tokens(command)
    if not tokens:
        return True
    binary = Path(tokens[0]).name.lower()
    if binary in {"gh", "gh.exe"}:
        return _gh_mutates(tokens[1:])
    if binary in {"git", "git.exe"}:
        return _git_mutates(tokens[1:])
    if _looks_like_github_http(tokens):
        return _http_mutates(tokens)
    return False


def authorize_command(role: object, command: Sequence[str] | str | None) -> None:
    """Refuse GitHub or git mutation unless ``role`` is a delivery role."""
    name = normalize_role(role)
    if command is None or (isinstance(command, str) and not command.strip()):
        raise IsolationError("command missing")
    if isinstance(command, Sequence) and not isinstance(command, (str, bytes)) and not command:
        raise IsolationError("command missing")
    if name in DELIVERY_ROLES:
        return
    if command_mutates_github(command):
        raise IsolationError("github mutation refused for this worker role")
    if name in READ_ONLY_ROLES and _read_only_git_write(command):
        raise IsolationError("git write refused for this worker role")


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


def _tokens(command: Sequence[str] | str | None) -> list[str]:
    if command is None:
        return []
    if isinstance(command, str):
        try:
            return [part for part in shlex.split(command) if part]
        except ValueError:
            return []
    return [str(part) for part in command if str(part)]


def _strip_gh_globals(tokens: Sequence[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token in _GH_GLOBAL_VALUE_FLAGS:
            skip = True
            continue
        if token.startswith("--repo=") or token.startswith("--hostname="):
            continue
        out.append(token)
    return out


def _gh_mutates(tokens: Sequence[str]) -> bool:
    words = _strip_gh_globals(tokens)
    if not words:
        return True
    if words[0] == "api":
        return _gh_api_mutates(words[1:])
    pair = (words[0], words[1]) if len(words) > 1 else (words[0],)
    return not (pair in _GH_READ_PAIRS or (words[0],) in _GH_READ_PAIRS)


def _gh_api_mutates(tokens: Sequence[str]) -> bool:
    method = "GET"
    saw_input = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-X", "--method"}:
            if index + 1 >= len(tokens) or not tokens[index + 1].strip():
                return True
            method = tokens[index + 1].upper()
            index += 2
            continue
        if token.startswith("-X") and token != "-X":
            method = token[2:].upper() or method
        if token == "--input":
            saw_input = True
        index += 1
    if method not in _HTTP_READ_METHODS:
        return True
    return saw_input


def _git_mutates(tokens: Sequence[str]) -> bool:
    words = [token for token in tokens if not token.startswith("-")]
    if not words:
        return True
    return words[0] in _GIT_WRITE_VERBS


def _read_only_git_write(command: Sequence[str] | str | None) -> bool:
    tokens = _tokens(command)
    if not tokens:
        return True
    return Path(tokens[0]).name.lower() in {"git", "git.exe"} and _git_mutates(tokens[1:])


def _looks_like_github_http(tokens: Sequence[str]) -> bool:
    joined = " ".join(tokens).lower()
    return "api.github.com" in joined or "/pulls/" in joined or "/issues/" in joined


def _http_mutates(tokens: Sequence[str]) -> bool:
    method = "GET"
    for index, token in enumerate(tokens):
        upper = token.upper()
        if upper in {"-X", "--REQUEST", "-METHOD"} and index + 1 < len(tokens):
            method = tokens[index + 1].upper()
        if upper.startswith("METHOD="):
            method = upper.split("=", 1)[1]
    if method not in _HTTP_READ_METHODS:
        return True
    joined = " ".join(tokens).lower()
    return any(marker in joined for marker in ("/merge", "/reviews", "/labels"))
