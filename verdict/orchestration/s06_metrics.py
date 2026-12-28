"""S06 self-build proof measurements.

Ten metrics, each with a documented formula. Missing or empty critical fields
fail closed: the metric is ``None`` and a reason is recorded. Values are never
zero-filled to hide absent evidence.

Injected-fault attempts (``fault_injected`` true) are excluded from
``failed_attempt_tokens`` and from the real-failure counts used by
``first_pass_rate``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from verdict.orchestration.s06_faults import exclude_injected_failures

METRIC_NAMES: tuple[str, ...] = (
    "issue_to_ready_seconds",
    "issue_to_merge_seconds",
    "issue_to_done_seconds",
    "accepted_work_per_paid_quota",
    "free_worker_contribution_pct",
    "failed_attempt_tokens",
    "first_pass_rate",
    "repeated_research_bytes",
    "interventions_manual",
    "interventions_authorized",
)

FORMULAS: dict[str, str] = {
    "issue_to_ready_seconds": "ready_at - issue_created_at (seconds)",
    "issue_to_merge_seconds": "merged_at - issue_created_at (seconds); null when merge is not authorized or not recorded",
    "issue_to_done_seconds": "done_at - issue_created_at (seconds); null when closeout is not DONE",
    "accepted_work_per_paid_quota": "non-injected paid-route tokens / accepted_work_units; paid routes are subscription and metered",
    "free_worker_contribution_pct": "100 * free_work_units / total_work_units",
    "failed_attempt_tokens": "sum of tokens on non-injected attempts whose own outcome is failure",
    "first_pass_rate": "stories completing without retry / total stories, excluding injected-fault attempts from retry detection",
    "repeated_research_bytes": "sum of context_bytes on hydrate events after the first fetch of the same identity",
    "interventions_manual": "count of manual implementation or coordination interventions",
    "interventions_authorized": "count of authorized approvals (ADR-052, risk tier, opt-in)",
}

_PAID = frozenset({"subscription", "metered"})
_GATED_KINDS = frozenset({"implement", "integrate"})


class S06MetricsError(ValueError):
    """Raised when a metrics payload is missing required structure."""


def _parse_time(value: object, field: str) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise S06MetricsError(f"{field} must be an ISO-8601 timestamp")
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise S06MetricsError(f"{field} is not a valid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _seconds_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    delta = (end - start).total_seconds()
    if delta < 0:
        raise S06MetricsError("end timestamp is earlier than issue_created_at")
    return delta


def _require_mapping(value: object, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise S06MetricsError(f"{field} must be an object")
    return value


def _attempt_tokens(attempt: Mapping[str, Any]) -> int | None:
    usage = attempt.get("usage")
    if not isinstance(usage, Mapping):
        return None
    tin = usage.get("input_tokens")
    tout = usage.get("output_tokens")
    if isinstance(tin, bool) or isinstance(tout, bool):
        return None
    if not isinstance(tin, int) or not isinstance(tout, int):
        return None
    if tin < 0 or tout < 0:
        return None
    return tin + tout


def _is_model_attempt(attempt: Mapping[str, Any]) -> bool:
    route_id = str(attempt.get("route_id") or "")
    if not route_id or route_id.startswith("local/"):
        return False
    return attempt.get("route_identity") != "mechanical"


def _nodes(receipt: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = receipt.get("nodes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise S06MetricsError("receipt.nodes must be a list")
    nodes: list[Mapping[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise S06MetricsError("receipt.nodes entries must be objects")
        nodes.append(item)
    return nodes


def _attempts(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = node.get("attempts") or []
    if not isinstance(raw, list):
        raise S06MetricsError("node.attempts must be a list")
    attempts: list[Mapping[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise S06MetricsError("attempt entries must be objects")
        attempts.append(item)
    return attempts


def compute_s06_metrics(run: Mapping[str, Any]) -> dict[str, Any]:
    """Compute the ten S06 metrics for one proof run.

    ``run`` must include ``issue_created_at``. Receipt, interventions and
    research fetches are read from the same object. Missing timestamps or
    token evidence produce ``None`` plus a reason; they never become zero.
    """
    payload = _require_mapping(run, "run")
    created = _parse_time(payload.get("issue_created_at"), "issue_created_at")
    if created is None:
        raise S06MetricsError("issue_created_at is required")

    ready_at = _parse_time(payload.get("ready_at"), "ready_at")
    merged_at = _parse_time(payload.get("merged_at"), "merged_at")
    done_at = _parse_time(payload.get("done_at"), "done_at")

    reasons: dict[str, str] = {}
    metrics: dict[str, Any] = {}

    metrics["issue_to_ready_seconds"] = _seconds_between(created, ready_at)
    if metrics["issue_to_ready_seconds"] is None:
        reasons["issue_to_ready_seconds"] = "ready_at missing"

    metrics["issue_to_merge_seconds"] = _seconds_between(created, merged_at)
    if metrics["issue_to_merge_seconds"] is None:
        reasons["issue_to_merge_seconds"] = "merged_at missing"

    metrics["issue_to_done_seconds"] = _seconds_between(created, done_at)
    if metrics["issue_to_done_seconds"] is None:
        reasons["issue_to_done_seconds"] = "done_at missing"

    receipt_raw = payload.get("receipt")
    receipt: Mapping[str, Any]
    if receipt_raw is None or receipt_raw == {}:
        receipt = {}
        receipt_raw = None
        reasons["receipt"] = "receipt missing"
    else:
        receipt = _require_mapping(receipt_raw, "receipt")

    paid_tokens = 0
    paid_tokens_known = True
    paid_attempts = 0
    free_units = 0
    total_units = 0
    unknown_capacity = False
    failed_tokens = 0
    failed_tokens_known = True
    accepted_units = 0
    retried = False
    real_failures = 0

    outcome = str(receipt.get("outcome") or payload.get("outcome") or "")
    complete = outcome == "COMPLETE"

    for node in _nodes(receipt):
        kind = str(node.get("kind") or "")
        attempts = [a for a in _attempts(node) if _is_model_attempt(a)]
        real_attempts = exclude_injected_failures(attempts)
        if len(real_attempts) > 1:
            retried = True
        if complete and kind in _GATED_KINDS and str(node.get("final_state") or "") == "VALIDATED":
            accepted_units += 1
        for attempt in attempts:
            capacity = str(attempt.get("capacity_class") or "").lower()
            injected = attempt.get("fault_injected") is True
            tokens = _attempt_tokens(attempt)
            if capacity == "free":
                if not injected:
                    free_units += 1
                    total_units += 1
            elif capacity in _PAID:
                if not injected:
                    total_units += 1
                    paid_attempts += 1
                    if tokens is None:
                        paid_tokens_known = False
                    else:
                        paid_tokens += tokens
            else:
                unknown_capacity = True
                if not injected:
                    total_units += 1
            if injected:
                continue
            if attempt.get("outcome") == "failure":
                real_failures += 1
                if tokens is None:
                    failed_tokens_known = False
                else:
                    failed_tokens += tokens

    if receipt_raw is None:
        metrics["accepted_work_per_paid_quota"] = None
        reasons["accepted_work_per_paid_quota"] = "receipt missing"
        metrics["free_worker_contribution_pct"] = None
        reasons["free_worker_contribution_pct"] = "receipt missing"
        metrics["failed_attempt_tokens"] = None
        reasons["failed_attempt_tokens"] = "receipt missing"
        metrics["first_pass_rate"] = None
        reasons["first_pass_rate"] = "receipt missing"
    elif accepted_units <= 0:
        metrics["accepted_work_per_paid_quota"] = None
        reasons["accepted_work_per_paid_quota"] = "accepted_work_units is zero or unknown"
    elif not paid_tokens_known:
        metrics["accepted_work_per_paid_quota"] = None
        reasons["accepted_work_per_paid_quota"] = "paid route tokens missing"
    elif paid_attempts == 0:
        metrics["accepted_work_per_paid_quota"] = 0.0
    else:
        metrics["accepted_work_per_paid_quota"] = paid_tokens / accepted_units

    if receipt_raw is not None:
        if unknown_capacity:
            metrics["free_worker_contribution_pct"] = None
            reasons["free_worker_contribution_pct"] = "capacity_class unknown on a counted attempt"
        elif total_units <= 0:
            metrics["free_worker_contribution_pct"] = None
            reasons["free_worker_contribution_pct"] = "no counted work units"
        else:
            metrics["free_worker_contribution_pct"] = 100.0 * free_units / total_units

    if receipt_raw is not None:
        if not failed_tokens_known:
            metrics["failed_attempt_tokens"] = None
            reasons["failed_attempt_tokens"] = "failed attempt tokens missing"
        else:
            metrics["failed_attempt_tokens"] = failed_tokens
        metrics["first_pass_rate"] = 0.0 if retried or real_failures else 1.0

    research = payload.get("research_fetches")
    if research is None:
        metrics["repeated_research_bytes"] = _repeated_research_from_receipt(receipt)
        if metrics["repeated_research_bytes"] is None:
            reasons["repeated_research_bytes"] = "research fetch evidence missing"
    else:
        metrics["repeated_research_bytes"] = repeated_research_bytes(research)

    manual = payload.get("interventions_manual")
    authorized = payload.get("interventions_authorized")
    if not isinstance(manual, int) or isinstance(manual, bool) or manual < 0:
        raise S06MetricsError("interventions_manual must be a non-negative integer")
    if not isinstance(authorized, int) or isinstance(authorized, bool) or authorized < 0:
        raise S06MetricsError("interventions_authorized must be a non-negative integer")
    metrics["interventions_manual"] = manual
    metrics["interventions_authorized"] = authorized

    return {
        "metrics": metrics,
        "reasons": reasons,
        "formulas": dict(FORMULAS),
        "accepted_work_units": accepted_units,
        "real_failures": real_failures,
        "retried": retried,
    }


def repeated_research_bytes(fetches: object) -> int:
    """Sum context bytes re-fetched after the first observation of an identity."""
    if not isinstance(fetches, Sequence) or isinstance(fetches, str | bytes):
        raise S06MetricsError("research_fetches must be a list")
    seen: set[str] = set()
    repeated = 0
    for item in fetches:
        if not isinstance(item, Mapping):
            raise S06MetricsError("research_fetches entries must be objects")
        identity = item.get("identity")
        size = item.get("context_bytes")
        if not isinstance(identity, str) or not identity:
            raise S06MetricsError("research fetch identity is required")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise S06MetricsError("research fetch context_bytes must be a non-negative integer")
        if identity in seen:
            repeated += size
        else:
            seen.add(identity)
    return repeated


def _repeated_research_from_receipt(receipt: Mapping[str, Any]) -> int | None:
    fetches: list[dict[str, Any]] = []
    found = False
    for node in _nodes(receipt):
        for attempt in _attempts(node):
            raw = attempt.get("research_fetches")
            if raw is None:
                pack = attempt.get("context_pack")
                context_bytes = attempt.get("context_bytes")
                if context_bytes is None and isinstance(pack, Mapping):
                    context_bytes = pack.get("context_bytes")
                if isinstance(context_bytes, int) and not isinstance(context_bytes, bool):
                    found = True
                    fetches.append(
                        {
                            "identity": f"{node.get('node_id')}:{attempt.get('attempt')}",
                            "context_bytes": context_bytes,
                        }
                    )
                continue
            found = True
            if not isinstance(raw, list):
                raise S06MetricsError("attempt.research_fetches must be a list")
            for item in raw:
                if not isinstance(item, Mapping):
                    raise S06MetricsError("research_fetches entries must be objects")
                identity = str(item.get("identity") or item.get("digest") or "")
                size = item.get("context_bytes")
                if not identity or not isinstance(size, int) or isinstance(size, bool):
                    raise S06MetricsError("receipt research fetch is missing identity or bytes")
                fetches.append({"identity": identity, "context_bytes": size})
    if not found:
        return None
    return repeated_research_bytes(fetches)


def aggregate_s06_metrics(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-run metric payloads across consecutive proof runs."""
    if not runs:
        raise S06MetricsError("cannot aggregate an empty run list")
    computed = [compute_s06_metrics(run) if "metrics" not in run else run for run in runs]
    n = len(computed)
    autonomous = 0
    first_pass_hits = 0
    first_pass_known = 0
    manual = 0
    authorized = 0
    failed_tokens = 0
    failed_known = True
    repeated = 0
    repeated_known = True
    ready_values: list[float] = []
    merge_values: list[float] = []
    done_values: list[float] = []
    paid_values: list[float] = []
    free_values: list[float] = []
    null_counts = {
        "issue_to_ready_seconds": 0,
        "issue_to_merge_seconds": 0,
        "issue_to_done_seconds": 0,
        "accepted_work_per_paid_quota": 0,
        "free_worker_contribution_pct": 0,
    }

    for run, payload in zip(runs, computed, strict=True):
        metrics = payload["metrics"]
        if run.get("claim") == "autonomous" or payload.get("claim") == "autonomous":
            autonomous += 1
        rate = metrics.get("first_pass_rate")
        if isinstance(rate, int | float):
            first_pass_known += 1
            if float(rate) >= 1.0:
                first_pass_hits += 1
        manual += int(metrics["interventions_manual"])
        authorized += int(metrics["interventions_authorized"])
        failed = metrics.get("failed_attempt_tokens")
        if failed is None:
            failed_known = False
        else:
            failed_tokens += int(failed)
        research = metrics.get("repeated_research_bytes")
        if research is None:
            repeated_known = False
        else:
            repeated += int(research)
        for key, bucket in (
            ("issue_to_ready_seconds", ready_values),
            ("issue_to_merge_seconds", merge_values),
            ("issue_to_done_seconds", done_values),
            ("accepted_work_per_paid_quota", paid_values),
            ("free_worker_contribution_pct", free_values),
        ):
            value = metrics.get(key)
            if isinstance(value, int | float):
                bucket.append(float(value))
            else:
                null_counts[key] += 1

    def _mean(values: list[float]) -> float | None:
        if not values:
            return None
        return sum(values) / len(values)

    return {
        "runs": n,
        "autonomous_runs": autonomous,
        "metrics": {
            "issue_to_ready_seconds": _mean(ready_values),
            "issue_to_merge_seconds": _mean(merge_values),
            "issue_to_done_seconds": _mean(done_values),
            "accepted_work_per_paid_quota": _mean(paid_values),
            "free_worker_contribution_pct": _mean(free_values),
            "failed_attempt_tokens": failed_tokens if failed_known else None,
            "first_pass_rate": (first_pass_hits / first_pass_known) if first_pass_known else None,
            "repeated_research_bytes": repeated if repeated_known else None,
            "interventions_manual": manual,
            "interventions_authorized": authorized,
        },
        "formulas": dict(FORMULAS),
        "null_run_counts": null_counts,
    }


def require_complete_metrics(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed unless every S06 metric key is present."""
    metrics = payload.get("metrics")
    if not isinstance(metrics, Mapping):
        raise S06MetricsError("metrics object missing")
    missing = [name for name in METRIC_NAMES if name not in metrics]
    if missing:
        raise S06MetricsError("missing metric fields: " + ", ".join(missing))
    return dict(metrics)


def require_non_null_counts(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed unless intervention counts are present non-negative integers."""
    for name in ("interventions_manual", "interventions_authorized"):
        value = metrics.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise S06MetricsError(f"{name} must be a non-negative integer")
    return dict(metrics)


def require_non_null_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed unless every S06 metric is present and non-null."""
    checked = require_complete_metrics({"metrics": metrics})
    nulls = [name for name in METRIC_NAMES if checked.get(name) is None]
    if nulls:
        raise S06MetricsError("null metric fields: " + ", ".join(nulls))
    return require_non_null_counts(checked)
