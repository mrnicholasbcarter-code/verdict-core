"""Limits a new story gets from its verified size label, fixed when it is first bound."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .budget import RECOVERY_COUNTERS
from .ledger import StageEntry

#: size label (None when unlabelled) -> (draft revisions, execution attempts).
_RUNWAY: dict[str | None, tuple[int, int]] = {
    "size:XS": (3, 8),
    "size:S": (5, 15),
    "size:M": (8, 25),
    "size:L": (12, 40),
    None: (5, 25),
}
_STORY_WALL_SECONDS = 48 * 3600.0


@dataclass(frozen=True, slots=True)
class DraftLimits:
    """Bounds on design drafting. ``per_story`` makes calls and seconds span every attempt."""

    attempts: int
    revisions: int
    calls: int
    wall_seconds: float
    per_story: bool = True

    def fields(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k != "per_story"}


#: What a story bound before sized limits existed keeps for the rest of its life.
LEGACY_DRAFT_LIMITS = DraftLimits(3, 2, 8, 2400.0, per_story=False)


@dataclass(frozen=True, slots=True)
class StoryPolicy:
    draft: DraftLimits
    ceilings: Mapping[str, int] = field(default_factory=dict)
    wall_seconds: float = _STORY_WALL_SECONDS


def story_size(labels: Sequence[str]) -> str | None:
    """Return the one known size label, or None when there is none. Refuse anything else."""
    sizes = {label.strip().casefold() for label in labels}
    sizes = {label for label in sizes if label.startswith("size:")}
    if not sizes:
        return None
    if "size:xl" in sizes:
        raise ValueError("needs_splitting")
    known = {name.casefold(): name for name in _RUNWAY if name is not None}
    if len(sizes) != 1 or not sizes <= known.keys():
        raise ValueError("ambiguous_size")
    return known[sizes.pop()]


def story_policy(accepted: Mapping[str, Any]) -> StoryPolicy:
    """Derive a new story's limits from its verified intake decision."""
    labels = accepted.get("labels")
    if not isinstance(labels, (list, tuple)) or any(not isinstance(x, str) for x in labels):
        raise ValueError("intake_malformed")
    revisions, execute = _RUNWAY[story_size(labels)]
    return StoryPolicy(
        DraftLimits(attempts=10, revisions=revisions, calls=24, wall_seconds=7200.0),
        {"specify": 10, "execute": execute, **dict(RECOVERY_COUNTERS.values())},
    )


def bound_draft_limits(entries: Sequence[StageEntry]) -> DraftLimits:
    """Read the limits a story was bound with, never the current defaults."""
    bound = next((entry for entry in entries if entry.kind == "story_bound"), None)
    if bound is None:
        raise ValueError("missing_story_bound")
    if "draft" not in bound.fields:
        return LEGACY_DRAFT_LIMITS
    raw = bound.fields["draft"]
    counts = ("attempts", "revisions", "calls")
    if (
        not isinstance(raw, dict)
        or raw.keys() != {*counts, "wall_seconds"}
        or any(type(raw[name]) is not int or raw[name] < 1 for name in counts)
        or type(raw["wall_seconds"]) not in (int, float)
        or not 0 < raw["wall_seconds"] < float("inf")
    ):
        raise ValueError("invalid_draft_limits")
    return DraftLimits(**raw)
