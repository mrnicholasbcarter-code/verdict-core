"""Pre-egress redaction for provider queries and payloads."""

from __future__ import annotations

from verdict.security import redact_text


def redact_before_egress(value: object) -> str:
    """Redact secrets before any query or payload leaves the process."""
    return redact_text(value)
