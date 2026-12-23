"""Offline GitHub identity from Git's effective origin destinations."""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections.abc import Callable, Sequence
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
        slug = self.repository.lower()
        suffix = hashlib.sha256(f"github.com/{slug}".encode()).hexdigest()[:12]
        return f"{slug.replace('/', '-')}-{suffix}"


def parse_github_remote(url: str) -> tuple[str | None, bool]:
    """Return only a safe slug and credential flag, never the raw authority."""
    scheme, sep, rest = url.partition("://")
    if sep:
        scheme = scheme.lower()
        authority = re.split(r"[/#?]", rest, maxsplit=1)[0]
        path = rest[len(authority) :].removeprefix("/")
    else:
        scheme = "ssh"
        authority, _, path = url.partition(":")
    user, at, host = authority.rpartition("@")
    credential = bool(at) and not (scheme == "ssh" and user == "git")
    if scheme not in {"http", "https", "ssh"} or host.lower() not in {
        "github.com",
        "www.github.com",
    }:
        return None, credential
    path = path.removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", path) or any(
        part in {".", ".."} for part in path.split("/")
    ):
        return None, credential
    return path, credential


def _git_root(root: Path) -> Path:
    """Resolve the actual git repository root from any path within the worktree."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=False,
            cwd=root,
            capture_output=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout:
            # Git prints one record-terminating newline. Preserve every other
            # character: worktree paths may legitimately end in whitespace.
            return Path(result.stdout.decode().removesuffix("\n"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("origin_unresolved") from exc
    raise ValueError("origin_unresolved")


def resolve_repository(
    root: Path, *, runner: Callable[[Sequence[str], Path], Any] | None = None
) -> RepositoryIdentity:
    """Read both directions even on failure so credentials take precedence."""
    if not root.is_absolute():
        raise ValueError("origin_unresolved")
    slugs = []
    missing = False
    for flags in ([], ["--push"]):
        try:
            args = ["git", "remote", "get-url", *flags, "--all", "origin"]
            if runner is None:
                result = subprocess.run(
                    args, check=False, cwd=root, capture_output=True, timeout=10
                )
                output = result.stdout.decode("utf-8", "replace")
            else:
                result = runner(args, root)
                output = result.stdout
        except (OSError, subprocess.TimeoutExpired):
            missing = True
            continue
        if result.returncode or not output:
            missing = True
            continue
        urls = output.removesuffix("\n").split("\n")
        for url in urls:
            slug, credential = parse_github_remote(url)
            if credential:
                raise ValueError("origin_credentials_in_url")
            slugs.append(slug)
    if missing:
        raise ValueError("origin_unresolved")
    if len(slugs) != 2 or not slugs[0] or not slugs[1] or slugs[0].lower() != slugs[1].lower():
        raise ValueError("origin_ambiguous")
    owner, name = slugs[0].split("/")
    actual_root = _git_root(root)
    return RepositoryIdentity(actual_root, owner, name)
