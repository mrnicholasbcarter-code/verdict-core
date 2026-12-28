"""L0/L1/L2 progressive disclosure inside a worker token budget."""

from __future__ import annotations

from collections.abc import Sequence

from verdict.context_pack import estimate_tokens
from verdict.providers.protocol import ProviderHit
from verdict.providers.sha import tag_source_sha

DisclosureLevel = str  # "L0" | "L1" | "L2"


def hit_content(hit: ProviderHit, level: DisclosureLevel) -> str:
    if level == "L2":
        body = hit.content_l2 or hit.content_l1 or hit.content_l0
    elif level == "L1":
        body = hit.content_l1 or hit.content_l0
    else:
        body = hit.content_l0
    return tag_source_sha(body, hit.source_sha)


def disclose_hits(
    hits: Sequence[ProviderHit], *, token_budget: int
) -> tuple[tuple[ProviderHit, DisclosureLevel, str], ...]:
    """Fit hits into ``token_budget`` by starting at L0 and upgrading while space remains.

    Required/shared-core keys are disclosed first. Remaining budget upgrades
    earlier hits from L0 to L1 and then L2 before later hits consume space.
    """
    if token_budget < 1 or not hits:
        return ()
    ordered = sorted(
        hits,
        key=lambda hit: (
            0 if hit.key.startswith("required:") else 1 if hit.key.startswith("upstream:") else 2,
            hit.provider_id,
            hit.key,
        ),
    )
    chosen: list[tuple[ProviderHit, DisclosureLevel, str]] = []
    used = 0
    for hit in ordered:
        content = hit_content(hit, "L0")
        cost = estimate_tokens(content)
        if used + cost > token_budget and chosen:
            continue
        if used + cost > token_budget and not chosen:
            # Always keep at least the first required/highest-priority L0 slice
            # when a single unit is larger than the budget; the compiler still
            # enforces the hard pack budget afterwards.
            chosen.append((hit, "L0", content))
            used += cost
            break
        chosen.append((hit, "L0", content))
        used += cost

    def _upgrade(target: DisclosureLevel) -> None:
        nonlocal used
        for index, (hit, level, content) in enumerate(chosen):
            if level == target:
                continue
            if target == "L2" and level != "L1":
                continue
            upgraded = hit_content(hit, target)
            delta = estimate_tokens(upgraded) - estimate_tokens(content)
            if delta <= 0:
                chosen[index] = (hit, target, upgraded)
                continue
            if used + delta > token_budget:
                continue
            chosen[index] = (hit, target, upgraded)
            used += delta

    _upgrade("L1")
    _upgrade("L2")
    return tuple(chosen)
