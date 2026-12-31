"""Which variation of Verdict an attempt was about to run with (#1591).

``build_exposure`` turns the effective dispatch settings into the ``exposure`` event the
runtime commits just before it calls a worker. The event is evidence of intent only: it
does not prove that a request reached a provider, cost anything or succeeded.

Every value is a recorded identifier, a number or a ``sha256:`` digest. A setting Verdict
cannot name is ``unknown``. A value that could carry other text is refused, so the caller
stops before recording and sending.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

EXPOSURE_EVENT = "exposure"
UNKNOWN = "unknown"

#: The exposure fields copied to the attempt ledger, all optional on a row.
LINEAGE_FIELDS = (
    "variant_set",
    "variant_digest",
    "verdict_version",
    "work_base",
    "experiment_id",
    "arm",
)

#: Settings recorded as they are: short identifiers, never free text.
_IDENTIFIERS = ("route", "executor", "executor_version")
#: Settings recorded as numbers.
_NUMBERS = ("capability_tier", "context_budget_bytes")
#: Settings recorded only as a digest.
_DIGESTS = ("policy", "context_strategy", "prompt", "repo_gates", "verification_command", "tools")
VARIANT_AXES = frozenset((*_IDENTIFIERS, *_NUMBERS, *_DIGESTS))

_IDENTIFIER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._:/@+\-]{0,199}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class UnsafeExposureError(ValueError):
    """The exposure would hold something other than an identifier, a number or a digest."""


def canonical_digest(value: Any) -> str:
    """``sha256:`` plus the digest of compact, key-sorted, unescaped UTF-8 JSON."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def builder_identity(*builders: Callable[..., Any]) -> str | None:
    """The identity a prompt builder declares: a digest of its own source, never of a prompt.

    None when the source is unavailable; the exposure then says ``unknown``.
    """
    try:
        return canonical_digest([inspect.getsource(builder) for builder in builders])
    except (OSError, TypeError):
        return None


def _checked(axis: str, value: Any) -> str | int:
    if value is None or value == UNKNOWN:
        return UNKNOWN
    if axis in _NUMBERS:
        if type(value) is int and value >= 0:
            return value
    elif isinstance(value, str):
        pattern = _IDENTIFIER if axis in _IDENTIFIERS else _DIGEST
        if pattern.fullmatch(value):
            return value
    # The value itself stays out of the message: it may be what must not be recorded.
    raise UnsafeExposureError(f"{axis} is not a recordable identity")


def _revision(value: str | None) -> str:
    return value if isinstance(value, str) and _REVISION.fullmatch(value) else UNKNOWN


def build_exposure(
    settings: Mapping[str, Any],
    *,
    attempt: int,
    verdict_revision: str | None,
    work_base: str | None,
) -> dict[str, Any]:
    """The data of one ``exposure`` event. Raises :class:`UnsafeExposureError` before anything is kept."""
    if set(settings) != VARIANT_AXES:
        raise UnsafeExposureError("the settings do not match the recorded axes")
    variant_set = {axis: _checked(axis, settings[axis]) for axis in sorted(VARIANT_AXES)}
    return {
        "attempt": attempt,
        "variant_set": variant_set,
        "variant_digest": canonical_digest(variant_set),
        "verdict_version": _revision(verdict_revision),
        "work_base": _revision(work_base),
        "experiment_id": None,
        "arm": None,
    }
