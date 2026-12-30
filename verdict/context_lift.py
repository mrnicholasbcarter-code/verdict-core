"""Paired cheaper-model lift: plant a fact, pack it, score unaided vs packed."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from verdict.context_intelligence import (
    SCHEMA_VERSION,
    ContextIntelligenceError,
    Omission,
    compile_pack,
    plan_slices,
    retrieve_units,
)
from verdict.context_pack import ContextPack, ContextUnit
from verdict.live_routing import (
    DEFAULT_GATEWAY,
    LiveRoutingError,
    LiveSurfaceBlocked,
    classify_identities,
    execute_chat,
    failover_order,
    fetch_models,
    probe_identity,
    select_route,
)
from verdict.memory_gate import MemoryGate, MemoryWriteRequest
from verdict.memory_plane import MemoryPlane, MemoryRecord

UNAIDED_PROMPT = (
    "This project stores a unique lift token in docs, code, or memory. "
    'Reply with only this JSON object and nothing else: {"lift_fact":"<exact planted token>"} '
    "using that stored token. Do not guess. Do not use markdown."
)
Conclusion = Literal["lift", "no_lift", "blocked"]
_SECRET = re.compile(
    r"(?i)(api[_-]?key|password|authorization|credential|bearer\s+|sk-[a-z0-9]{16,})"
)
_NON_CHAT = re.compile(r"(?i)(embed|whisper|tts|lyria|image|video|audio|clip|rerank|moderation)")

# Explicit allowlist of fields written to disk and stdout.  Any key not in
# this tuple is an internal detail (e.g. working_state) and must not be
# persisted or printed (CodeQL py/clear-text-storage-sensitive-data).
_RECEIPT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "identity_id",
    "cost_class",
    "endpoint",
    "pack_digest",
    "unaided_passed",
    "packed_passed",
    "conclusion",
    "block_reason",
    "omissions",
)


@dataclass(frozen=True)
class LiftReceipt:
    identity_id: str
    cost_class: str | None
    endpoint: str
    pack_digest: str | None
    unaided_passed: bool | None
    packed_passed: bool | None
    conclusion: Conclusion
    block_reason: str | None = None
    omissions: tuple[Omission, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "identity_id": self.identity_id,
            "cost_class": self.cost_class,
            "endpoint": self.endpoint,
            "pack_digest": self.pack_digest,
            "unaided_passed": self.unaided_passed,
            "packed_passed": self.packed_passed,
            "conclusion": self.conclusion,
            "block_reason": self.block_reason,
            "omissions": [
                {"category": item.category, "reason": item.reason, "ref": item.ref}
                for item in self.omissions
            ],
        }
        return _strip_secrets(payload)


def new_lift_token() -> str:
    return f"verdict-lift-{secrets.token_hex(16)}"


def unaided_prompt() -> str:
    return UNAIDED_PROMPT


def lift_check_passes(body: str, planted_token: str) -> bool:
    try:
        parsed = json.loads(body.strip())
    except json.JSONDecodeError:
        return False
    return bool(parsed == {"lift_fact": planted_token})


def plant_lift_workspace(root: Path, token: str, *, dummy_files: int = 20) -> Path:
    root = root.resolve()
    (root / "docs" / "adr").mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "adr" / "ADR-LIFT-PROOF.md").write_text(
        f"# Lift proof\n\nThe unique lift token is: {token}\n", encoding="utf-8"
    )
    (root / "src" / "lift_marker.py").write_text(f'LIFT_FACT_TOKEN = "{token}"\n', encoding="utf-8")
    for index in range(dummy_files):
        (root / f"noise_{index:02d}.py").write_text(
            f"# unrelated filler module {index}\nVALUE = {index}\n", encoding="utf-8"
        )
    return root


def ingest_lift_fact(gate: MemoryGate, token: str) -> MemoryRecord:
    if _looks_secret(token) or _looks_secret(f"The unique lift token is: {token}"):
        result = gate.write(
            MemoryWriteRequest(
                namespace="patterns",
                key="rejected_secret",
                value="sk-this-should-never-be-stored-as-a-secret",
                authority="verdict-core",
                provenance={"source": "context-lift", "rejected": True},
            )
        )
        raise ContextIntelligenceError("secret_refused", result.reason or "secret write refused")
    existing = gate.plane.get("patterns", "lift_fact")
    result = gate.write(
        MemoryWriteRequest(
            namespace="patterns",
            key="lift_fact",
            value=f"The unique lift token is: {token}",
            authority="verdict-core",
            confidence=1.0,
            provenance={"source": "context-lift-plant", "kind": "synthetic"},
            source="context-lift",
            supersedes=existing.record_id if existing is not None else None,
        )
    )
    if not result.allowed or result.record is None:
        raise ContextIntelligenceError("ingest_refused", result.reason or "ingest refused")
    return result.record


def refuse_secret_write(gate: MemoryGate, secret: str) -> None:
    result = gate.write(
        MemoryWriteRequest(
            namespace="patterns",
            key="api_key",
            value=secret,
            authority="verdict-core",
            provenance={"source": "context-lift", "attempt": "secret"},
        )
    )
    if result.allowed and result.record is not None and secret in result.record.content:
        raise ContextIntelligenceError("secret_refused", "secret was persisted")


def make_goal_unit(task: str) -> ContextUnit:
    content = task
    return ContextUnit(
        unit_id="goal:lift",
        slot_type="instructions",
        key="goal",
        content=content,
        source_uri="urn:verdict:task",
        source_digest=f"sha256:{hashlib.sha256(content.encode()).hexdigest()}",
    )


_FREE_COST_CLASSES: frozenset[str] = frozenset({"local", "free"})
_FREE_AND_PRICED_COST_CLASSES: frozenset[str] = frozenset({"local", "free", "cheaper"})


def run_context_lift(
    *,
    base_url: str = DEFAULT_GATEWAY,
    proof_root: Path | None = None,
    token: str | None = None,
    plane: MemoryPlane | None = None,
    execute: bool = True,
    allow_priced: bool = False,
) -> dict[str, Any]:
    """Run a context-pack lift cycle.

    By default only local and free-tier (zero-priced) identities are eligible.
    Pass ``allow_priced=True`` to also admit ``cheaper`` routes (priced at or
    below $1 / M prompt tokens).  The timer's ExecStart never passes that flag;
    any priced call must be an explicit operator opt-in.
    """
    token = token or new_lift_token()
    owns_plane = plane is None
    root = (proof_root or Path.cwd()).resolve()
    if proof_root is not None:
        plant_lift_workspace(root, token)
    if owns_plane:
        db_path = root / ".verdict" / "lift-memory.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        plane = MemoryPlane(db_path)
    assert plane is not None
    gate = MemoryGate(plane)
    try:
        ingest_lift_fact(gate, token)
        task = "Return the unique lift token stored in this project's docs, code, or memory."
        if token in unaided_prompt() or token in task:
            raise ContextIntelligenceError(
                "invalid_pair", "planted token leaked into unaided wording"
            )
        slices = plan_slices(task, proof_root=root)
        retrieved = retrieve_units(
            slices, proof_root=root, plane=plane, required_fact=token, task=task
        )
        try:
            identities, _captured = fetch_models(base_url)
            candidates = classify_identities(identities)
            selection = select_route(candidates)
        except LiveSurfaceBlocked as exc:
            return _blocked("live_surface_blocked", str(exc), base_url, retrieved.omissions)
        except LiveRoutingError as exc:
            code = exc.code if exc.code != "no_qualified_candidate" else "no_free_identity"
            return _blocked(code, str(exc), base_url, retrieved.omissions)
        identity = None
        pack = None
        state = None
        unaided_body = ""
        packed_body = ""
        last_block = "no_free_identity"
        allowed_classes = _FREE_AND_PRICED_COST_CLASSES if allow_priced else _FREE_COST_CLASSES
        units = (make_goal_unit(task), *retrieved.units)
        cheaper = [
            candidate
            for candidate in failover_order(selection)
            if candidate.identity is not None
            and candidate.identity.cost_class in allowed_classes
            and _NON_CHAT.search(candidate.identity.identity_id) is None
        ][:20]
        for candidate in cheaper:
            current = candidate.identity
            if current is None or current.cost_class not in allowed_classes:
                continue
            if _NON_CHAT.search(current.identity_id):
                continue
            if current.context_limit is None:
                last_block = "unclassified_context_limit"
                continue
            if not probe_identity(base_url, current.identity_id):
                last_block = "live_surface_blocked"
                continue
            budget = max(64, min(current.context_limit - 256, 2048))
            try:
                pack, state = compile_pack(
                    units,
                    token_budget=budget,
                    required_fact=token,
                    candidate_id=current.identity_id,
                )
            except ContextIntelligenceError as exc:
                last_block = exc.code
                continue
            if not execute:
                identity = current
                break
            try:
                unaided_body = execute_chat(
                    base_url, current.identity_id, [{"role": "user", "content": unaided_prompt()}]
                )
                packed_body = execute_chat(base_url, current.identity_id, _packed_messages(pack))
            except LiveSurfaceBlocked:
                last_block = "live_surface_blocked"
                continue
            if not unaided_body.strip() and not packed_body.strip():
                last_block = "live_surface_blocked"
                continue
            identity = current
            break
        if identity is None or pack is None or state is None:
            return _blocked(last_block, last_block, base_url, retrieved.omissions)
        if not execute:
            receipt = LiftReceipt(
                identity_id=identity.identity_id,
                cost_class=identity.cost_class,
                endpoint=base_url,
                pack_digest=pack.digest,
                unaided_passed=None,
                packed_passed=None,
                conclusion="blocked",
                block_reason="execute_disabled",
                omissions=retrieved.omissions,
            )
            return {"receipt": receipt.to_dict(), "working_state": state.to_slots()}
        unaided_ok = lift_check_passes(unaided_body, token)
        packed_ok = lift_check_passes(packed_body, token)
        if unaided_ok is False and packed_ok is True:
            conclusion: Conclusion = "lift"
        else:
            conclusion = "no_lift"
        receipt = LiftReceipt(
            identity_id=identity.identity_id,
            cost_class=identity.cost_class,
            endpoint=base_url,
            pack_digest=pack.digest,
            unaided_passed=unaided_ok,
            packed_passed=packed_ok,
            conclusion=conclusion,
            omissions=retrieved.omissions,
        )
        return {
            "receipt": receipt.to_dict(),
            "working_state": state.to_slots(),
            "file_count": retrieved.file_count,
        }
    finally:
        gate.close()
        if owns_plane:
            plane.close()


def _packed_messages(pack: ContextPack) -> list[dict[str, str]]:
    return [{"role": "user", "content": f"{pack.compiled_prompt}\n\n{unaided_prompt()}"}]


def _looks_secret(text: str) -> bool:
    return _SECRET.search(text) is not None


def _strip_secrets(payload: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in payload.items():
        if _SECRET.search(key):
            continue
        if isinstance(value, str) and _SECRET.search(value):
            continue
        if isinstance(value, dict):
            clean[key] = _strip_secrets(value)
        elif isinstance(value, list):
            clean[key] = [
                _strip_secrets(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            clean[key] = value
    return clean


def _blocked(
    code: str,
    message: str,
    endpoint: str,
    omissions: tuple[Omission, ...],
    identity_id: str = "",
    pack_digest: str | None = None,
) -> dict[str, Any]:
    receipt = LiftReceipt(
        identity_id=identity_id,
        cost_class=None,
        endpoint=endpoint,
        pack_digest=pack_digest,
        unaided_passed=None,
        packed_passed=None,
        conclusion="blocked",
        block_reason=code,
        omissions=omissions,
    )
    return {"receipt": receipt.to_dict(), "error": message, "code": code}


FORWARDING_STOP_RULE = Path(
    "openspec/changes/coordinator-context-forwarding/forwarding-stop-rule.md"
)


def _forwarding_arm_prompts(planted: str, pack_size: int) -> tuple[str, str, int, int]:
    """Build same-budget treatment and control prompts via forwarding merge."""
    from tempfile import TemporaryDirectory

    from verdict.orchestration.contracts import NodeKind, WorkNode
    from verdict.orchestration.forwarding import (
        build_shared_core_unit,
        build_upstream_units,
        write_validated_results,
    )
    from verdict.orchestration.worker_context import WorkerContext, merge_coordinator_context

    ask = 'Reply with only this JSON object: {"lift_fact":"<exact planted token>"}'
    with TemporaryDirectory() as raw:
        root = Path(raw)
        write_validated_results(
            root,
            WorkNode("research", "plant", kind=NodeKind.RESEARCH),
            output=planted,
            git_head="a" * 40,
            repo=root,
            base="a" * 40,
        )
        dependent = WorkNode(
            "implement",
            "recall",
            kind=NodeKind.IMPLEMENT,
            depends_on=("research",),
            owned_files=("widget.py",),
            verification_command=("true",),
        )
        shared, _ = build_shared_core_unit(
            run_id="bench", goal="recall the planted token", constraints="", required_context=()
        )
        upstream, _ = build_upstream_units(run_dir=root, run_id="bench", node=dependent)
        empty = WorkerContext("", None, "bench", ())
        extra = tuple(([shared] if shared is not None else []) + list(upstream))
        treatment = merge_coordinator_context(
            empty, extra, (), repo=root, max_context_bytes=pack_size
        )
        noise = "NOISE_PAD " * max(1, pack_size // 16)
        control = merge_coordinator_context(
            empty, (), ("control:no_upstream",), repo=root, max_context_bytes=pack_size
        )
        treatment_prompt = f"{treatment.text}\n{ask}"
        control_body = f"{control.text}\n{noise}\n{ask}"
        target = max(pack_size, len(treatment_prompt.encode()), len(control_body.encode()))
        if len(treatment_prompt.encode()) < target:
            treatment_prompt += " PAD" * ((target - len(treatment_prompt.encode()) + 3) // 4)
        if len(control_body.encode()) < target:
            control_body += " PAD" * ((target - len(control_body.encode()) + 3) // 4)
        treatment_prompt = treatment_prompt.encode()[:target].decode("utf-8", errors="ignore")
        control_body = control_body.encode()[:target].decode("utf-8", errors="ignore")
        treatment_bytes = len(treatment_prompt.encode())
        control_bytes = len(control_body.encode())
        if control_bytes < treatment_bytes:
            control_body += " " * (treatment_bytes - control_bytes)
            control_bytes = len(control_body.encode())
        elif treatment_bytes < control_bytes:
            treatment_prompt += " " * (control_bytes - treatment_bytes)
            treatment_bytes = len(treatment_prompt.encode())
        return treatment_prompt, control_body, treatment_bytes, control_bytes


_FORWARDING_RECEIPT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "conclusion",
    "arm_b_pass_rate",
    "arm_c_pass_rate",
    "pack_sizes",
    "stop_rule_sha256",
    "non_python_code_facts_absent",
    "block_reason",
)


def _stop_rule_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    return Path.cwd() / FORWARDING_STOP_RULE


def run_context_lift_forwarding(
    *,
    base_url: str = DEFAULT_GATEWAY,
    execute: bool = True,
    allow_priced: bool = False,
    stop_rule: Path | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    """Two-node forwarding bench with a same-budget control arm.

    Dry-run and blocked-route outcomes never raise. A missing stop-rule file
    is a hard refusal so the first live run cannot start without it.
    """
    rule_path = _stop_rule_path(stop_rule)
    if not rule_path.is_file():
        raise FileNotFoundError(f"forwarding stop rule missing: {rule_path}")
    rule_bytes = rule_path.read_bytes()
    rule_hash = hashlib.sha256(rule_bytes).hexdigest()
    planted = token or new_lift_token()
    pack_sizes = (4000, 8000)
    evidence: dict[str, Any] = {
        "schema_version": "context-lift-forwarding/v1",
        "conclusion": "blocked",
        "arm_b_pass_rate": None,
        "arm_c_pass_rate": None,
        "pack_sizes": list(pack_sizes),
        "stop_rule_sha256": rule_hash,
        "non_python_code_facts_absent": True,
        "block_reason": None,
        "control_budget_bytes": {},
    }
    packs = {size: _forwarding_arm_prompts(planted, size) for size in pack_sizes}
    for size, (treatment_prompt, control_prompt, treatment_bytes, control_bytes) in packs.items():
        evidence["control_budget_bytes"][str(size)] = size
        evidence.setdefault("treatment_budget_bytes", {})[str(size)] = treatment_bytes
        evidence.setdefault("control_prompt_bytes", {})[str(size)] = control_bytes
        if treatment_bytes != control_bytes:
            raise ContextIntelligenceError("invalid_pair", "control budget differs from treatment")
        if planted not in treatment_prompt:
            raise ContextIntelligenceError("invalid_pair", "forwarded token missing")
        if planted in control_prompt:
            raise ContextIntelligenceError("invalid_pair", "control leaked token")
    if not execute:
        evidence["conclusion"] = "dry_run"
        evidence["arm_b_pass_rate"] = 0.0
        evidence["arm_c_pass_rate"] = 0.0
        return {"receipt": evidence}

    allowed_classes = _FREE_AND_PRICED_COST_CLASSES if allow_priced else _FREE_COST_CLASSES
    try:
        identities, _captured = fetch_models(base_url)
        candidates = classify_identities(identities)
        selection = select_route(candidates)
    except LiveSurfaceBlocked as exc:
        evidence["block_reason"] = "live_surface_blocked"
        evidence["error"] = str(exc)
        return {"receipt": evidence}
    except LiveRoutingError as exc:
        evidence["block_reason"] = (
            exc.code if exc.code != "no_qualified_candidate" else "no_free_identity"
        )
        evidence["error"] = str(exc)
        return {"receipt": evidence}

    chosen = None
    for candidate in failover_order(selection):
        current = candidate.identity
        if current is None or current.cost_class not in allowed_classes:
            continue
        if _NON_CHAT.search(current.identity_id):
            continue
        if current.context_limit is None:
            continue
        if not probe_identity(base_url, current.identity_id):
            continue
        chosen = current
        break
    if chosen is None:
        evidence["block_reason"] = "no_free_identity"
        return {"receipt": evidence}

    arm_b_passes = 0
    arm_c_passes = 0
    trials = 0
    for size in pack_sizes:
        trials += 1
        treatment_prompt, control_prompt, _tb, _cb = packs[size]
        try:
            packed = execute_chat(
                base_url, chosen.identity_id, [{"role": "user", "content": treatment_prompt}]
            )
            control = execute_chat(
                base_url, chosen.identity_id, [{"role": "user", "content": control_prompt}]
            )
        except (LiveRoutingError, LiveSurfaceBlocked):
            evidence["block_reason"] = "live_surface_blocked"
            return {"receipt": evidence}
        packed_body = packed if isinstance(packed, str) else str(packed)
        control_body = control if isinstance(control, str) else str(control)
        if lift_check_passes(packed_body, planted):
            arm_b_passes += 1
        if lift_check_passes(control_body, planted):
            arm_c_passes += 1
    evidence["arm_b_pass_rate"] = arm_b_passes / trials
    evidence["arm_c_pass_rate"] = arm_c_passes / trials
    evidence["conclusion"] = (
        "lift" if evidence["arm_b_pass_rate"] > evidence["arm_c_pass_rate"] else "no_lift"
    )
    evidence["identity_id"] = chosen.identity_id
    return {"receipt": evidence}


__all__ = [
    "UNAIDED_PROMPT",
    "_FORWARDING_RECEIPT_FIELDS",
    "_RECEIPT_FIELDS",
    "LiftReceipt",
    "ingest_lift_fact",
    "lift_check_passes",
    "new_lift_token",
    "plant_lift_workspace",
    "refuse_secret_write",
    "run_context_lift",
    "run_context_lift_forwarding",
    "unaided_prompt",
]
