"""Fail-closed isolation for scout, research and review workers.

Read-only roles may write only inside their output directory. Path checks use
resolved real paths so ``..``, ``.`` and symlink escapes cannot leave that
directory. GitHub mutation is detected from the command surface (binary, verb
and HTTP method), not from a frozen list of full command strings. Missing role,
output directory or command fields refuse.

The command check catches mistakes; it is not a sandbox. A script file or an
unfamiliar binary can still do anything the process may do, so containment rests
on removed credentials (``isolate_worker_env``) and the worker sandbox.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlparse

READ_ONLY_ROLES = frozenset({"scout", "researcher", "research", "reviewer", "review"})
BUILDER_ROLES = frozenset({"worker", "implement", "builder"})
DELIVERY_ROLES = frozenset({"delivery", "operator"})
KNOWN_ROLES = READ_ONLY_ROLES | BUILDER_ROLES | DELIVERY_ROLES
_GITHUB_TOKEN_KEYS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "VERDICT_GITHUB_TOKEN",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GH_CONFIG_DIR",
    }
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
# Allowlist: an unlisted verb (or an alias) may rewrite refs, so it refuses.
_GIT_READ_VERBS = frozenset(
    {
        "blame",
        "cat-file",
        "describe",
        "diff",
        "diff-tree",
        "for-each-ref",
        "grep",
        "log",
        "ls-files",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "version",
    }
)
_GIT_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--exec-path",
    }
)
_SHELL_BINARIES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_WRAPPER_BINARIES = frozenset({"env", "timeout", "nice", "nohup", "stdbuf", "time"})
# These run another command in ways not parsed here, so the whole command refuses.
_OPAQUE_LAUNCHERS = frozenset(
    {
        ".",
        "builtin",
        "chroot",
        "command",
        "doas",
        "eval",
        "exec",
        "find",
        "flock",
        "ionice",
        "parallel",
        "script",
        "setsid",
        "source",
        "strace",
        "sudo",
        "unshare",
        "watch",
        "xargs",
    }
)
_INTERPRETERS = ("python", "perl", "ruby", "node", "php")
_INLINE_CODE_FLAGS = ("-c", "-e", "-E", "-p", "-r", "--eval", "--print")
_CHAIN_TOKENS = frozenset({"&&", "||", ";", "|", "&"})
_GH_API_BODY_FLAGS = frozenset({"-f", "--raw-field", "-F", "--field", "--input"})
_CURL_BODY_FLAGS = frozenset(
    {
        "-d",
        "--data",
        "--data-raw",
        "--data-binary",
        "--data-urlencode",
        "--data-ascii",
        "--json",
        "-F",
        "--form",
        "--form-string",
        "-T",
        "--upload-file",
        "--post-data",
        "--post-file",
        "--body-data",
        "--body-file",
    }
)
_GITHUB_WRITE_PATH_PARTS = frozenset({"merge", "reviews", "labels"})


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

    Unknown or empty commands fail closed (treated as mutating). Wrappers,
    shells and chained commands are unwrapped; an unparseable wrapper mutates.
    """
    commands = _expand_commands(command)
    if not commands:
        return True
    return any(_simple_command_mutates(item) for item in commands)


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


def _expand_commands(command: Sequence[str] | str | None) -> list[list[str]]:
    if isinstance(command, str):
        if any(marker in command for marker in ("$(", "`", "<(", ">(")):
            return []
        if _has_unquoted_chain(command):
            parts = _split_shell_chain(command)
            if parts is None:
                return []
            if len(parts) > 1 or (parts and parts[0] != command.strip()):
                expanded: list[list[str]] = []
                for part in parts:
                    expanded.extend(_expand_commands(part))
                return expanded
        tokens = _tokens(command)
    else:
        tokens = _tokens(command)
        if any(token in _CHAIN_TOKENS for token in tokens):
            return _split_token_chain(tokens)
    if not tokens:
        return []
    tokens = _strip_shell_prefix(tokens)
    if not tokens:
        return []
    binary = Path(tokens[0]).name.lower()
    if binary in _OPAQUE_LAUNCHERS or _runs_inline_code(binary, tokens[1:]):
        return []
    if binary in _SHELL_BINARIES:
        if "-c" not in tokens:
            return []
        index = tokens.index("-c")
        if index + 1 >= len(tokens):
            return []
        # Recurse on the raw -c string so unspaced ; / && / & stay visible.
        return _expand_commands(tokens[index + 1])
    unwrapped = _unwrap_tokens(tokens)
    if unwrapped is None:
        return []
    if unwrapped is not tokens and unwrapped != tokens:
        return _expand_commands(unwrapped)
    return [unwrapped]


def _strip_shell_prefix(tokens: Sequence[str]) -> list[str]:
    """Drop grouping (``(``, ``{``), negation and ``NAME=value`` before the command."""
    words = list(tokens)
    while words:
        first = words[0]
        name, separator, _value = first.partition("=")
        if first in {"{", "!", "("} or (separator and name.isidentifier()):
            words.pop(0)
        elif first.startswith("("):
            words[0] = first.lstrip("(")
        else:
            break
    if words:
        words[0] = words[0].rstrip(")")
    return [word for word in words if word]


def _runs_inline_code(binary: str, arguments: Sequence[str]) -> bool:
    return binary.startswith(_INTERPRETERS) and any(
        argument.startswith(_INLINE_CODE_FLAGS) for argument in arguments
    )


def _has_unquoted_chain(command: str) -> bool:
    return any(marker in command for marker in ("&&", "||", ";", "|", "&", "\n", "\r"))


def _split_shell_chain(command: str) -> list[str] | None:
    parts: list[str] = []
    buf: list[str] = []
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote:
            buf.append(char)
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            buf.append(char)
            index += 1
            continue
        if command.startswith("&&", index) or command.startswith("||", index):
            parts.append("".join(buf).strip())
            buf = []
            index += 2
            continue
        if char in {";", "|", "&", "\n", "\r"}:
            parts.append("".join(buf).strip())
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    if quote:
        return None
    parts.append("".join(buf).strip())
    return [part for part in parts if part]


def _split_token_chain(tokens: Sequence[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _CHAIN_TOKENS:
            if current:
                groups.extend(_expand_commands(current))
                current = []
            continue
        current.append(token)
    if current:
        groups.extend(_expand_commands(current))
    return groups


def _unwrap_tokens(tokens: Sequence[str]) -> list[str] | None:
    words = list(tokens)
    if not words:
        return []
    binary = Path(words[0]).name.lower()
    if binary == "env":
        index = 1
        while index < len(words) and (
            words[index].startswith("-")
            or ("=" in words[index] and not words[index].startswith("-"))
        ):
            if words[index] == "--":
                index += 1
                break
            if words[index].startswith(("-S", "--split-string")):
                return None  # env re-parses this string as a command line
            if words[index] in {"-u", "--unset", "-C", "--chdir"}:
                index += 2
                continue
            index += 1
        return words[index:]
    if binary == "timeout":
        index = 1
        while index < len(words) and words[index].startswith("-"):
            if words[index] in {"-k", "--kill-after", "-s", "--signal"}:
                index += 2
                continue
            index += 1
        if index < len(words):
            index += 1
        return words[index:]
    if binary == "nice":
        index = 1
        while index < len(words) and words[index].startswith("-"):
            if words[index] in {"-n", "--adjustment"}:
                index += 2
                continue
            index += 1
        return words[index:]
    if binary in _WRAPPER_BINARIES:
        index = 1
        while index < len(words) and words[index].startswith("-"):
            index += 1
        return words[index:]
    return words


def _simple_command_mutates(tokens: Sequence[str]) -> bool:
    if not tokens:
        return True
    raw_binary = Path(tokens[0]).name.lower()
    try:
        resolved_binary = Path(tokens[0]).resolve().name.lower()
    except OSError:
        resolved_binary = raw_binary
    binaries = {raw_binary, resolved_binary}
    if binaries & {"gh", "gh.exe"}:
        return _gh_mutates(tokens[1:])
    if binaries & {"git", "git.exe"}:
        return _git_mutates(tokens[1:])
    if binaries & {"curl", "curl.exe", "wget"}:
        return _http_mutates(tokens)
    if _github_urls(tokens):
        return _http_mutates(tokens)
    return False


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
    if words[0].lower() == "api":
        return _gh_api_mutates(words[1:])
    verb = words[0].lower()
    action = words[1].lower() if len(words) > 1 else ""
    pair = (verb, action) if action else (verb,)
    return not (pair in _GH_READ_PAIRS or (verb,) in _GH_READ_PAIRS)


def _gh_api_mutates(tokens: Sequence[str]) -> bool:
    method = "GET"
    saw_body = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-X", "--method"}:
            if index + 1 >= len(tokens) or not tokens[index + 1].strip():
                return True
            method = tokens[index + 1].upper()
            index += 2
            continue
        if token.startswith("--method="):
            method = token.split("=", 1)[1].upper() or method
        elif token.startswith("-X") and token != "-X":
            method = token[2:].upper() or method
        if token in _GH_API_BODY_FLAGS or token.startswith("--input="):
            saw_body = True
        if any(token.startswith(f"{flag}=") for flag in ("--field", "--raw-field", "--input")):
            saw_body = True
        if (token.startswith("-f") and token != "-f") or (token.startswith("-F") and token != "-F"):
            saw_body = True
        index += 1
    if method not in _HTTP_READ_METHODS:
        return True
    return saw_body


def _git_subcommand(tokens: Sequence[str]) -> str:
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _GIT_GLOBAL_VALUE_FLAGS:
            index += 2
            continue
        if any(
            token.startswith(f"{flag}=")
            for flag in _GIT_GLOBAL_VALUE_FLAGS
            if flag.startswith("--")
        ):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.lower()
    return ""


def _git_mutates(tokens: Sequence[str]) -> bool:
    for idx, token in enumerate(tokens):
        if token == "-c" and idx + 1 < len(tokens) and tokens[idx + 1].startswith("alias."):
            return True
        if token.startswith("-calias.") or token.startswith("--config-env=alias."):
            return True
    verb = _git_subcommand(tokens)
    if not verb:
        return True
    return verb not in _GIT_READ_VERBS


def _read_only_git_write(command: Sequence[str] | str | None) -> bool:
    for tokens in _expand_commands(command):
        if (
            tokens
            and Path(tokens[0]).name.lower() in {"git", "git.exe"}
            and _git_mutates(tokens[1:])
        ):
            return True
    return False


def _github_host(hostname: str | None) -> bool:
    host = (hostname or "").lower()
    return host == "api.github.com" or host == "github.com" or host.endswith(".github.com")


def _github_urls(tokens: Sequence[str]) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for token in tokens:
        if "://" not in token:
            continue
        parsed = urlparse(token)
        if _github_host(parsed.hostname):
            found.append(((parsed.hostname or "").lower(), parsed.path or ""))
    return tuple(found)


def _http_method(tokens: Sequence[str]) -> str:
    method = "GET"
    index = 0
    while index < len(tokens):
        token = tokens[index]
        upper = token.upper()
        if token in {"-X", "--request", "--method"} or upper in {"-X", "--REQUEST", "--METHOD"}:
            if index + 1 < len(tokens):
                method = tokens[index + 1].upper()
            index += 2
            continue
        if token.startswith("-X") and token != "-X":
            method = token[2:].upper() or method
        if token.startswith("--request=") or token.startswith("--method="):
            method = token.split("=", 1)[1].upper() or method
        index += 1
    return method


def _http_has_body(tokens: Sequence[str]) -> bool:
    for token in tokens:
        if token in _CURL_BODY_FLAGS:
            return True
        if token.startswith("--data") or token.startswith("--form") or token.startswith("--json"):
            return True
        if token.startswith("-d") and token != "-d":
            return True
        if token.startswith("-F") and token != "-F":
            return True
        if token.startswith("-T") and token != "-T":
            return True
    return False


def _http_mutates(tokens: Sequence[str]) -> bool:
    method = _http_method(tokens)
    if method not in _HTTP_READ_METHODS or _http_has_body(tokens):
        return True
    for _host, path in _github_urls(tokens):
        parts = {part.lower() for part in path.split("/") if part}
        if parts & _GITHUB_WRITE_PATH_PARTS:
            return True
    return False
