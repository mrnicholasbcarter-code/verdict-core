"""Repair command labels for existing doctor findings; never runs a repair.

Diagnosis remains in doctor_diagnostics. Unknown findings lead to a mutation-free
setup review, rather than a guessed provider install or a claimed repair.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence

PROBLEM_STATES = frozenset(
    {
        "failed",
        "error",
        "blocked",
        "missing",
        "partial",
        "degraded",
        "warn",
        "warning",
        "unhealthy",
        "unreachable",
        "unknown",
        "auth_failed",
        "not_installed",
        "not-configured",
        "uncovered",
    }
)


#: A row that names its own repair (``...; repair: <command>``) gets exactly that command.
_EXPLICIT_REPAIR = re.compile(r"\brepair: ((?:verdict|systemctl|journalctl|export|cp) [^;]+)")

#: A structured repair the collector attached to a finding (never parsed out of free text).
REMOVE_INDEX_LOCK = "remove_index_lock"


def index_lock_removal_command(path: object) -> str | None:
    """``rm -- <path>`` for an ``index.lock`` path, or None when the path is not trusted.

    The path must be a normalized absolute POSIX path of a file named ``index.lock`` with
    no control characters. Anything else, such as a relative path, ``..`` or a name with a
    newline, gets no command. The path is quoted with ``shlex.quote``.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None
    if posixpath.normpath(path) != path or posixpath.basename(path) != "index.lock":
        return None
    return f"rm -- {shlex.quote(path)}"


def structured_repair(finding: str, repairs: Sequence[Mapping[str, object]] | None) -> str | None:
    """The command for ``finding`` from a repair record the collector attached, else None.

    ``repairs`` come from the doctor collector, never from finding text. A removal command
    is built only from a record that names this exact finding, from a validated path.
    """
    for repair in repairs or ():
        if repair.get("kind") == REMOVE_INDEX_LOCK and repair.get("finding") == finding:
            command = index_lock_removal_command(repair.get("path"))
            if command is not None:
                return command
    return None


def repair_command(finding: str) -> str:
    """Return a safe, registered next-step command for a reported finding."""
    explicit = _EXPLICIT_REPAIR.search(finding)
    if explicit:
        return explicit.group(1).strip().rstrip(".")
    lowered = finding.lower()
    if lowered.startswith("github_delivery "):
        return "gh auth login"
    if "OMNIROUTE_MANAGEMENT_TOKEN" in finding and any(
        word in lowered for word in ("rejected", "forbidden")
    ):
        return "verdict credentials set OMNIROUTE_MANAGEMENT_TOKEN --stdin"
    credential = re.search(r"\b([A-Z][A-Z0-9_]*(?:API_KEY|BASE_URL|AUTH_TOKEN))\b", finding)
    if credential and any(
        word in lowered
        for word in ("missing", "invalid", "not set", "auth", "credential", "format")
    ):
        return f"verdict credentials set {credential.group(1)}"
    if "live acceptance" in lowered:
        return "verdict acceptance status"
    if any(word in lowered for word in ("gateway", "omniroute", "host url")):
        return "verdict detect"
    if any(
        word in lowered
        for word in (
            "schema_version",
            "older verdict",
            "config.yaml",
            "missing_memory_db",
            "missing_mcp_config",
        )
    ):
        return "verdict doctor --fix"
    if any(word in lowered for word in ("configuration", "verdict.yaml", "primary model", "yaml")):
        return "verdict setup"
    if "credential" in lowered or "api key" in lowered or "auth" in lowered:
        return "verdict setup credentials"
    if "duplicate node" in lowered:
        return "verdict doctor --fix"
    return "verdict setup --recommended"
