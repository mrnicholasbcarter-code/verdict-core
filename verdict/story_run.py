"""Production entry point for the durable story lifecycle controller.

This module wires the controller into an action. The orchestration start port is
intentionally fail-closed until the concrete story-run adapter is wired; the
lifecycle itself must not guess a run or advance past an unconfirmed start.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from verdict.intake import IntakeExpectation, recheck_eligibility, verify_intake
from verdict.repository_identity import resolve_repository
from verdict.story_lifecycle.controller import Ports


class StoryStartUnwiredError(RuntimeError):
    """Raised when a durable run start has no production adapter."""


@dataclass(frozen=True)
class StartedRun:
    outcome: str
    reason: str | None = None


class _IntakePort:
    """Adapter over the shared intake API; never reads intake files directly."""

    def __init__(self, *, repository: str, issue: int, home: Path, root: Path) -> None:
        self.repository = repository
        self.issue = issue
        self.home = home
        self.root = root

    def verify_intake(self, repository: str, issue: int) -> Mapping[str, Any]:
        return cast(Mapping[str, Any], verify_intake(repository, issue, self.home))

    def recheck_eligibility(
        self, expected: Mapping[str, Any], authorize: Callable[[], Any]
    ) -> Mapping[str, Any]:
        expectation = IntakeExpectation(
            seq=int(expected["seq"]), digest=str(expected["content_digest"])
        )

        def _authorize(confirmed: Any) -> Any:
            return authorize()

        result = recheck_eligibility(
            self.repository,
            self.issue,
            home=self.home,
            root=self.root,
            expected=expectation,
            authorize=_authorize,
        )
        if result.status == "eligible":
            return {"status": "accepted", "entry": result.entry}
        return {"status": result.status, "detail": result.detail}


def _start_run(story_id: str) -> StartedRun:
    raise StoryStartUnwiredError(f"no production orchestration adapter for story run {story_id!r}")


def build_ports(issue: int, *, home: Path, root: Path) -> Ports:
    """Build the controller ports for one issue without starting a run."""
    identity = resolve_repository(root)
    return Ports(
        intake=_IntakePort(  # type: ignore[arg-type]
            repository=identity.repository, issue=issue, home=home, root=root
        ),
        home=home,
        start_run=_start_run,
        resolver=resolve_repository,
    )
