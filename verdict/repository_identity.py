"""Offline GitHub identity from Git's effective origin destinations."""

from __future__ import annotations

import hashlib
import re
import subprocess
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class RepositoryIdentity:
    root: Path
    owner: str
    name: str

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def key(self) -> str:
        return _key(self.repository)


def _key(repository: str) -> str:
    slug = repository.lower()
    suffix = hashlib.sha256(f"github.com/{slug}".encode()).hexdigest()[:12]
    return f"{slug.replace('/', '-')}-{suffix}"


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def same_repository(a: str, b: str) -> bool:
    """ASCII-only case-insensitive comparison; never Unicode-folds characters."""
    return bool(a and b) and a.translate(_ASCII_LOWER) == b.translate(_ASCII_LOWER)


class OriginResolutionError(ValueError):
    def __init__(self, code: str):
        if code not in {
            "origin_credentials_in_url",
            "origin_unresolved",
            "origin_ambiguous",
            "origin_changed",
        }:
            code = "origin_unresolved"
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True, slots=True)
class OriginResolution:
    repository: str
    owner: str
    name: str
    key: str


def parse_github_remote(url: str) -> tuple[str | None, bool]:
    """Return only a safe slug and credential flag; credential detection precedes host checks."""
    scheme, sep, rest = url.partition("://")
    scheme = scheme.lower() if sep else "ssh"
    if sep:
        authority = re.split(r"[/#?]", rest, maxsplit=1)[0]
        tail = rest[len(authority) :]
        userinfo, at, host = authority.rpartition("@")
        credential = bool(at) and (scheme != "ssh" or userinfo != "git" or ":" in userinfo)
        if scheme not in {"http", "https", "ssh"}:
            return None, False
        if host.lower() not in {"github.com", "www.github.com"}:
            return None, credential
        if not tail.startswith("/"):
            return None, credential
        path = tail[1:]
    else:
        userinfo, at, remainder = url.partition("@")
        host, colon, path = remainder.partition(":") if at else url.partition(":")
        credential = bool(at) and userinfo != "git"
        if not colon:
            return None, credential
        if host.lower() not in {"github.com", "www.github.com"}:
            return None, credential
    if credential:
        return None, True
    if "?" in path or "#" in path or "\\" in path or any(c.isspace() for c in path):
        return None, False
    if path.endswith("/"):
        path = path[:-1]
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or any(
        not re.fullmatch(r"[A-Za-z0-9._-]+", x) or x in {".", ".."} for x in parts
    ):
        return None, False
    return path, False


def _invoke_runner(
    runner: Callable[..., Any] | None, argv: list[str], cwd: Path, env: Mapping[str, str] | None
) -> Any:
    if runner is None:
        return subprocess.run(argv, check=False, cwd=cwd, env=env, capture_output=True, timeout=10)
    import inspect

    params = inspect.signature(runner).parameters
    return runner(argv, cwd, env=env) if "env" in params else runner(argv, cwd)


def _resolve(
    root: Path, runner: Callable[..., Any] | None, env: Mapping[str, str] | None
) -> OriginResolution:
    if not root.is_absolute():
        raise OriginResolutionError("origin_unresolved")
    outputs: list[tuple[Any, str]] = []
    for flags in ([], ["--push"]):
        argv = ["git", "remote", "get-url", *flags, "--all", "origin"]
        try:
            result = _invoke_runner(runner, argv, root, env)
            raw = result.stdout
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
            outputs.append((result, text))
        except Exception:
            outputs.append((None, ""))
    parsed: list[list[str | None]] = [[], []]
    errors: list[bool] = []
    for i, (result, output) in enumerate(outputs):
        urls = output.rstrip("\n").split("\n") if output else []
        for url in urls:
            slug, credential = parse_github_remote(url)
            if credential:
                raise OriginResolutionError("origin_credentials_in_url")
            parsed[i].append(slug)
        errors.append(result is None or result.returncode != 0 or not urls)
    if any(errors):
        raise OriginResolutionError("origin_unresolved")
    if any(len(x) != 1 or x[0] is None for x in parsed):
        raise OriginResolutionError("origin_ambiguous")
    fetch, push = parsed[0][0], parsed[1][0]
    if fetch is None or push is None or not same_repository(fetch, push):
        raise OriginResolutionError("origin_ambiguous")
    owner, name = fetch.split("/")
    repository = f"{owner}/{name}"
    return OriginResolution(repository, owner, name, _key(repository))


def resolve_origin(
    root: Path, *, runner: Callable[..., Any] | None = None, env: Mapping[str, str] | None = None
) -> OriginResolution:
    return _resolve(root, runner, env)


def _git_root(root: Path) -> Path:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=False,
            cwd=root,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OriginResolutionError("origin_unresolved") from exc
    if result.returncode or not result.stdout:
        raise OriginResolutionError("origin_unresolved")
    return Path(result.stdout.decode().removesuffix("\n"))


def resolve_repository(
    root: Path, *, runner: Callable[[Sequence[str], Path], Any] | None = None
) -> RepositoryIdentity:
    result = resolve_origin(root, runner=runner)
    return RepositoryIdentity(_git_root(root), result.owner, result.name)


def verify_push_destination(
    root: Path,
    expected_repository: str,
    *,
    runner: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    result = resolve_origin(root, runner=runner, env=env)
    if not same_repository(result.repository, expected_repository):
        raise OriginResolutionError("origin_changed")
    return result.repository


@dataclass(frozen=True, slots=True)
class DiagnosticClassification:
    text: str
    checked: bool
    matched: frozenset[int | str]
    withheld: bool
    label: str = ""

    @property
    def matched_set(self) -> frozenset[int | str]:
        return self.matched


def _check_1(text: str) -> set[int | str]:
    return {1} if "://" in text else set()


def _check_2(text: str) -> set[int | str]:
    return (
        {2}
        if any("@" in token and (":" in token or "/" in token) for token in text.split())
        else set()
    )


def _check_3(text: str) -> set[int | str]:
    return (
        {3}
        if any(
            ("?" in token or "#" in token) and (":" in token or "/" in token)
            for token in text.split()
        )
        else set()
    )


def _check_4(text: str) -> set[int | str]:
    lowered = text.lower()
    words = (
        "authorization",
        "bearer",
        "token",
        "passwd",
        "password",
        "secret",
        "credential",
        "apikey",
        "api_key",
    )
    matched: set[int | str] = {word for word in words if word in lowered}
    for header in ("set-cookie", "x-api-key", "cookie"):
        if re.search(r"(?i)(?:^|\s)" + re.escape(header) + r":", text):
            matched.add(header)
    return matched


def _check_5(text: str) -> set[int | str]:
    return {5} if re.search(r"(?<![A-Za-z0-9_])[A-Z0-9_]+=", text) else set()


def _check_6(text: str) -> set[int | str]:
    return (
        {6}
        if any(
            ":" in token and "@" in token and any(char in token for char in "'\"`")
            for token in text.split()
        )
        else set()
    )


def _check_7(text: str) -> set[int | str]:
    if re.search(r"(?<![A-Za-z0-9])(?:ghp_|github_pat_|sk-)", text):
        return {7}
    return set()


def classify_diagnostic(
    text: str | bytes,
    *,
    command: str,
    exit_code: int | None = None,
    timed_out: bool = False,
    signaled: bool = False,
    complete: bool = True,
    max_bytes: int | None = None,
) -> DiagnosticClassification:
    """Classify an entire diagnostic stream; suspect or unchecked text is withheld."""
    code = (
        str(exit_code)
        if exit_code is not None
        else "timeout"
        if timed_out
        else "signal"
        if signaled
        else "unknown"
    )
    label = f"diagnostic withheld (command: {command}, exit: {code})"
    try:
        raw = text if isinstance(text, bytes) else text.encode("utf-8", "strict")
        if not complete or (max_bytes is not None and len(raw) > max_bytes):
            return DiagnosticClassification(label, False, frozenset(), True, label)
        decoded = raw.decode("utf-8", "strict")
        scanned = "".join(char for char in decoded if unicodedata.category(char) != "Cf")
        checks = (_check_1, _check_2, _check_3, _check_4, _check_5, _check_6, _check_7)
        matched: set[int | str] = set()
        for check in checks:
            matched.update(check(scanned))
        frozen = frozenset(matched)
        return DiagnosticClassification(
            label if matched else decoded, True, frozen, bool(matched), label
        )
    except Exception:
        return DiagnosticClassification(label, False, frozenset(), True, label)


def tail_of(result: DiagnosticClassification, max_chars: int, *, label: str = "") -> str:
    """Cut a tail only after classification has established the text is clean."""
    if result.withheld:
        return result.text
    if not result.checked:
        return label or result.label or "diagnostic withheld"
    return result.text[-max_chars:] if max_chars else ""
