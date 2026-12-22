"""Deterministic story-stage advancement over injected service ports."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from verdict.repository_identity import RepositoryIdentity, resolve_repository
from verdict.story_lifecycle.binding import BindingStore, IntakeGate, IntakePort, bind_first_run
from verdict.story_lifecycle.lease import StoryLease
from verdict.story_lifecycle.ledger import StageLedger
from verdict.story_lifecycle.machine import (
    NotInstalled,
    StoryEvent,
    StoryState,
    block_not_installed,
    transition,
)
from verdict.story_lifecycle.repository import repository_state_dir
from verdict.story_lifecycle.research import ResearchBasis


@dataclass(frozen=True, slots=True)
class StoryResult:
    state: StoryState
    story_id: str


@dataclass(frozen=True, slots=True)
class Ports:
    """External services used by lifecycle advancement."""

    intake: IntakePort
    home: Path
    start_run: Callable[[str], Any]
    runner: Callable[..., Any] = subprocess.run
    resolver: Callable[..., RepositoryIdentity] = resolve_repository
    specify: object = field(default_factory=lambda: NotInstalled("specify"))


def advance(repository: Path, issue: int, *, ports: Ports) -> StoryResult:
    """Advance one durable stage, failing closed at the first unwired service."""
    identity = ports.resolver(repository)
    state_home = repository_state_dir(repository, home=ports.home, resolver=ports.resolver)
    intake = IntakeGate(ports.intake)
    accepted = intake.accept(identity.repository, issue)
    digest = str(accepted["content_digest"])
    story_id = f"story-{issue}-{digest[:12]}"
    ledger = StageLedger(state_home, story_id)
    with StoryLease.acquire(ledger, ttl_seconds=30) as lease:
        bound = bind_first_run(
            intake,
            BindingStore(state_home, identity.repository, issue, digest),
            ledger,
            repository=identity.repository,
            issue=issue,
            fence=lease.fence,
            start_run=ports.start_run,
            lease=lease,
        )
        if bound.get("story_id") != story_id:
            raise ValueError("binding_conflict")
        entries = ledger.fold()
        state = _state(entries)
        if state in {StoryState.BLOCKED, StoryState.CANCELLED, StoryState.FAILED, StoryState.DONE}:
            return StoryResult(state, story_id)
        failed_start = any(
            entry.kind == "outcome"
            and entry.fields.get("status") == "failed"
            and any(
                intent.kind == "intent"
                and intent.fields.get("effect_kind") == "run_start"
                and intent.fields.get("effect_id") == entry.fields.get("effect_id")
                for intent in entries
            )
            for entry in entries
        )
        if failed_start:
            state = transition(
                state,
                StoryEvent.BLOCK,
                {"reason": "run_start_failed"},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)
        if state is StoryState.INTAKE:
            state = transition(
                state,
                StoryEvent.INTAKE_ACCEPTED,
                {"intake_seq": accepted["seq"], "content_digest": digest},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)
        if state is StoryState.RESEARCH:
            try:
                base_revision = ResearchBasis(ledger, runner=ports.runner, lease=lease).record(
                    repository, fence=lease.fence
                )
            except ValueError as exc:
                if str(exc) != "research_basis_unreadable":
                    raise
                state = transition(
                    state,
                    StoryEvent.BLOCK,
                    {"reason": "research_basis_unreadable"},
                    ledger=ledger,
                    fence=lease.fence,
                    lease=lease,
                )
                return StoryResult(state, story_id)
            state = transition(
                state,
                StoryEvent.RESEARCH_RECORDED,
                {"base_revision": base_revision},
                ledger=ledger,
                fence=lease.fence,
                lease=lease,
            )
            return StoryResult(state, story_id)
        state = block_not_installed(
            state, ports.specify, ledger=ledger, fence=lease.fence, lease=lease
        )
        return StoryResult(state, story_id)


def _state(entries: list[Any]) -> StoryState:
    for entry in reversed(entries):
        if entry.kind == "transition":
            try:
                return StoryState(str(entry.fields["to"]))
            except (KeyError, ValueError):
                return StoryState.FAILED
    return StoryState.INTAKE
